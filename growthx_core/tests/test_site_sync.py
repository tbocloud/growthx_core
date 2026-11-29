"""The desired-state list for the Press-side job, its reports, and platform-site matching."""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_months, nowdate

from growthx_core.api.v1 import admin
from growthx_core.billing import renewals, site_sync
from growthx_core.tests import test_admin_direct as direct_tests
from growthx_core.tests.test_renewals import RenewalsCase


def _platform(*sites):
	return json.dumps(list(sites))


class TestSiteSync(RenewalsCase):
	def _direct(self, status="active"):
		_, sub, tenant = self._direct_customer(status, current_period_end=add_months(nowdate(), 1))
		return sub, tenant

	def _on_platform(self, tenant, *extra, domains=None):
		host = site_sync.host_of(tenant.site_url)
		site_sync.report_platform_sites(
			_platform(
				{"site": host, "group": "bench-1", "created_on": "2026-01-01", "domains": domains or []},
				*extra,
			)
		)
		tenant.reload()
		return host

	def _states(self):
		return {row["site"]: row for row in site_sync.get_site_states()["sites"]}

	def test_states_lists_only_matched_direct_sites(self):
		_, direct = self._direct()
		_, unmatched = self._direct()
		_, archived = self._direct()
		gx = self._gx_customer("active", current_period_end=add_months(nowdate(), 1))[2]
		host = site_sync.host_of(direct.site_url)
		old = site_sync.host_of(archived.site_url)
		site_sync.report_platform_sites(_platform({"site": host}, {"site": old}))
		frappe.db.set_value("GX Tenant", archived.name, "status", "archived")
		frappe.db.set_value("GX Tenant", gx.name, "platform_site", site_sync.host_of(gx.site_url))
		result = site_sync.get_site_states()
		self.assertEqual([r["site"] for r in result["sites"]], [host])
		self.assertEqual(result["max_suspensions_per_run"], 1)
		self.assertTrue(result["enabled"])
		unmatched.reload()
		self.assertFalse(unmatched.platform_site)

	def test_desired_state_follows_tenant_status(self):
		sub, tenant = self._direct("active")
		host = self._on_platform(tenant)
		row = self._states()[host]
		self.assertEqual(
			row,
			{
				"site": host,
				"desired_state": "Active",
				"billing_status": "active",
				"overdue_invoice": sub.name,
				"suspended_by_billing": 0,
			},
		)
		frappe.db.set_value("GX Subscription", sub.name, {"status": "past_due"})
		renewals.suspend_subscription(sub.name)
		row = self._states()[host]
		self.assertEqual((row["desired_state"], row["suspended_by_billing"]), ("Suspended", 1))
		# an admin's suspension is also Suspended, but not by billing
		frappe.db.set_value("GX Subscription", sub.name, "suspended_by", "admin")
		row = self._states()[host]
		self.assertEqual((row["desired_state"], row["suspended_by_billing"]), ("Suspended", 0))
		frappe.db.set_value("GX Tenant", tenant.name, "status", "ready")
		self.assertEqual(self._states()[host]["desired_state"], "Active")
		settings = frappe.get_single("GX Billing Settings")
		settings.suspend_sites = 0
		settings.sync_max_suspensions_per_run = 3
		settings.save()
		result = site_sync.get_site_states()
		self.assertEqual((result["enabled"], result["max_suspensions_per_run"]), (False, 3))

	def test_core_sites_are_never_listed(self):
		_, by_platform = self._direct()
		frappe.db.set_value("GX Tenant", by_platform.name, "platform_site", "core-test.tbogrowthx.com")
		_, by_address = self._direct()
		frappe.db.set_value(
			"GX Tenant",
			by_address.name,
			{"site_url": "https://GrowthX-Core.tbogrowthx.com/app", "platform_site": "renamed.press.example"},
		)
		_, configured = self._direct()
		frappe.db.set_value("GX Tenant", configured.name, "platform_site", "erp.our-own.example.com")
		_, customer = self._direct()
		frappe.db.set_value("GX Tenant", customer.name, "platform_site", "customer.example.com")
		for tenant in (by_platform, by_address, configured, customer):
			frappe.db.set_value("GX Tenant", tenant.name, "status", "suspended")
		with patch.dict(frappe.local.conf, {"growthx_core_sites": ["ERP.our-own.example.com"]}):
			listed = [row["site"] for row in site_sync.get_site_states()["sites"]]
		self.assertEqual(listed, ["customer.example.com"])
		self.assertTrue({"tbocloud.in", "growthx-core.tbogrowthx.com"} <= site_sync.core_sites())

	def test_the_sync_job_is_off_during_a_dry_run(self):
		self.assertTrue(site_sync.get_site_states()["enabled"])
		settings = frappe.get_single("GX Billing Settings")
		settings.dry_run = 1
		settings.save()
		self.assertFalse(site_sync.get_site_states()["enabled"])  # a dry run suspends nothing anywhere

	def test_report_updates_tenant_sync_fields(self):
		_, tenant = self._direct("active")
		host = self._on_platform(tenant)
		_, gone = self._direct("active")
		frappe.db.set_value("GX Tenant", gone.name, "platform_site", "missing.example.com")
		out = site_sync.report_site_states(
			json.dumps(
				[
					{
						"site": host.upper(),
						"platform_status": "Suspended",
						"action": "suspended",
						"message": "unpaid",
					},
					{
						"site": "missing.example.com",
						"platform_status": "Not found",
						"action": "",
						"message": "",
					},
					{"site": "unknown.example.com", "platform_status": "Active", "action": ""},
					{"site": host, "platform_status": "Active", "action": "bogus"},
				]
			)
		)
		self.assertEqual(out, {"updated": 2})
		tenant.reload()
		gone.reload()
		self.assertEqual((tenant.sync_status, tenant.sync_message), ("suspended", "unpaid"))
		self.assertTrue(tenant.sync_checked_at)
		self.assertEqual(tenant.status, "ready")  # a report never changes the tenant's own status
		self.assertEqual(gone.sync_status, "Not found")

	def test_platform_sites_match_by_name_then_custom_domain(self):
		self.assertIsNone(site_sync.match_platform_site("a.example.com"))  # no list yet
		_, by_name = self._direct()
		_, by_domain = self._direct()
		_, unknown = self._direct()
		frappe.db.set_value("GX Tenant", by_domain.name, "site_url", "https://ERP.Customer.com:8443/app")
		stored = site_sync.report_platform_sites(
			_platform(
				{"site": site_sync.host_of(by_name.site_url).upper(), "domains": []},
				{"site": "hosted.tbo.example", "domains": ["erp.customer.com"]},
				# a site named like another's custom domain: the exact name wins
				{"site": "other.tbo.example", "domains": [site_sync.host_of(by_name.site_url)]},
			)
		)
		self.assertEqual(stored, {"stored": 3, "matched": 2})
		for tenant, expected in (
			(by_name, site_sync.host_of(by_name.site_url).upper()),
			(by_domain, "hosted.tbo.example"),
			(unknown, None),
		):
			tenant.reload()
			self.assertEqual(tenant.platform_site or None, expected)
		self.assertEqual(site_sync.match_platform_site("ERP.customer.com"), "hosted.tbo.example")
		self.assertIsNone(site_sync.match_platform_site("customer.com"))  # never partial
		self.assertIsNone(site_sync.match_platform_site("x.erp.customer.com"))

	def test_an_empty_list_is_ignored(self):
		_, tenant = self._direct()
		host = self._on_platform(tenant)
		out = site_sync.report_platform_sites("[]")
		self.assertEqual(out, {"stored": 0, "matched": 0, "ignored": True})
		self.assertEqual(site_sync.match_platform_site(host), host)
		tenant.reload()
		self.assertEqual(tenant.platform_site, host)
		self.assertIn(host, self._states())

	def test_a_shrunk_list_keeps_a_suspended_tenant_listed(self):
		sub, tenant = self._direct()
		host = self._on_platform(tenant)
		renewals.suspend_subscription(sub.name)
		_, other = self._direct()
		site_sync.report_platform_sites(_platform({"site": site_sync.host_of(other.site_url)}))
		tenant.reload()
		self.assertEqual((tenant.status, tenant.platform_site), ("suspended", host))
		self.assertFalse(tenant.sync_status)
		self.assertEqual(self._states()[host]["desired_state"], "Suspended")

	def test_a_shrunk_list_marks_a_ready_tenant_not_on_platform(self):
		_, tenant = self._direct()
		_, other = self._direct()
		host = self._on_platform(tenant)
		other_host = site_sync.host_of(other.site_url)
		site_sync.report_platform_sites(_platform({"site": other_host}))
		tenant.reload()
		self.assertEqual((tenant.platform_site, tenant.sync_status), (None, "Not on platform"))
		self.assertTrue(tenant.sync_message)
		self.assertNotIn(host, self._states())
		# it comes back with the list: the mark is lifted
		site_sync.report_platform_sites(_platform({"site": other_host}, {"site": host}))
		tenant.reload()
		self.assertEqual((tenant.platform_site, tenant.sync_status), (host, None))

	# ---------------------------------------------------------------- one tenant a Press site

	def _same_press_site(self, *, suspended=False, same_account=False):
		"""Two imported tenants that are one Press site: `newer` by its address, `older` by its custom domain
		(the newer one by name, so the order is by creation). Both already have the site, as before match_all
		knew better. Two customers', or with `same_account` one customer's (two Direct products)."""
		_, newer = self._direct()
		if same_account:
			account = frappe.get_doc("GX Account", newer.account)
			older = self._customer(
				"imported", "active", current_period_end=add_months(nowdate(), 1), account=account
			)[2]
		else:
			_, older = self._direct()
		frappe.db.set_value("GX Tenant", older.name, "creation", "2026-01-01 00:00:00")
		frappe.db.set_value("GX Tenant", older.name, "site_url", "https://erp.same-site.example.com")
		host = site_sync.host_of(newer.site_url)
		for tenant in (newer, older):
			frappe.db.set_value("GX Tenant", tenant.name, "platform_site", host)
		if suspended:
			frappe.db.set_value("GX Tenant", newer.name, "status", "suspended")
		self.assertEqual([r["site"] for r in site_sync.get_site_states()["sites"]].count(host), 2)
		return older, newer, host

	def _report_same_site(self, host, *extra):
		return site_sync.report_platform_sites(
			_platform({"site": host, "domains": ["erp.same-site.example.com"]}, *extra)
		)

	def test_match_all_keeps_the_oldest_and_marks_the_newer_duplicate(self):
		older, newer, host = self._same_press_site()
		self.assertEqual(self._report_same_site(host)["matched"], 1)
		older.reload()
		newer.reload()
		self.assertEqual((older.platform_site, older.sync_status), (host, None))
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))
		self.assertEqual(
			newer.sync_message, f"Another customer's tenant is already this Press site ({older.name})."
		)
		self.assertTrue(newer.sync_checked_at)
		# the states list has the site once, the older tenant's
		states = [r for r in site_sync.get_site_states()["sites"] if r["site"] == host]
		self.assertEqual(len(states), 1)
		# Admin → Renewals shows it as a sync problem
		status, body = direct_tests._call(admin.renewals)
		self.assertEqual(status, 200, body)
		problems = {i["subscriptionId"]: i["syncStatus"] for i in body["syncProblems"]}
		self.assertEqual(problems.get(newer.subscription), "Duplicate")
		self.assertNotIn(older.subscription, problems)
		self.assertIn("Duplicate", admin.SYNC_PROBLEMS)
		# once the older one is archived, the newer one gets the site and the mark is lifted
		frappe.db.set_value("GX Tenant", older.name, "status", "archived")
		self._report_same_site(host)
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status, newer.sync_message), (host, None, None))
		self.assertEqual([r["site"] for r in site_sync.get_site_states()["sites"]].count(host), 1)

	def test_a_suspended_duplicate_stays_listed_and_is_logged_once_a_run(self):
		older, newer, host = self._same_press_site(suspended=True)
		_, third = self._direct()
		frappe.db.set_value("GX Tenant", third.name, {"status": "suspended", "platform_site": host.upper()})
		frappe.db.set_value("GX Tenant", third.name, "site_url", f"https://{host.upper()}/app")
		logs = frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE})
		self._report_same_site(host)
		for tenant in (older, newer, third):
			tenant.reload()
		self.assertEqual(older.platform_site, host)
		# suspended: it must stay listed to be restored, so it keeps the site (the job holds it)
		self.assertEqual((newer.platform_site, newer.status, newer.sync_status), (host, "suspended", None))
		self.assertEqual(third.platform_site.lower(), host)
		self.assertEqual(frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE}), logs + 1)
		log = frappe.get_last_doc("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE})
		self.assertIn(newer.name, log.error)
		self.assertIn(third.name, log.error)
		# the job sees the site three times (the paying owner Active, the others Suspended) and holds it
		self.assertEqual(self._desired(host), ["Active", "Suspended", "Suspended"])
		self._report_same_site(host)
		self.assertEqual(frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE}), logs + 2)

	def _desired(self, host):
		return sorted(
			r["desired_state"] for r in site_sync.get_site_states()["sites"] if r["site"].lower() == host
		)

	def test_a_suspended_owner_keeps_a_later_live_tenant_listed(self):
		"""The oldest tenant unpaid and suspended must not get a site someone else pays for switched off: the
		later live tenant stays listed too, so the job sees both rows and holds the site."""
		older, newer, host = self._same_press_site()
		self._report_same_site(host)
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")
		logs = frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE})
		self._report_same_site(host)
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status, newer.sync_message), (host, None, None))
		self.assertEqual(self._desired(host), ["Active", "Suspended"])
		self.assertEqual(frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE}), logs + 1)
		log = frappe.get_last_doc("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE})
		self.assertIn(older.name, log.error)
		self.assertIn(newer.name, log.error)
		# the owner pays and runs again: one tenant a site again
		frappe.db.set_value("GX Tenant", older.name, "status", "ready")
		self._report_same_site(host)
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))
		self.assertEqual(self._desired(host), ["Active"])

	def test_a_suspended_owner_keeps_its_own_customers_other_tenant_listed(self):
		older, newer, host = self._same_press_site(same_account=True)
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")
		self._report_same_site(host)
		self.assertEqual(self._desired(host), ["Active", "Suspended"])

	def test_a_suspended_owner_alone_is_listed_once(self):
		_, tenant = self._direct()
		frappe.db.set_value("GX Tenant", tenant.name, "status", "suspended")
		logs = frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE})
		host = self._on_platform(tenant)
		self.assertEqual(self._desired(host), ["Suspended"])
		self.assertEqual(frappe.db.count("Error Log", {"method": site_sync.DUPLICATE_LOG_TITLE}), logs)

	# The Press-side job reads get_site_states first, acts, reports, and sends the platform list (match_all)
	# last: these call get_site_states without a match_all after the change, as the job sees it.

	def _rows(self, host):
		return [r for r in site_sync.get_site_states()["sites"] if r["site"].lower() == host]

	def _owner_and_unlisted_duplicate(self):
		older, newer, host = self._same_press_site()
		self._report_same_site(host)  # the last match_all: older owns the site, newer is Duplicate
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))
		return older, newer, host

	def test_an_owner_suspended_since_the_last_match_lists_a_live_duplicate_too(self):
		older, newer, host = self._owner_and_unlisted_duplicate()
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")  # the renewal job, mid-hour
		rows = self._rows(host)
		self.assertEqual(sorted(r["desired_state"] for r in rows), ["Active", "Suspended"])
		sub = frappe.db.get_value("GX Subscription", newer.subscription, ["name", "status"], as_dict=True)
		self.assertIn(
			{
				"site": host,
				"desired_state": "Active",
				"billing_status": sub.status,
				"overdue_invoice": sub.name,
				"suspended_by_billing": 0,
			},
			rows,
		)
		# read-only: the listing writes nothing
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))

	def test_an_owner_suspended_with_no_other_live_tenant_is_listed_once(self):
		older, newer, host = self._owner_and_unlisted_duplicate()
		_, paused = self._direct()
		frappe.db.set_value(
			"GX Tenant", paused.name, {"status": "suspended", "site_url": f"https://{host.upper()}"}
		)
		frappe.db.set_value("GX Tenant", newer.name, "status", "archived")
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")
		self.assertEqual([r["desired_state"] for r in self._rows(host)], ["Suspended"])

	def test_an_owner_running_with_an_unlisted_duplicate_is_listed_once(self):
		older, newer, host = self._owner_and_unlisted_duplicate()
		self.assertEqual([r["desired_state"] for r in self._rows(host)], ["Active"])

	def test_the_jobs_order_never_lists_only_suspended_while_another_tenant_runs(self):
		older, newer, host = self._same_press_site()

		def run():
			rows = self._rows(host)
			states = sorted(r["desired_state"] for r in rows)
			if frappe.db.get_value("GX Tenant", newer.name, "status") not in ("suspended", "archived"):
				self.assertIn("Active", states)  # else the job would suspend the site newer pays for
			held = len(set(states)) > 1
			site_sync.report_site_states(
				json.dumps([{"site": host, "platform_status": "Active", "action": "held" if held else ""}])
			)
			self._report_same_site(host)  # the platform list, last
			return states

		seen = [run(), run()]
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")  # unpaid
		seen += [run(), run()]
		frappe.db.set_value("GX Tenant", older.name, "status", "ready")  # paid
		seen += [run(), run()]
		frappe.db.set_value("GX Tenant", older.name, "status", "suspended")  # unpaid again
		seen += [run(), run()]
		self.assertEqual(
			seen,
			[
				["Active", "Active"],  # both had the site before match_all knew better
				["Active"],
				["Active", "Suspended"],  # held from the first run
				["Active", "Suspended"],
				["Active", "Active"],
				["Active"],
				["Active", "Suspended"],
				["Active", "Suspended"],
			],
		)

	def test_the_duplicate_message_names_whose_tenant_it_is(self):
		older, newer, host = self._same_press_site(same_account=True)
		self._report_same_site(host)
		newer.reload()
		self.assertEqual(newer.sync_status, "Duplicate")
		self.assertEqual(
			newer.sync_message, f"This customer's other tenant is already this Press site ({older.name})."
		)

	def test_a_duplicate_whose_site_leaves_the_list_is_not_on_platform(self):
		older, newer, host = self._same_press_site()
		frappe.db.set_value("GX Tenant", newer.name, "site_url", "https://erp.same-site.example.com")
		frappe.db.set_value("GX Tenant", older.name, "site_url", f"https://{host}")
		self._report_same_site(host)
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Duplicate"))
		# the custom domain the newer one was added by is no longer on the platform's list
		site_sync.report_platform_sites(_platform({"site": host, "domains": []}))
		newer.reload()
		self.assertEqual((newer.platform_site, newer.sync_status), (None, "Not on platform"))
		self.assertEqual(newer.sync_message, "This site is no longer on the platform's list of sites.")

	def test_a_report_reaches_every_live_tenant_on_the_site_but_not_an_archived_one(self):
		older, newer, host = self._same_press_site(suspended=True)
		_, archived = self._direct()
		frappe.db.set_value("GX Tenant", archived.name, {"status": "archived", "platform_site": host})
		out = site_sync.report_site_states(
			json.dumps([{"site": host, "platform_status": "Active", "action": "held", "message": "twice"}])
		)
		self.assertEqual(out, {"updated": 1})
		for tenant in (older, newer, archived):
			tenant.reload()
		self.assertEqual((older.sync_status, newer.sync_status), ("held", "held"))
		self.assertFalse(archived.sync_status)

	def test_role_required(self):
		self.assertEqual(
			frappe.get_all("Role", filters={"name": site_sync.SYNC_ROLE}, pluck="name"), [site_sync.SYNC_ROLE]
		)
		account, _, _ = self._direct_customer("active")
		calls = (
			lambda: site_sync.get_site_states(),
			lambda: site_sync.report_site_states("[]"),
			lambda: site_sync.report_platform_sites("[]"),
		)
		for user in ("Guest", account.user):
			frappe.set_user(user)
			for call in calls:
				with self.assertRaises(frappe.PermissionError):
					call()
		frappe.set_user("Administrator")
		self.assertEqual(site_sync.report_site_states("[]"), {"updated": 0})

	def test_role_holder_is_allowed(self):
		email = f"sync-{frappe.generate_hash(length=6)}@example.com"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Sync", "send_welcome_email": 0}
		).insert()
		user.add_roles(site_sync.SYNC_ROLE)
		frappe.set_user(user.name)
		self.assertIn("sites", site_sync.get_site_states())


