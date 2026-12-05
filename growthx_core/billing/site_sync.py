"""What the Press-side job (tbocloud-site-billing-sync) reads and reports for ERPNext Direct sites.

    GET  /api/method/growthx_core.billing.site_sync.get_site_states
    POST /api/method/growthx_core.billing.site_sync.report_site_states    states=[{site, platform_status, action, message}]
    POST /api/method/growthx_core.billing.site_sync.report_platform_sites sites=[{site, group, created_on, domains}]

The same contract as frappe_payu's Site Billing. Core never calls Press for these sites: it lists the
state each imported tenant should be in, and records what the job says it did. A tenant's own status is
never changed by a report. Core's own sites (`core_sites`) are never listed, whatever a tenant says.
"""

import json
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from growthx_core.api.v1._core import web_url
from growthx_core.billing.doctype.gx_billing_settings.gx_billing_settings import get_int

SYNC_ROLE = "GrowthX Site Sync"
ACTIONS = ("", "suspended", "reactivated", "held", "error")
SETTINGS = "GX Billing Settings"
NOT_ON_PLATFORM = "Not on platform"
# A second imported tenant on a Press site another tenant already has (match_all): only the oldest is listed.
DUPLICATE = "Duplicate"
DUPLICATE_MESSAGE = "Another customer's tenant is already this Press site ({})."
DUPLICATE_OWN_MESSAGE = "This customer's other tenant is already this Press site ({})."
DUPLICATE_LOG_TITLE = "GrowthX: duplicate ERPNext Direct site"
# Always Core's own (or the platform's), never a customer's site; site_config `growthx_core_sites` adds more.
CORE_SITES = ("growthx-core.tbogrowthx.com", "core-test.tbogrowthx.com", "tbocloud.in")


def core_sites() -> set[str]:
	"""Hosts that must never be suspended for billing or added as an ERPNext Direct site: CORE_SITES, the
	ones in site_config `growthx_core_sites` (a list, or comma-separated) and this Core's own hosts."""
	extra = frappe.conf.get("growthx_core_sites") or []
	if isinstance(extra, str):
		extra = extra.split(",")
	hosts = {*CORE_SITES, frappe.local.site, web_url(), frappe.utils.get_url()}
	hosts.update(h for h in extra if isinstance(h, str))
	return {host_of(h) for h in hosts if h} - {""}


def _require_sync_role():
	roles = frappe.get_roles()
	if SYNC_ROLE not in roles and "System Manager" not in roles:
		frappe.throw(_("Not permitted"), frappe.PermissionError)


@frappe.whitelist(methods=["GET"])
def get_site_states() -> dict:
	_require_sync_role()
	settings = frappe.get_single(SETTINGS)
	denied = core_sites()
	tenant, sub = frappe.qb.DocType("GX Tenant"), frappe.qb.DocType("GX Subscription")
	rows = (
		frappe.qb.from_(tenant)
		.left_join(sub)
		.on(sub.name == tenant.subscription)
		.select(
			tenant.platform_site,
			tenant.site_url,
			tenant.status,
			sub.name.as_("subscription"),
			sub.status.as_("billing_status"),
			sub.suspended_by,
		)
		.where(tenant.origin == "imported")
		.where(tenant.status != "archived")
		.where(tenant.platform_site.isnotnull())
		.where(tenant.platform_site != "")
		.orderby(tenant.platform_site)
		.run(as_dict=True)
	)
	sites = []
	for row in rows:
		if row.platform_site.strip().lower().rstrip(".") in denied or host_of(row.site_url) in denied:
			continue  # Core's own site: never the job's to suspend, whatever the tenant says
		suspended = row.status == "suspended"
		sites.append(
			{
				"site": row.platform_site,
				"desired_state": "Suspended" if suspended else "Active",
				"billing_status": row.billing_status or "",
				"overdue_invoice": row.subscription or "",
				"suspended_by_billing": 1 if suspended and row.suspended_by == "billing" else 0,
			}
		)
	sites += _running_beside(sites)
	sites.sort(key=lambda row: row["site"].lower())
	return {
		# A dry run changes nothing anywhere, so the job doesn't either (Ruling 18).
		"enabled": bool(
			cint(settings.enabled) and cint(settings.suspend_sites) and not cint(settings.dry_run)
		),
		"max_suspensions_per_run": get_int(settings, "sync_max_suspensions_per_run"),
		"sites": sites,
	}


