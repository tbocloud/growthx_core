"""Database and disk size on customer.sites and customer.site (ERPNext Direct), with the plan's limits."""

import json
from unittest.mock import patch

import frappe

from growthx_core.api.v1 import customer
from growthx_core.billing import site_sync, site_usage
from growthx_core.tests.test_admin_direct import _call
from growthx_core.tests.test_renewals import PLAN, RenewalsCase

USAGE = {"database_mb": 4567, "disk_mb": 22340, "measured_at": "2026-12-05T12:00:06+05:30"}


class TestSiteUsage(RenewalsCase):
	def _tenant(self, account=None, usage=USAGE, on_list=True, platform_site=True, name=None):
		"""An imported tenant of `account` that the stored platform list has (with `usage`, if any)."""
		account, _sub, tenant = self._customer("imported", "active", account=account)
		host = name or site_sync.host_of(tenant.site_url)
		if platform_site:
			frappe.db.set_value("GX Tenant", tenant.name, "platform_site", host)
		tenant.reload()
		tenant.row = {"site": host, **({"usage": usage} if usage is not None else {})}
		tenant.on_list = on_list
		return account, tenant

	def _store(self, *tenants, extra=()):
		rows = [t.row for t in tenants if t.on_list] + list(extra)
		frappe.db.set_single_value(
			site_sync.SETTINGS,
			{"platform_sites": json.dumps(rows), "platform_sites_at": frappe.utils.now_datetime()},
		)

	def _as(self, account):
		frappe.set_user(frappe.db.get_value("GX Account", account.name, "user"))

	def _site(self, account, tenant):
		self._as(account)
		status, body = _call(customer.site, {"id": tenant.name})
		self.assertEqual(status, 200, body)
		return body["usage"]

	def _limits(self, database=0, disk=0):
		frappe.db.set_value("GX Plan", PLAN, {"database_limit_gb": database, "disk_limit_gb": disk})

	def test_an_imported_tenant_gets_its_sizes_in_utc_and_no_limits(self):
		account, tenant = self._tenant()
		self._store(tenant)
		self.assertEqual(
			self._site(account, tenant),
			{
				"databaseMb": 4567,
				"diskMb": 22340,
				"measuredAt": "2026-12-05T06:30:06Z",
				"databaseLimitMb": None,
				"diskLimitMb": None,
			},
		)

	def test_the_plan_limits_come_in_mb(self):
		account, tenant = self._tenant()
		self._store(tenant)
		self._limits(10, 2.5)
		usage = self._site(account, tenant)
		self.assertEqual((usage["databaseLimitMb"], usage["diskLimitMb"]), (10240, 2560))
		self._limits(10, 0)  # 0 is no limit
		usage = self._site(account, tenant)
		self.assertEqual((usage["databaseLimitMb"], usage["diskLimitMb"]), (10240, None))

	def test_no_subscription_means_no_limits(self):
		account, tenant = self._tenant()
		self._store(tenant)
		self._limits(10, 2)
		frappe.db.set_value("GX Tenant", tenant.name, "subscription", None)
		usage = self._site(account, tenant)
		self.assertEqual(
			(usage["databaseMb"], usage["databaseLimitMb"], usage["diskLimitMb"]), (4567, None, None)
		)

	def test_matching_ignores_case(self):
		account, tenant = self._tenant(name="Acme-ERP.Example.com")
		tenant.row["site"] = "ACME-erp.example.COM"
		self._store(tenant)
		self.assertEqual(self._site(account, tenant)["databaseMb"], 4567)

	def test_null_when_there_is_nothing_to_show(self):
		bad = {
			"a string": "4567 MB",
			"a negative": {**USAGE, "disk_mb": -1},
			"a bad date": {**USAGE, "measured_at": "yesterday"},
			"no date": {"database_mb": 1, "disk_mb": 2},
			"a missing size": {"disk_mb": 2, "measured_at": USAGE["measured_at"]},
			"a size as text": {**USAGE, "database_mb": "4567"},
			"a boolean size": {**USAGE, "database_mb": True},
			"a list": [USAGE],
		}
		account, _ = self._tenant()
		cases = {
			"no platform_site": self._tenant(account, platform_site=False)[1],
			"no row": self._tenant(account, on_list=False)[1],
			"a row without usage": self._tenant(account, usage=None)[1],
		}
		for label, usage in bad.items():
			cases[label] = self._tenant(account, usage=usage)[1]
		self._store(*cases.values())
		for label, tenant in cases.items():
			self.assertIsNone(self._site(account, tenant), label)

	def test_another_accounts_site_is_a_404(self):
		_, tenant = self._tenant()
		self._store(tenant)
		stranger, _ = self._tenant()
		self._as(stranger)
		status, body = _call(customer.site, {"id": tenant.name})
		self.assertEqual((status, body["error"]["code"]), (404, "not_found"))

	def _list(self):
		"""(the response body, how many queries it took)."""
		real, queries = frappe.db.sql, []

		def counting(*args, **kwargs):
			queries.append(1)
			return real(*args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=counting):
			status, body = _call(customer.sites)
		self.assertEqual(status, 200)
		return body, len(queries)

	def test_the_list_has_usage_per_site_and_no_query_per_row(self):
		account, first = self._tenant()
		self._limits(1)
		self._store(first)
		self._as(account)
		self._list()  # warms what a first request loads once (roles, caches)
		body, q_one = self._list()
		self.assertEqual(len(body["items"]), 1)
		frappe.set_user("Administrator")
		extra = [self._tenant(account)[1] for _ in range(3)]
		plain = self._tenant(account, platform_site=False)[1]
		self._store(first, *extra, plain)
		self._as(account)
		body, q_five = self._list()
		self.assertEqual(len(body["items"]), 5)
		self.assertEqual(q_one, q_five, "the list must not query per row")
		by_id = {r["id"]: r["usage"] for r in body["items"]}
		self.assertIsNone(by_id[plain.name])
		self.assertEqual(by_id[first.name]["databaseLimitMb"], 1024)
		self.assertEqual(by_id[extra[0].name]["diskMb"], 22340)

	def test_the_real_job_sample_with_microseconds(self):
		account, tenant = self._tenant(usage={**USAGE, "measured_at": "2026-12-05T12:00:03.286470+05:30"})
		self._store(tenant)
		self.assertEqual(self._site(account, tenant)["measuredAt"], "2026-12-05T06:30:03Z")

	def test_an_extreme_value_nulls_only_its_own_site(self):
		account, good = self._tenant()
		_, huge = self._tenant(account, usage={**USAGE, "database_mb": 10**400})
		_, early = self._tenant(account, usage={**USAGE, "measured_at": "0001-01-01T00:00:00+05:30"})
		self._store(good, huge, early)
		self._as(account)
		status, body = _call(customer.sites)
		self.assertEqual(status, 200)
		by_id = {r["id"]: r["usage"] for r in body["items"]}
		self.assertEqual(by_id[good.name]["databaseMb"], 4567)
		self.assertIsNone(by_id[huge.name])
		self.assertIsNone(by_id[early.name])

	def test_a_limit_under_half_a_mb_is_no_limit(self):
		account, tenant = self._tenant()
		self._store(tenant)
		self._limits(0.0004, 1)
		usage = self._site(account, tenant)
		self.assertEqual((usage["databaseLimitMb"], usage["diskLimitMb"]), (None, 1024))

	def test_the_platform_list_is_read_once_per_list_request(self):
		account, first = self._tenant()
		others = [self._tenant(account)[1] for _ in range(4)]
		self._store(first, *others)
		self._as(account)
		with patch.object(site_sync, "_platform_list", wraps=site_sync._platform_list) as read:
			status, body = _call(customer.sites)
		self.assertEqual((status, len(body["items"]), read.call_count), (200, 5, 1))

	def test_helper_sizes_are_whole_numbers(self):
		rows = [{"site": "a.example.com", "usage": {**USAGE, "database_mb": 10.6}}]
		self.assertEqual(site_usage.usage_index(rows)["a.example.com"]["databaseMb"], 11)

	def test_a_plan_cannot_have_a_negative_limit(self):
		plan = frappe.get_doc("GX Plan", PLAN)
		plan.disk_limit_gb = -1
		self.assertRaises(frappe.ValidationError, plan.save)