class TestAddDirectSiteMatching(direct_tests.DirectCase):
	def test_core_sites_cannot_be_added(self):
		for site in ("core-test.tbogrowthx.com", "https://growthx-core.tbogrowthx.com/app", "tbocloud.in"):
			status, body = self._add(site=site)
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["site"]), site)
		with patch.dict(
			frappe.local.conf, {"growthx_core_sites": "erp.our-own.example.com, other.example.com"}
		):
			status, body = self._add(site="erp.our-own.example.com")
		self.assertEqual((status, list(body["error"]["fields"])), (422, ["site"]))
		self.assertEqual(frappe.db.count("GX Tenant", {"product": direct_tests.PRODUCT}), 0)

	def _press_site_with_domain(self):
		site_sync.report_platform_sites(
			json.dumps([{"site": "acme.press.example.com", "domains": ["erp.acme.example.com"]}])
		)

	def test_add_direct_site_refuses_another_customer_on_the_same_press_site(self):
		self._press_site_with_domain()
		status, body = self._add(site="acme.press.example.com")
		self.assertEqual(status, 201, body)
		self.assertEqual(self._tenant(body).platform_site, "acme.press.example.com")
		self.assertNotIn("duplicate_press_site", body["warnings"])
		# a new customer, by the site's custom domain
		status, body = self._add(
			site="erp.acme.example.com", email="other@else.example.com", phone="9811111111"
		)
		self.assertEqual(
			(status, body["error"]["code"], list(body["error"]["fields"])), (409, "site_exists", ["site"])
		)
		self.assertIsNone(frappe.db.exists("User", "other@else.example.com"))
		# an existing customer of their own
		status, body = self._add(
			site="theirs.example.com", email="third@else.example.com", phone="9822222222"
		)
		self.assertEqual(status, 201, body)
		status, body = self._add(
			site="erp.acme.example.com", email="third@else.example.com", phone="9822222222"
		)
		self.assertEqual((status, body["error"]["code"]), (409, "site_exists"))
		self.assertEqual(
			frappe.db.count("GX Tenant", {"product": direct_tests.PRODUCT, "status": ("!=", "archived")}), 2
		)

	def test_add_direct_site_refuses_another_customer_by_the_press_name(self):
		self._press_site_with_domain()
		status, body = self._add(site="erp.acme.example.com")
		self.assertEqual(status, 201, body)
		self.assertEqual(self._tenant(body).platform_site, "acme.press.example.com")
		status, body = self._add(
			site="acme.press.example.com", email="other@else.example.com", phone="9811111111"
		)
		self.assertEqual((status, body["error"]["code"]), (409, "site_exists"))
		# once that site is terminated, it can be added again
		_, _ = direct_tests._call(
			admin.terminate_tenant,
			{"id": frappe.db.get_value("GX Tenant", {"site_url": "https://erp.acme.example.com"})},
		)
		status, body = self._add(
			site="acme.press.example.com", email="other@else.example.com", phone="9811111111"
		)
		self.assertEqual(status, 201, body)

	def test_add_direct_site_same_customer_is_still_a_replay(self):
		self._press_site_with_domain()
		_, first = self._add(site="erp.acme.example.com")
		status, again = self._add(site="erp.acme.example.com")
		self.assertEqual(
			(status, again["created"], again["tenant"]["id"]), (200, False, first["tenant"]["id"])
		)
		# by its Press name, the same customer and product: already_added, as before
		status, body = self._add(site="acme.press.example.com")
		self.assertEqual((status, body["error"]["code"]), (409, "already_added"))

	def test_add_direct_site_same_customer_other_product_never_lists_the_site_twice(self):
		frappe.get_doc(
			{
				"doctype": "GX Product",
				"slug": "erpnext-direct-second",
				"product_name": "Second",
				"availability": "hidden",
			}
		).insert()
		direct_tests._plan("erpnext-direct-second-month", "erpnext-direct-second", "Second Monthly")
		self._press_site_with_domain()
		_, first = self._add(site="acme.press.example.com")
		status, body = self._add(site="erp.acme.example.com", plan="erpnext-direct-second-month")
		self.assertEqual(status, 201, body)
		self.assertIn("duplicate_press_site", body["warnings"])
		second = self._tenant(body)
		self.assertEqual((second.platform_site, second.sync_status), (None, "Duplicate"))
		self.assertEqual(
			second.sync_message,
			f"This customer's other tenant is already this Press site ({first['tenant']['id']}).",
		)
		frappe.set_user("Administrator")
		listed = [r["site"] for r in site_sync.get_site_states()["sites"]]
		self.assertEqual(listed.count("acme.press.example.com"), 1)

	def test_add_direct_site_next_to_a_suspended_owner_lists_both(self):
		frappe.get_doc(
			{
				"doctype": "GX Product",
				"slug": "erpnext-direct-second",
				"product_name": "Second",
				"availability": "hidden",
			}
		).insert()
		direct_tests._plan("erpnext-direct-second-month", "erpnext-direct-second", "Second Monthly")
		self._press_site_with_domain()
		_, first = self._add(site="acme.press.example.com")
		frappe.db.set_value("GX Tenant", first["tenant"]["id"], "status", "suspended")
		status, body = self._add(site="erp.acme.example.com", plan="erpnext-direct-second-month")
		self.assertEqual(status, 201, body)
		self.assertIn("duplicate_press_site", body["warnings"])
		second = self._tenant(body)
		self.assertEqual((second.platform_site, second.sync_status), ("acme.press.example.com", None))
		frappe.set_user("Administrator")
		desired = sorted(
			r["desired_state"]
			for r in site_sync.get_site_states()["sites"]
			if r["site"] == "acme.press.example.com"
		)
		self.assertEqual(desired, ["Active", "Suspended"])

	def test_add_direct_site_warns_when_not_on_platform_list(self):
		status, body = self._add()
		self.assertNotIn("not_on_platform_list", body["warnings"])  # no list known: nothing to compare with
		site_sync.report_platform_sites(json.dumps([{"site": "other.example.com", "domains": []}]))
		status, body = self._add(site="beta.example.com", email="beta@example.com", phone="9811111111")
		self.assertEqual(status, 201, body)
		self.assertIn("not_on_platform_list", body["warnings"])
		self.assertFalse(self._tenant(body).platform_site)
		site_sync.report_platform_sites(json.dumps([{"site": "gamma.example.com", "domains": []}]))
		status, body = self._add(site="gamma.example.com", email="gamma@example.com", phone="9822222222")
		self.assertNotIn("not_on_platform_list", body["warnings"])
		self.assertEqual(self._tenant(body).platform_site, "gamma.example.com")