def _running_beside(sites: list) -> list:
	"""Active rows for a site listed only as Suspended while another imported tenant that isn't suspended or
	archived is that Press site too (its own platform_site, or its address on the stored platform list). The
	job reads this list first and sends the platform list (so match_all, which relists that tenant) last: a
	suspension since the last match_all would otherwise switch off a site someone else pays for in this very
	run. With both rows the job holds the site. Read-only: match_all makes it lasting at the end of the run."""
	states = {}
	for row in sites:
		states.setdefault(row["site"].lower(), set()).add(row["desired_state"])
	names = {row["site"].lower(): row["site"] for row in sites}
	only_suspended = {site for site, seen in states.items() if seen == {"Suspended"}}
	if not only_suspended:
		return []
	listed = _platform_list()
	index = _index(listed) if listed is not None else None
	tenant, sub = frappe.qb.DocType("GX Tenant"), frappe.qb.DocType("GX Subscription")
	running = (
		frappe.qb.from_(tenant)
		.left_join(sub)
		.on(sub.name == tenant.subscription)
		.select(
			tenant.site_url,
			tenant.platform_site,
			sub.name.as_("subscription"),
			sub.status.as_("billing_status"),
		)
		.where(tenant.origin == "imported")
		.where(tenant.status.notin(["archived", "suspended"]))
		.orderby(tenant.creation)
		.run(as_dict=True)
	)
	rows = []
	for row in running:
		on = {(row.platform_site or "").strip().lower().rstrip(".")}
		if index is not None:
			on.add((_lookup(index, host_of(row.site_url)) or "").lower())
		for site in sorted(on & only_suspended):
			rows.append(
				{
					"site": names[site],
					"desired_state": "Active",
					"billing_status": row.billing_status or "",
					"overdue_invoice": row.subscription or "",
					"suspended_by_billing": 0,
				}
			)
	return rows


@frappe.whitelist(methods=["POST"])
def report_site_states(states) -> dict:
	_require_sync_role()
	states = frappe.parse_json(states) or []
	by_site = {}
	for name, site in frappe.get_all(
		"GX Tenant",
		filters={"origin": "imported", "status": ("!=", "archived"), "platform_site": ("is", "set")},
		fields=["name", "platform_site"],
		as_list=True,
	):
		# Normally one tenant a site; a suspended duplicate (match_all) gets the report too.
		by_site.setdefault((site or "").lower(), []).append(name)
	now = now_datetime()
	updated = 0
	for state in states if isinstance(states, list) else []:
		if not isinstance(state, dict):
			continue
		site = (state.get("site") or "").strip().lower()
		action = state.get("action") or ""
		if action not in ACTIONS or site not in by_site:
			continue
		for name in by_site[site]:
			frappe.db.set_value(
				"GX Tenant",
				name,
				{
					"sync_status": (action or state.get("platform_status") or "")[:140],
					"sync_message": (state.get("message") or "")[:500],
					"sync_checked_at": now,
				},
				update_modified=False,
			)
		updated += 1
	return {"updated": updated}


@frappe.whitelist(methods=["POST"])
def report_platform_sites(sites) -> dict:
	"""Every non-archived site the platform hosts, so tenants can be matched to it."""
	_require_sync_role()
	sites = [row for row in (frappe.parse_json(sites) or []) if isinstance(row, dict) and row.get("site")]
	if not sites:
		# An empty list is a glitch, not a platform with no sites: storing it would unlist every tenant.
		return {"stored": 0, "matched": 0, "ignored": True}
	# Not as an edit of the settings (`modified` stays): an admin's open form can still be saved.
	frappe.db.set_single_value(
		SETTINGS,
		{"platform_sites": frappe.as_json(sites), "platform_sites_at": now_datetime()},
		update_modified=False,
	)
	return {"stored": len(sites), "matched": match_all()}


def _single(field: str):
	# Straight from tabSingles: get_single_value caches in Redis, which a rolled-back write leaves stale.
	rows = frappe.db.sql(
		"select `value` from `tabSingles` where `doctype` = %s and `field` = %s", (SETTINGS, field)
	)
	return rows[0][0] if rows else None


def _platform_list() -> list | None:
	"""The stored list, or None when the job has never reported one."""
	if not _single("platform_sites_at"):
		return None
	raw = _single("platform_sites")
	try:
		rows = frappe.parse_json(raw) if raw else []
	except ValueError:
		try:
			# frappe's parser refuses an integer beyond 64 bits, which would unlist every site for one bad value
			rows = json.loads(raw)
		except ValueError:
			return None
	return rows if isinstance(rows, list) else None


def _index(rows: list) -> tuple[dict, dict]:
	"""Lower-cased site name -> site name, and custom domain -> site name (names win over domains)."""
	names, domains = {}, {}
	for row in rows:
		if not isinstance(row, dict) or not row.get("site"):
			continue
		site = str(row["site"]).strip()
		names[site.lower()] = site
		for domain in row.get("domains") or []:
			if isinstance(domain, str) and domain.strip():
				domains.setdefault(domain.strip().lower(), site)
	return names, domains


