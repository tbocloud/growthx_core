"""Admin portal customers: admin.customer, admin.update_customer_status, admin.record_payment,
admin.audit_log."""

import json
import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import get_datetime, now_datetime

from growthx_core import accounts
from growthx_core.api.v1 import _core, admin
from growthx_core.billing import billing_details, payu
from growthx_core.provisioning import runner
from growthx_core.tests import test_locks
from growthx_core.tests.test_checkout_payu import DUBAI, IC, KERALA, ensure_erpnext_company, set_lut

PRODUCT = "test-admin-customers"
PLAN = "test-admin-customers-month"
YEAR_PLAN = "test-admin-customers-year"
LIFETIME_PLAN = "test-admin-customers-lifetime"
OTHER_PRODUCT = "test-admin-customers-other"


def _call(fn, data=None):
	frappe.local.form_dict = frappe._dict(data or {})
	frappe.local.request = None
	frappe.local.request_ip = "127.0.0.1"
	with (
		patch.object(_core, "_idempotency_key", return_value=None),
		patch.object(_core, "_require_auth"),  # the caller is an admin
		patch.object(frappe.db, "rollback"),  # an error response would roll back this test's data
	):
		response = fn()
	return response.status_code, json.loads(response.get_data())


class TestAdminCustomers(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if IC:
			ensure_erpnext_company()  # a Fiscal Year, for the LUT billing outside India needs

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.get_doc(
			{"doctype": "GX Product", "slug": PRODUCT, "product_name": "Test", "availability": "available"}
		).insert()
		frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": PLAN,
				"product": PRODUCT,
				"plan_name": "Test Growth",
				"billing_interval": "month",
				"price": 1000,
				"is_active": 1,
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": YEAR_PLAN,
				"product": PRODUCT,
				"plan_name": "Test Growth Yearly",
				"billing_interval": "year",
				"price": 10000,
				"is_active": 0,  # retired from the catalogue; can still be recorded
			}
		).insert()
		user, _ = accounts.create_customer_account(
			email="gx-admin-cust@example.com",
			full_name="Noor Admin",
			company="Noor Admin Solar",
			password="Long-Enough-Pass-91",
		)
		self.account = frappe.db.get_value("GX Account", {"user": user})
		self.trial_end = now_datetime() + timedelta(days=5)
		self.sub = frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": self.account,
				"plan": PLAN,
				"status": "trialing",
				"price": 1000,
				"trial_ends_at": self.trial_end,
			}
		).insert(ignore_permissions=True)
		self.site = frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": self.account,
				"product": PRODUCT,
				"subdomain": "noor-admin-x",
				"site_url": "https://noor-admin-x.example.com",
				"press_site_id": "noor-admin-x.example.com",
				"status": "ready",
				"country": "India",
			}
		).insert(ignore_permissions=True)
		self.press = MagicMock()
		self.client = patch.object(runner, "get_client", return_value=self.press)
		self.client.start()

	def tearDown(self):
		self.client.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _action(self, action, **extra):
		return _call(admin.update_customer_status, {"id": self.account, "action": action, **extra})

	def test_detail(self):
		status, body = _call(admin.customer, {"id": self.account})
		self.assertEqual(status, 200, body)
		self.assertEqual(
			(body["company"], body["contactName"], body["status"]),
			("Noor Admin Solar", "Noor Admin", "trial"),
		)
		self.assertEqual(body["country"], "India")
		self.assertEqual(get_datetime(body["trialEndsAt"].rstrip("Z")).date() is not None, True)
		self.assertEqual(
			body["sites"],
			[
				{
					"id": self.site.name,
					"productSlug": PRODUCT,
					"siteUrl": self.site.site_url,
					"status": "ready",
				}
			],
		)
		self.assertEqual(
			[(s["id"], s["plan"], s["status"]) for s in body["subscriptions"]],
			[(self.sub.name, "Test Growth", "trialing")],
		)
		self.assertEqual(body["history"], [])
		self.assertEqual(_call(admin.customer, {"id": "nope"})[0], 404)

	# ------------------------------------------------------------ where the customer is billed

	def _billing(self, **over):
		"""The customer's billing details (an Indian address unless `over` says otherwise)."""
		doc = frappe.get_doc("GX Account", self.account)
		payu.ensure_customer(doc)
		billing_details.save(doc, {**KERALA, **over})

	def _billed(self, body):
		return body["billingCountry"], body["exportBilling"]

	def test_detail_without_billing_details_says_billed_nowhere(self):
		status, body = _call(admin.customer, {"id": self.account})
		self.assertEqual(status, 200, body)
		self.assertEqual(self._billed(body), (None, False))
		self.assertEqual(body["country"], "India")  # the sign-up country says nothing about billing
		frappe.db.set_value("GX Account", self.account, "customer", None)  # no ERPNext Customer either
		self.assertEqual(self._billed(_call(admin.customer, {"id": self.account})[1]), (None, False))

	@unittest.skipUnless(IC, "billing details need India Compliance (CI installs it)")
	def test_detail_of_a_customer_billed_in_india(self):
		self._billing()
		status, body = _call(admin.customer, {"id": self.account})
		self.assertEqual(status, 200, body)
		self.assertEqual(self._billed(body), ("India", False))

	@unittest.skipUnless(IC, "billing details need India Compliance (CI installs it)")
	def test_detail_of_a_customer_billed_outside_india_is_an_export(self):
		set_lut()  # billing outside India is open (billing_details._require_lut)
		self._billing(**DUBAI)
		status, body = _call(admin.customer, {"id": self.account})
		self.assertEqual(status, 200, body)
		self.assertEqual(self._billed(body), ("United Arab Emirates", True))
		self.assertEqual(body["country"], "India")  # signed up in India, billed in the UAE
		# back to an Indian address: GST again
		self._billing()
		self.assertEqual(self._billed(_call(admin.customer, {"id": self.account})[1]), ("India", False))

	def test_extend_trial_from_the_later_of_now_and_trial_end(self):
		status, body = self._action("extend_trial", days=10)
		self.assertEqual(status, 200, body)
		new_end = frappe.db.get_value("GX Subscription", self.sub.name, "trial_ends_at")
		self.assertAlmostEqual((new_end - self.trial_end).total_seconds(), 10 * 86400, delta=2)
		self.assertEqual(body["history"][0]["action"], "extend_trial")

		# An already-ended trial extends from now.
		frappe.db.set_value(
			"GX Subscription", self.sub.name, "trial_ends_at", now_datetime() - timedelta(days=3)
		)
		self._action("extend_trial", days=2)
		new_end = frappe.db.get_value("GX Subscription", self.sub.name, "trial_ends_at")
		self.assertAlmostEqual((new_end - now_datetime()).total_seconds(), 2 * 86400, delta=60)

	def test_extend_trial_validation(self):
		for days in (None, 0, 31, "5", True, 2.5):
			status, body = self._action("extend_trial", days=days)
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["days"]), days)
		frappe.db.set_value("GX Account", self.account, "status", "active")
		status, body = self._action("extend_trial", days=5)
		self.assertEqual((status, body["error"]["code"]), (409, "invalid_transition"))

	def test_suspend_and_reactivate_take_the_sites_down_and_up(self):
		status, body = self._action("suspend")
		self.assertEqual((status, list(body["error"]["fields"])), (422, ["reason"]))

		status, body = self._action("suspend", reason="Chargeback")
		self.assertEqual(
			(status, body["status"], body["sites"][0]["status"]), (200, "suspended", "suspended")
		)
		self.press.suspend_site.assert_called_once_with("noor-admin-x.example.com")
		self.assertEqual(body["history"][-1]["details"], "trial → suspended: Chargeback")
		self.assertEqual(self._action("suspend", reason="again")[0], 409)

		status, body = self._action("reactivate")
		self.assertEqual((status, body["status"], body["sites"][0]["status"]), (200, "trial", "ready"))
		self.press.resume_site.assert_called_once_with("noor-admin-x.example.com")

	def test_reactivate_after_the_trial_ended_is_active(self):
		self._action("suspend", reason="Test")
		frappe.db.set_value(
			"GX Subscription", self.sub.name, "trial_ends_at", now_datetime() - timedelta(days=1)
		)
		status, body = self._action("reactivate")
		self.assertEqual((status, body["status"]), (200, "active"))

	def test_press_failure_keeps_that_site_and_says_so(self):
		self.press.suspend_site.side_effect = Exception("Press down")
		status, body = self._action("suspend", reason="Test")
		self.assertEqual((status, body["status"], body["sites"][0]["status"]), (200, "suspended", "ready"))
		self.assertIn(f"sites not changed, Press error: {self.site.name}", body["history"][-1]["details"])

	def _pay(self, **extra):
		data = {"id": self.account, "plan": YEAR_PLAN, "amount": 1000000, "reference": "UTR123", **extra}
		return _call(admin.record_payment, {"paidOn": "2026-11-01", **data})

	def test_record_payment_makes_the_customer_active_on_that_plan(self):
		status, body = self._pay()
		self.assertEqual((status, body["status"], body["plan"]), (200, "active", "Test Growth Yearly"), body)
		self.assertIsNone(body["trialEndsAt"])
		self.assertEqual(body["subscriptions"][-1]["status"], "active")
		sub = frappe.get_doc("GX Subscription", self.sub.name)
		self.assertEqual((sub.plan, sub.billing_interval, sub.price), (YEAR_PLAN, "year", 10000))
		self.assertEqual(
			(get_datetime(sub.current_period_end).date().isoformat(), sub.gateway, sub.last_payment_id),
			("2027-11-01", "manual", "UTR123"),
		)
		self.assertEqual(
			body["history"][-1]["details"],
			"trial → active: ₹ 10,000.00 for Test Growth Yearly (plan price ₹ 10,000.00 incl. GST) paid on 2026-11-01,"
			" reference UTR123, active until 2027-11-01",
		)
		self.assertEqual(body["history"][-1]["action"], "record_payment")
		self.assertEqual(self._billed(body), (None, False))  # no billing details
		status, body = self._pay()
		self.assertEqual((status, body["error"]["code"]), (409, "duplicate_payment"))
		frappe.db.set_value("GX Account", self.account, "status", "churned")
		self.assertEqual(self._pay(reference="UTR124")[1]["error"]["code"], "invalid_transition")

	def test_record_payment_renews_an_active_customer(self):
		frappe.db.set_value("GX Plan", PLAN, "gst_rate", 18)
		self._pay(plan=PLAN, amount=100000, paidOn="2026-10-01")
		# paid early: the new month starts at the current end
		status, body = self._pay(plan=PLAN, amount=100000, reference="UTR124", paidOn="2026-10-25")
		self.assertEqual((status, body["status"]), (200, "active"), body)
		self.assertEqual(
			body["history"][-1]["details"],
			"renewal: ₹ 1,000.00 for Test Growth (plan price ₹ 1,000.00 incl. GST) paid on 2026-10-25,"
			" reference UTR124, active until 2026-12-01",
		)
		# paid late: the new month starts on the day paid
		frappe.db.set_value("GX Subscription", self.sub.name, "current_period_end", "2026-10-15")
		self._pay(plan=PLAN, amount=100000, reference="UTR125", paidOn="2026-10-20")
		self.assertEqual(
			get_datetime(frappe.db.get_value("GX Subscription", self.sub.name, "current_period_end")).date(),
			get_datetime("2026-11-20").date(),
		)
		self.press.resume_site.assert_not_called()

	def test_record_payment_lifetime_never_expires(self):
		frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": LIFETIME_PLAN,
				"product": PRODUCT,
				"plan_name": "Lifetime",
				"billing_interval": "one_time",
				"price": 150000,
				"gst_included": 1,
				"is_active": 1,
			}
		).insert()
		self._pay(plan=PLAN, amount=100000, paidOn="2026-10-01")  # monthly first, then lifetime
		status, body = self._pay(plan=LIFETIME_PLAN, amount=15000000, reference="UTR200")
		self.assertEqual((status, body["status"], body["plan"]), (200, "active", "Lifetime"), body)
		self.assertIsNone(body["subscriptions"][-1]["currentPeriodEnd"])
		self.assertEqual(body["mrr"]["amount"], 0)
		price = frappe.utils.fmt_money(150000, currency="INR")  # the site's number format (CI: 150,000)
		self.assertEqual(
			body["history"][-1]["details"],
			f"plan change, Test Growth → Lifetime: {price} for Lifetime (plan price {price}"
			" incl. GST) paid on 2026-11-01,"
			" reference UTR200, active for life",
		)
		status, body = self._pay(plan=PLAN, amount=100000, reference="UTR201")
		self.assertEqual((status, body["error"]["code"]), (409, "invalid_transition"))

	def test_record_payment_brings_a_suspended_customers_sites_back(self):
		self._action("suspend", reason="Trial over")
		status, body = self._pay(plan=PLAN, amount=100000)
		self.assertEqual((status, body["status"], body["sites"][0]["status"]), (200, "active", "ready"))
		self.press.resume_site.assert_called_once_with("noor-admin-x.example.com")
		self.assertEqual(
			get_datetime(frappe.db.get_value("GX Subscription", self.sub.name, "current_period_end")).date(),
			get_datetime("2026-12-01").date(),
		)

	@unittest.skipUnless(IC, "billing details need India Compliance (CI installs it)")
	def test_record_payment_answers_where_the_customer_is_billed(self):
		"""The Record payment dialog reads it from the answer: outside India the amount due is the plan price,
		and the audit line says so, with no GST."""
		frappe.db.set_value("GX Plan", PLAN, {"gst_included": 0, "gst_rate": 18})  # "+ 18% GST" in India
		set_lut()
		self._billing(**DUBAI)
		status, body = self._pay(plan=PLAN, amount=100000)
		self.assertEqual((status, body["status"]), (200, "active"), body)
		self.assertEqual(self._billed(body), ("United Arab Emirates", True))
		details = body["history"][-1]["details"]
		self.assertIn(
			"₹ 1,000.00 for Test Growth (plan price ₹ 1,000.00 no GST (export of services)) paid on", details
		)
		self.assertNotIn("% GST", details)
		self.assertNotIn("incl. GST", details)

	@unittest.skipUnless(IC, "billing details need India Compliance (CI installs it)")
	def test_record_payment_for_a_client_billed_in_india_still_says_gst(self):
		frappe.db.set_value("GX Plan", PLAN, {"gst_included": 0, "gst_rate": 18})
		self._billing()
		status, body = self._pay(plan=PLAN, amount=118000)
		self.assertEqual((status, self._billed(body)), (200, ("India", False)), body)
		self.assertIn(
			"₹ 1,180.00 for Test Growth (plan price ₹ 1,000.00 + 18% GST) paid on",
			body["history"][-1]["details"],
		)

	def test_status_changes_and_payments_lock_the_account_in_a_fresh_transaction(self):
		writes = frappe.db.transaction_writes
		with test_locks.lock_spy(admin) as calls:
			status, body = self._action("suspend", reason="Test")
		self.assertEqual(status, 200, body)
		self.assertEqual(calls, [(self.account, writes)])  # before any write
		writes = frappe.db.transaction_writes
		with test_locks.lock_spy(admin) as calls:
			status, body = self._pay(plan=PLAN, amount=100000)
		self.assertEqual(status, 200, body)
		self.assertEqual(calls, [(self.account, writes)])

	def test_record_payment_cancelled_in_a_clash_with_a_payment_is_payment_in_progress(self):
		"""InnoDB cancels one side of a deadlock with an online payment being applied (which locks the invoice
		and Payment Request before the account): the admin is told to try again, not shown a 500."""
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with patch.object(payu, "cancel_open_checkouts", side_effect=clash):
			status, body = self._pay(plan=PLAN, amount=100000)
		self.assertEqual((status, body["error"]["code"]), (409, "payment_in_progress"), body)

	def test_record_payment_validation(self):
		for extra, field in (
			({"amount": 0}, "amount"),
			({"amount": 99.5}, "amount"),
			({"amount": True}, "amount"),
			({"paidOn": "01-11-2026"}, "paidOn"),
			({"paidOn": "2026-11-1"}, "paidOn"),
			({"paidOn": "2999-01-01"}, "paidOn"),
			({"reference": ""}, "reference"),
			({"plan": "nope"}, "plan"),
		):
			status, body = self._pay(**extra)
			self.assertEqual((status, list(body["error"]["fields"])), (422, [field]), extra)
		frappe.get_doc(
			{
				"doctype": "GX Product",
				"slug": OTHER_PRODUCT,
				"product_name": "Other",
				"availability": "available",
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": f"{OTHER_PRODUCT}-month",
				"product": OTHER_PRODUCT,
				"plan_name": "Other",
				"billing_interval": "month",
				"price": 500,
			}
		).insert()
		status, body = self._pay(plan=f"{OTHER_PRODUCT}-month")
		self.assertEqual((status, list(body["error"]["fields"])), (422, ["plan"]))
		self.assertEqual(self._pay(id="nope")[0], 404)
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "trial")

	def test_audit_log(self):
		self._action("suspend", reason="Audit me")
		status, body = _call(admin.audit_log, {"entityType": "customer", "entityId": self.account})
		self.assertEqual(status, 200, body)
		self.assertEqual(body["total"], 1)
		item = body["items"][0]
		self.assertEqual(
			(item["action"], item["entityType"], item["entityId"], item["entityLabel"], item["actor"]),
			("suspend", "customer", self.account, "Noor Admin Solar", "Administrator"),
		)
		today = now_datetime().date().isoformat()
		self.assertEqual(
			_call(admin.audit_log, {"entityId": self.account, "from": today, "to": today})[1]["total"], 1
		)
		self.assertEqual(
			_call(admin.audit_log, {"entityId": self.account, "to": "2000-01-01"})[1]["total"], 0
		)
		self.assertEqual(_call(admin.audit_log, {"entityType": "nope"})[0], 422)
		self.assertEqual(_call(admin.audit_log, {"from": "2026-12-01", "to": "2026-01-01"})[0], 422)
