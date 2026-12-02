"""Queueing a payment for tboindia: the switch, one row per payment inside the payment's transaction,
a failure never stopping the payment, and no call to tboindia while a payment is applied."""

from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts
from growthx_core.billing import payments
from growthx_core.billing.tboindia import sync

PREFIX = "gx-tbo-test"
PRODUCT = f"{PREFIX}-product"
PLAN = f"{PREFIX}-plan"


def set_mode(value):
	frappe.db.set_single_value(sync.SETTINGS, "tboindia_sales_orders", value)


class TestTboindiaSync(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.get_doc(
			{"doctype": "GX Product", "slug": PRODUCT, "product_name": "Test", "availability": "available"}
		).insert()
		self.plan = frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": PLAN,
				"product": PRODUCT,
				"plan_name": "Test Growth",
				"billing_interval": "month",
				"price": 1180,
				"gst_included": 1,
				"gst_rate": 18,
				"is_active": 1,
			}
		).insert()
		user, _ = accounts.create_customer_account(
			email=f"{PREFIX}-cust@example.com",
			full_name="Cust Omer",
			company="Customer tbo",
			password="Long-Enough-Pass-91",
		)
		self.account = frappe.db.get_value("GX Account", {"user": user})
		frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": self.account,
				"plan": PLAN,
				"product": PRODUCT,
				"status": "trialing",
				"price": 1180,
				"gst_included": 1,
				"gst_rate": 18,
			}
		).insert(ignore_permissions=True)
		self.before = set(frappe.get_all(sync.DOCTYPE, pluck="name"))
		self.enqueue = patch("frappe.enqueue")
		self.enqueue_mock = self.enqueue.start()

	def tearDown(self):
		self.enqueue.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _pay(self, reference="UTR-1", sales_invoice=None):
		account = frappe.get_doc("GX Account", self.account)
		return payments.apply_payment(
			account, self.plan, reference, date.today(), "manual", amount=1180, sales_invoice=sales_invoice
		)

	def _rows(self):
		return [
			r
			for r in frappe.get_all(sync.DOCTYPE, {"account": self.account}, ["*"])
			if r.name not in self.before
		]

	def test_mode_reads_the_setting_and_anything_else_is_off(self):
		for value in ("off", "dry_run", "on"):
			set_mode(value)
			self.assertEqual(sync.mode(), value)
		set_mode("")
		self.assertEqual(sync.mode(), "off")

	def test_off_queues_nothing(self):
		set_mode("off")
		self._pay()
		self.assertEqual(self._rows(), [])
		self.enqueue_mock.assert_not_called()

	def test_on_queues_one_row_in_the_payment_transaction(self):
		set_mode("on")
		sub, _details, _end = self._pay()
		rows = self._rows()
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(row.status, "pending")
		self.assertEqual(row.amount, 1180)
		self.assertEqual(row.plan, PLAN)
		self.assertEqual(row.product, PRODUCT)
		self.assertEqual(row.subscription, sub.name)
		self.assertEqual(row.reference, "UTR-1")
		self.assertEqual(row.key, f"GX-PAY-{row.name}")
		self.enqueue_mock.assert_not_called()  # only once the payment commits
		frappe.db.after_commit.run()
		self.enqueue_mock.assert_called_once_with(
			"growthx_core.billing.tboindia.sync.process", row_name=row.name, queue="short"
		)
		# Part of the payment's transaction: undone with it.
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(sync.DOCTYPE, row.name))

	def test_the_invoice_name_is_the_key_and_a_repeat_adds_no_second_row(self):
		set_mode("dry_run")
		account = frappe.get_doc("GX Account", self.account)
		invoice = f"{PREFIX}-SINV-1"
		sub = frappe.db.get_value("GX Subscription", {"account": self.account})
		# No real Sales Invoice in this test: skip the link check on it.
		with patch.object(frappe.model.document.Document, "_validate_links"):
			first = sync.queue_payment(account, sub, self.plan, "R", date.today(), "manual", 1180, invoice)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, first, "key"), invoice)
		again = sync.queue_payment(account, sub, self.plan, "R", date.today(), "manual", 1180, invoice)
		self.assertEqual(again, first)

	def test_queue_failure_never_blocks_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		with patch.object(sync, "mode", side_effect=[RuntimeError("boom")]):
			self._pay()
		self.assertEqual(self._rows(), [])
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "active")
		logged = frappe.get_all(
			"Error Log", {"method": sync.ALERT, "creation": (">=", started)}, pluck="name"
		)
		self.assertEqual(len(logged), 1)

	def test_payment_never_calls_tboindia(self):
		set_mode("on")

		def fail(*args, **kwargs):
			raise AssertionError("a payment must not call tboindia")

		with patch("requests.Session.request", side_effect=fail):
			self._pay()
		self.assertEqual(len(self._rows()), 1)

	def test_a_bad_plan_price_never_blocks_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		account = frappe.get_doc("GX Account", self.account)
		with patch("growthx_core.partners.commissions.plan_gross_paise", side_effect=ValueError("bad price")):
			payments.apply_payment(account, self.plan, "UTR-2", date.today(), "manual", sales_invoice=None)
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)
		self.assertEqual(self._rows(), [])
		self.assertEqual(
			len(frappe.get_all("Error Log", {"method": sync.ALERT, "creation": (">=", started)})), 1
		)

	def test_an_enqueue_failure_at_commit_never_fails_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		self.enqueue_mock.side_effect = ConnectionError("redis down")
		self._pay()
		frappe.db.after_commit.run()  # what the payment's commit does; must not raise
		rows = self._rows()
		self.assertEqual([r.status for r in rows], ["pending"])
		self.assertEqual(
			len(frappe.get_all("Error Log", {"method": sync.ALERT, "creation": (">=", started)})), 1
		)
