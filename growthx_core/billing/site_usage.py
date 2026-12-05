"""A site's database and disk size, for the customer dashboard.

The Press-side job (tbocloud-site-billing-sync) adds `usage: {database_mb, disk_mb, measured_at}` to each
row of the platform list it reports (site_sync.report_platform_sites), and Core stores the rows as they
come. This reads them back, with the size limits of the tenant's plan (GX Plan `database_limit_gb` and
`disk_limit_gb`, optional). Nothing is enforced: the numbers are only shown. Core never calls Press for this.
"""

from datetime import datetime
from math import isfinite

import frappe

from growthx_core.api.v1._core import iso
from growthx_core.billing import site_sync

MB_PER_GB = 1024
MAX_MB = 10**12  # a megabyte count beyond this (an exabyte) is junk, and a huge int can overflow a float


def _mb(value) -> int | None:
	"""A whole, non-negative number of MB, or None (a bool, a string, NaN or a negative isn't one)."""
	if isinstance(value, bool) or not isinstance(value, int | float):
		return None
	try:
		if not isfinite(value) or value < 0 or value > MAX_MB:
			return None
		return round(value)
	except (ValueError, OverflowError):
		return None


def _measured_at(value) -> str | None:
	if not isinstance(value, str):
		return None
	try:
		return iso(datetime.fromisoformat(value.strip()))
	except (ValueError, OverflowError):  # OverflowError: a date too extreme for UTC (0001-01-01+05:30)
		return None


def _parse(usage) -> dict | None:
	if not isinstance(usage, dict):
		return None
	database, disk, measured = (
		_mb(usage.get("database_mb")),
		_mb(usage.get("disk_mb")),
		_measured_at(usage.get("measured_at")),
	)
	if database is None or disk is None or measured is None:
		return None
	return {"databaseMb": database, "diskMb": disk, "measuredAt": measured}


def usage_index(rows: list | None) -> dict[str, dict]:
	"""Lower-cased Press site name -> its usable usage, from the parsed platform list. Sites with no
	usable usage are left out."""
	index = {}
	for row in rows or []:
		if not isinstance(row, dict) or not row.get("site"):
			continue
		parsed = _parse(row.get("usage"))
		key = str(row["site"]).strip().lower()
		if parsed:
			index[key] = parsed
		else:
			index.pop(key, None)  # the later row for a site wins, as in site_sync._index
	return index


def _limit_mb(gb) -> int | None:
	try:
		gb = float(gb or 0)
	except (TypeError, ValueError):
		return None
	if not isfinite(gb) or gb <= 0:
		return None
	return round(gb * MB_PER_GB) or None  # a limit under half a MB is no limit


def plan_limits(subscriptions) -> dict[str, tuple[int | None, int | None]]:
	"""Subscription -> (database limit MB, disk limit MB), for these subscriptions, in one query."""
	names = sorted({s for s in subscriptions if s})
	if not names:
		return {}
	sub, plan = frappe.qb.DocType("GX Subscription"), frappe.qb.DocType("GX Plan")
	rows = (
		frappe.qb.from_(sub)
		.join(plan)
		.on(plan.name == sub.plan)
		.select(sub.name, plan.database_limit_gb, plan.disk_limit_gb)
		.where(sub.name.isin(names))
		.run(as_dict=True)
	)
	return {r.name: (_limit_mb(r.database_limit_gb), _limit_mb(r.disk_limit_gb)) for r in rows}


def site_usage(platform_site, subscription, index: dict, limits: dict) -> dict | None:
	"""The usage object for one tenant, or None."""
	usage = index.get((platform_site or "").strip().lower())
	if not usage:
		return None
	database_limit, disk_limit = limits.get(subscription) or (None, None)
	return {**usage, "databaseLimitMb": database_limit, "diskLimitMb": disk_limit}


def usages_for(tenants) -> dict[str, dict | None]:
	"""Tenant name -> usage or None, for tenants with `platform_site` and `subscription` attributes. Reads
	the stored platform list once and the plans in one query, however many tenants."""
	tenants = list(tenants)
	if not any(t.platform_site for t in tenants):
		return {t.name: None for t in tenants}
	index = usage_index(site_sync._platform_list())
	limits = plan_limits(
		t.subscription for t in tenants if t.platform_site and t.platform_site.lower() in index
	)
	return {t.name: site_usage(t.platform_site, t.subscription, index, limits) for t in tenants}