def _lookup(index: tuple[dict, dict], host: str) -> str | None:
	host = (host or "").strip().lower().rstrip(".")
	names, domains = index
	return names.get(host) or domains.get(host)


def match_platform_site(host: str) -> str | None:
	"""The Press site this host is: its exact name first, then any custom domain. None if the list is
	unknown or has no such site; never a partial match."""
	rows = _platform_list()
	if rows is None:
		return None
	return _lookup(_index(rows), host)


def platform_list_known() -> bool:
	return _platform_list() is not None


def imported_tenant_on(platform_site: str, other_than_account: str | None = None) -> str | None:
	"""The oldest imported tenant that isn't archived and is this Press site; with `other_than_account`, only
	one of another account."""
	filters = {"origin": "imported", "status": ("!=", "archived"), "platform_site": platform_site}
	if other_than_account:
		filters["account"] = ("!=", other_than_account)
	names = frappe.get_all("GX Tenant", filters=filters, pluck="name", order_by="creation asc", limit=1)
	return names[0] if names else None


def host_of(site_url: str | None) -> str:
	text = (site_url or "").strip().lower()
	if text and "://" not in text:
		text = "//" + text
	try:
		return (urlsplit(text).hostname or "").rstrip(".")
	except ValueError:
		return ""


def match_all() -> int:
	"""Set `platform_site` on every imported tenant from its site address; returns how many matched.
	A suspended tenant keeps its `platform_site` even when the list no longer has it (it must stay in
	the states list to be restored once paid); any other tenant no longer found is marked
	"Not on platform" for the admin's sync problems.

	One tenant a Press site: when several that aren't archived are the same site (say one added by its Press
	name, another by its custom domain), the oldest keeps or gets it, and each other loses it and is marked
	"Duplicate", so the states list has the site once. Two exceptions keep a later tenant listed too, so the
	job sees the site twice and holds it rather than suspend a site someone else may pay for: a suspended one
	keeps a `platform_site` it has (as above), and while the oldest is suspended every later one is listed.
	An Error Log says so, once a run."""
	rows = _platform_list()
	if rows is None:
		return 0
	index = _index(rows)
	matched = 0
	now = now_datetime()
	owners = {}  # Press site (lower case) -> (name, status, account) of the oldest tenant listed under it
	listed_twice = []
	for name, account, site_url, current, status, sync_status, sync_message in frappe.get_all(
		"GX Tenant",
		filters={"origin": "imported"},
		fields=["name", "account", "site_url", "platform_site", "status", "sync_status", "sync_message"],
		order_by="creation asc, name asc",
		as_list=True,
	):
		site = _lookup(index, host_of(site_url))
		# The site it is listed under after this run: its match, or the one a suspended tenant keeps.
		listed = (site or (current if status == "suspended" else None) or "").lower()
		owner, owner_status, owner_account = (
			owners.setdefault(listed, (name, status, account))
			if listed and status != "archived"
			else (name, status, account)
		)
		if owner != name:
			if owner_status == "suspended":
				# The oldest is unpaid: this one stays listed (below), so the job holds the site.
				listed_twice.append(f"{name} ({status}) on {listed}, where {owner} is suspended")
			elif status == "suspended" and current:
				listed_twice.append(f"{name} (suspended, kept on {current}) and {owner}")
				continue
			else:
				message = duplicate_message(owner, same_account=account == owner_account)
				if current or sync_status != DUPLICATE or sync_message != message:
					frappe.db.set_value(
						"GX Tenant",
						name,
						{
							"platform_site": None,
							"sync_status": DUPLICATE,
							"sync_message": message,
							"sync_checked_at": now,
						},
						update_modified=False,
					)
				continue
		if site:
			matched += 1
			values = {}
			if site != current:
				values["platform_site"] = site
			if sync_status in (NOT_ON_PLATFORM, DUPLICATE):
				values.update({"sync_status": None, "sync_message": None})
		elif (
			status == "archived"
			or (status == "suspended" and current)
			or (not current and sync_status != DUPLICATE)
		):
			continue
		else:
			# No longer on the list: also a duplicate whose own address has gone from it (its mark is stale).
			values = {
				"platform_site": None,
				"sync_status": NOT_ON_PLATFORM,
				"sync_message": "This site is no longer on the platform's list of sites.",
				"sync_checked_at": now,
			}
		if values:
			frappe.db.set_value("GX Tenant", name, values, update_modified=False)
	if listed_twice:
		frappe.log_error(
			title=DUPLICATE_LOG_TITLE,
			message="Tenants listed on a Press site another tenant has (the sync job holds the site): "
			+ "; ".join(listed_twice),
		)
	return matched


def duplicate_message(owner: str, same_account: bool) -> str:
	return (DUPLICATE_OWN_MESSAGE if same_account else DUPLICATE_MESSAGE).format(owner)
