"""Online checkout with PayU: billing.create_checkout, billing.checkout_status and the Payment Entry hook.

frappe_payu isn't installed in CI, so the PayU parts (Payment Request link, payment attempt) are
mocked (the gateway account and the payment attempt); the Sales Invoice, the Payment Request and the
Payment Entry are real ERPNext documents.
"""

import json
import unittest
from contextlib import contextmanager
from unittest.mock import call, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt, fmt_money, getdate, now_datetime, nowdate
from werkzeug.test import EnvironBuilder

from growthx_core import accounts, support
from growthx_core.api.v1 import _core, billing
from growthx_core.api.v1 import customer as customer_api
from growthx_core.billing import billing_details, closing, payments, payu, tax_invoice
from growthx_core.billing.payu import start_attempt as real_start_attempt  # setUp mocks payu.start_attempt
from growthx_core.provisioning import press, runner
from growthx_core.setup import seed
from growthx_core.tests import test_locks

COMPANY = "GX Checkout Test Company"
PRODUCT = "test-checkout"
PLAN = "test-checkout-lifetime"
ITEM = "GX-TEST-CHECKOUT-ITEM"
IC = "india_compliance" in frappe.get_installed_apps()
KERALA = {
	"billingName": None,
	"addressLine1": "1 Test Street",
	"addressLine2": None,
	"city": "Kochi",
	"state": "Kerala",
	"pincode": "682001",
	"gstin": None,
}
KERALA_GSTIN = "32AABCK1234M1ZT"  # a customer's; 32AAVFT5109L1ZQ is the seller's own
# A client outside India: an export of services, without GST, under the LUT (TEST_ARN, a made-up one)
DUBAI = {
	"country": "United Arab Emirates",
	"addressLine1": "Office 1204, Business Bay Tower",
	"city": "Dubai",
	"state": "Dubai",
	"pincode": None,
	"taxId": "100123456700003",
}
TEST_ARN = "AD3203269999999"
LUT_TEXT = "Supply meant for export of services under LUT without payment of integrated tax"
FORM = {"url": "https://test.payu.in/_payment", "params": {"key": "k", "txnid": "PAYUtest", "hash": "h"}}


def lut_year(offset: int = 0) -> str:
	"""This financial year as GX Billing Settings holds it ("2026-27"), or `offset` years from it."""
	from growthx_core.setup import gst

	short = gst.naming_fiscal_year(frappe._dict(posting_date=nowdate()))
	start = 2000 + int(short[:2]) + offset
	return f"{start}-{(start + 1) % 100:02d}"


def set_lut(arn=TEST_ARN, year=None):
	"""GX Billing Settings' LUT (the go-live switch for billing outside India), for this financial year unless
	`year` says otherwise. Needs a Fiscal Year (ensure_erpnext_company)."""
	frappe.db.set_single_value(
		"GX Billing Settings", {"lut_arn": arn, "lut_financial_year": lut_year() if year is None else year}
	)


def item_gst() -> dict:
	"""India Compliance requires an HSN/SAC code on sales items."""
	if not IC:
		return {}
	from growthx_core.setup import gst

	return {"gst_hsn_code": seed._ensure_sac(gst.DEFAULT_SAC)}


def ensure_erpnext_company():
	"""A company to invoice from, on a site where ERPNext's setup wizard never ran (CI). Committed
	once; later runs find it."""
	from erpnext.setup.setup_wizard.operations import install_fixtures

	if not frappe.db.exists("Warehouse Type", "Transit"):
		install_fixtures.install("India")
	today = getdate(nowdate())
	year = today.year if today.month >= 4 else today.year - 1
	if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{year}-04-01"}):
		frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": f"{year}-{year + 1} GX",
				"year_start_date": f"{year}-04-01",
				"year_end_date": f"{year + 1}-03-31",
			}
		).insert()
	if not frappe.db.exists("Company", COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": "GXCT",
				"default_currency": "INR",
				"country": "India",
				"chart_of_accounts": "Standard",
			}
		).insert()
	if not frappe.db.get_single_value("Selling Settings", "selling_price_list"):
		if not frappe.db.exists("Price List", "Standard Selling"):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": "Standard Selling",
					"selling": 1,
					"currency": "INR",
				}
			).insert()
		frappe.db.set_single_value("Selling Settings", "selling_price_list", "Standard Selling")
	frappe.db.commit()


def ensure_gst_company():
	"""The company's GST set-up (growthx_core.setup.gst without the plan items), committed once."""
	from growthx_core.setup import gst

	with patch.dict(frappe.local.conf, {"growthx_company": COMPANY}):
		gst._seller(COMPANY)
		gst._tax_templates(COMPANY)
		gst._series()
		gst._gst_settings()
		gst._address_template()
		gst._print_format()
	frappe.db.commit()


def make_plan():
	"""PRODUCT, its Item ITEM and the plan PLAN (₹1,50,000 once, GST 18% included). Returns the plan."""
	frappe.get_doc(
		{
			"doctype": "GX Product",
			"slug": PRODUCT,
			"product_name": "Checkout Test",
			"availability": "available",
		}
	).insert()
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": ITEM,
			"item_name": "Checkout Test Lifetime",
			"item_group": "Services",
			"stock_uom": "Nos",
			"is_stock_item": 0,
			**item_gst(),
		}
	).insert()
	return frappe.get_doc(
		{
			"doctype": "GX Plan",
			"plan_id": PLAN,
			"product": PRODUCT,
			"plan_name": "Lifetime",
			"billing_interval": "one_time",
			"price": 150000,
			"gst_included": 1,
			"gst_rate": 18,
			"is_active": 1,
			"item": ITEM,
		}
	).insert()


def make_customer(email, company):
	"""(user, GX Account) of a customer trialing PLAN, with an ERPNext Customer and Kerala billing details."""
	user, _ = accounts.create_customer_account(
		email=email, full_name="Checkout Test", company=company, password="Long-Enough-Pass-91"
	)
	account = frappe.db.get_value("GX Account", {"user": user})
	frappe.get_doc(
		{
			"doctype": "GX Subscription",
			"account": account,
			"plan": PLAN,
			"status": "trialing",
			"price": 150000,
		}
	).insert(ignore_permissions=True)
	doc = frappe.get_doc("GX Account", account)
	payu.ensure_customer(doc)
	billing_details.save(doc, KERALA)
	return user, account


@contextmanager
def print_view():
	"""What Frappe's print view needs in a test. CI's bench has no built assets (bench init
	--skip-assets), so include_style('print.bundle.css') would find no assets.json; and the website
	router reads the request's environ. Yields the request."""
	with patch("frappe.utils.get_assets_json", return_value={}):
		request = EnvironBuilder(path="/api/method/growthx_core.api.v1.customer.invoice_pdf").get_request()
		previous = getattr(frappe.local, "request", None)
		frappe.local.request = request
		try:
			yield request
		finally:
			frappe.local.request = previous


def _last_error() -> str:
	"""The newest Error Log, for assert messages: a 500's traceback is only there (e.g. on CI)."""
	row = frappe.get_all("Error Log", fields=["method", "error"], order_by="creation desc", limit=1)
	return f"{row[0].method}\n{row[0].error}" if row else "no Error Log"


REQUEST = "gx_test_request"


@contextmanager
def request_transaction():
	"""frappe.db.rollback and commit as they act on a request, on a savepoint taken here: a rollback undoes
	what the request wrote since it began or last committed, and a commit keeps it. The test's own records,
	made before the request, stay (tearDown rolls them back)."""
	real_rollback = frappe.db.rollback
	frappe.db.savepoint(REQUEST)

	def rollback(*, save_point=None, chain=False):
		real_rollback(save_point=save_point or REQUEST)

	def commit(*, chain=False):
		frappe.db.savepoint(REQUEST)  # a savepoint of the same name replaces the old one

	with (
		patch.object(frappe.db, "rollback", side_effect=rollback),
		patch.object(frappe.db, "commit", side_effect=commit),
	):
		yield


def _call(fn, data=None, request=None, real_rollback=False):
	"""`real_rollback`: the request's rollbacks and commits act on its own writes (request_transaction).
	Otherwise rollback is mocked out: an error response would roll back this test's data."""
	frappe.local.form_dict = frappe._dict(data or {})
	frappe.local.request = request
	frappe.local.request_ip = "127.0.0.1"
	with (
		patch.object(_core, "_idempotency_key", return_value=None),
		patch.object(_core, "_check_rate_limit"),
		patch.object(_core, "_require_auth"),  # the caller is frappe.session.user
		request_transaction() if real_rollback else patch.object(frappe.db, "rollback"),
	):
		response = fn()
	if response.mimetype != "application/json":
		return response.status_code, response  # a file download
	return response.status_code, json.loads(response.get_data())


@unittest.skipUnless(IC, "GST invoices need India Compliance (CI installs it)")
class TestCheckoutPayU(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		ensure_erpnext_company()
		ensure_gst_company()

	def setUp(self):
		self.started = now_datetime()
		frappe.set_user("Administrator")
		self.plan = make_plan()
		self.user, self.account = self._customer("gx-checkout@example.com", "Checkout Solar")
		self.patches = [
			patch.dict(frappe.local.conf, {"growthx_company": COMPANY}),
			patch.object(payu, "gateway_account", return_value="PayU-test - INR - GXCT"),
			patch.object(payu, "start_attempt", return_value=FORM),
			patch.object(runner, "get_client"),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in reversed(self.patches):
			p.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _customer(self, email, company):
		return make_customer(email, company)

	def _checkout(self, user=None, real_rollback=False, **data):
		frappe.set_user(user or self.user)
		try:
			return _call(billing.create_checkout, {"planId": PLAN, **data}, real_rollback=real_rollback)
		finally:
			frappe.set_user("Administrator")

	def _status(self, user=None, **data):
		frappe.set_user(user or self.user)
		try:
			return _call(billing.checkout_status, data)
		finally:
			frappe.set_user("Administrator")

	def _pay(self, invoice, amount=None):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		pe = get_payment_entry("Sales Invoice", invoice, party_amount=amount)
		pe.reference_no = "PAYU-TEST"
		pe.reference_date = nowdate()
		pe.insert()
		pe.submit()
		return pe

	def test_checkout_invoices_the_plan_and_returns_payus_form(self):
		status, body = self._checkout()
		self.assertEqual(status, 201, body)
		self.assertEqual(body["provider"], "payu")
		self.assertEqual(body["redirect"], {"url": FORM["url"], "method": "POST", "fields": FORM["params"]})
		self.assertEqual(body["amount"]["amount"], 15000000)  # paise
		self.assertEqual(body["invoice"]["total"]["amount"], 15000000)
		checkout = frappe.get_doc("GX Checkout", body["reference"])
		self.assertEqual((checkout.account, checkout.plan, checkout.status), (self.account, PLAN, "pending"))
		si = frappe.get_doc("Sales Invoice", checkout.sales_invoice)
		self.assertEqual((si.docstatus, si.grand_total, si.company), (1, 150000, COMPANY))
		self.assertEqual(si.customer, frappe.db.get_value("GX Account", self.account, "customer"))
		self.assertEqual((si.items[0].item_code, si.items[0].rate), (ITEM, 150000))
		pr = frappe.get_doc("Payment Request", checkout.payment_request)
		self.assertEqual((pr.reference_doctype, pr.reference_name), ("Sales Invoice", si.name))
		self.assertEqual(
			(pr.docstatus, pr.status, pr.mute_email, pr.grand_total), (1, "Requested", 1, 150000)
		)

	def test_a_second_checkout_reuses_the_open_invoice(self):
		_, first = self._checkout()
		status, second = self._checkout()
		self.assertEqual(status, 201, second)
		self.assertEqual(second["reference"], first["reference"])
		self.assertEqual(
			frappe.db.count("Sales Invoice", {"customer": self._erp_customer(), "docstatus": 1}), 1
		)

	def test_a_price_change_cancels_the_unpaid_checkout(self):
		_, first = self._checkout()
		old_invoice = frappe.db.get_value("GX Checkout", first["reference"], "sales_invoice")
		frappe.db.set_value("GX Plan", PLAN, "price", 120000)
		status, second = self._checkout()
		self.assertEqual(status, 201, second)
		self.assertNotEqual(second["reference"], first["reference"])
		self.assertEqual(frappe.db.get_value("GX Checkout", first["reference"], "status"), "cancelled")
		self.assertEqual(frappe.db.get_value("Sales Invoice", old_invoice, "docstatus"), 2)
		self.assertEqual(second["invoice"]["total"]["amount"], 12000000)

	def test_paying_the_invoice_activates_the_plan(self):
		_, body = self._checkout()
		invoice = frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice")
		pe = self._pay(invoice)

		checkout = frappe.get_doc("GX Checkout", body["reference"])
		self.assertEqual((checkout.status, checkout.payment_entry), ("paid", pe.name))
		sub = frappe.get_doc("GX Subscription", {"account": self.account})
		self.assertEqual((sub.status, sub.billing_interval, sub.gateway), ("active", "one_time", "payu"))
		self.assertIsNone(sub.current_period_end)
		self.assertEqual(sub.last_payment_id, checkout.name)
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "active")
		log = frappe.get_last_doc("GX Audit Log", {"reference_name": self.account})
		self.assertEqual(log.action, "customer.online_payment")
		self.assertIn(invoice, log.details)

		status, again = self._checkout()
		self.assertEqual((status, again["error"]["code"]), (409, "invalid_transition"))

	def test_activation_says_the_account_was_not_locked_afresh(self):
		"""_activate locks its checkout first, inside the Payment Entry's on_submit, so it can't use
		lock_account: apply_payment reads the customer's sites by name under lock instead (fresh=False)."""
		_, body = self._checkout()
		invoice = frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice")
		with patch.object(payments, "apply_payment", wraps=payments.apply_payment) as spy:
			self._pay(invoice)
		spy.assert_called_once()
		self.assertIs(spy.call_args.kwargs.get("fresh"), False)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "paid")

	def test_a_part_paid_invoice_is_never_replaced(self):
		_, body = self._checkout()
		self._pay(frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice"), amount=50000)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "pending")
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "trialing"
		)
		frappe.db.set_value("GX Plan", PLAN, "price", 120000)
		status, again = self._checkout()
		self.assertEqual((status, again["error"]["code"]), (409, "payment_in_progress"))

	def test_checkout_locks_the_account_in_a_fresh_transaction(self):
		"""So the open checkouts, the invoice's outstanding amount and the attempts read after the lock are
		current: a checkout paid while this request waited is never offered again or cancelled."""
		writes = frappe.db.transaction_writes
		with test_locks.lock_spy(billing) as calls:
			status, body = self._checkout()
		self.assertEqual(status, 201, body)
		self.assertEqual(calls, [(self.account, writes)])  # before any write

	def test_a_checkout_cancelled_in_a_clash_with_a_payment_is_payment_in_progress(self):
		"""InnoDB cancels one side of a deadlock with a payment being applied (which locks the invoice and
		Payment Request before the account): the customer is told to try again, not shown a 500."""
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with patch.object(payu, "_open_checkout", side_effect=clash):
			status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (409, "payment_in_progress"), body)

	def test_a_deadlock_while_activating_is_raised_not_marked(self):
		"""A deadlock has already undone the whole transaction, the Payment Entry and the savepoint with it:
		the payment's caller must fail and be retried (frappe_payu's reconcile), not roll back to the
		savepoint and mark the checkout needs_attention."""
		_, body = self._checkout()
		row = self._checkout_docs(body["reference"])
		frappe.db.set_value("Sales Invoice", row.sales_invoice, "outstanding_amount", 0)  # as once paid
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with (
			patch.object(payments, "apply_payment", side_effect=clash),
			patch.object(frappe.db, "rollback") as rollback,
		):
			with self.assertRaises(frappe.QueryDeadlockError):
				payu._activate(body["reference"], "PE-DEADLOCK", getdate(nowdate()))
		rollback.assert_not_called()
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "pending")

	def test_a_checkout_replaced_while_its_payment_request_was_made_starts_no_attempt(self):
		"""frappe_payu commits while the Payment Request is made (its PayU link, in before_submit), which ends
		the account lock, so another checkout request may replace this checkout meanwhile. Locked again,
		this one stops (409), and PayU is never asked for an attempt."""
		real = payu._payment_request

		def made_then_replaced(invoice, account, gateway):
			name = real(invoice, account, gateway)
			checkout = frappe.db.get_value("GX Checkout", {"sales_invoice": invoice})
			frappe.db.set_value("GX Checkout", checkout, "status", "cancelled")  # the other request
			return name

		attempts = payu.start_attempt.call_count  # the mock from setUp
		with patch.object(payu, "_payment_request", side_effect=made_then_replaced):
			status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (409, "payment_in_progress"), body)
		self.assertEqual(payu.start_attempt.call_count, attempts)

	def test_a_double_click_starts_one_attempt(self):
		"""Two checkout requests for the same plan at once: each makes a Payment Request while the other
		waits, and the second to lock again finds the first's recorded on the checkout. It stops (409), so
		the customer is never offered two Payment Requests for one invoice."""
		real = payu._payment_request

		def other_request_recorded_its_own(invoice, account, gateway):
			name = real(invoice, account, gateway)
			checkout = frappe.db.get_value("GX Checkout", {"sales_invoice": invoice})
			frappe.db.set_value("GX Checkout", checkout, "payment_request", "ACC-PRQ-THE-OTHER-REQUEST")
			return name

		attempts = payu.start_attempt.call_count  # the mock from setUp
		with patch.object(payu, "_payment_request", side_effect=other_request_recorded_its_own):
			status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (409, "payment_in_progress"), body)
		self.assertEqual(payu.start_attempt.call_count, attempts)

	def test_a_payment_request_left_a_draft_by_a_failed_checkout_is_submitted_on_the_next(self):
		"""A checkout that fails after frappe_payu's commit (here PayU refuses the attempt) is rolled back to
		that commit: its Payment Request stays a draft without a PayU link, and the checkout doesn't record it.
		ERPNext's make_payment_request hands that draft back unsubmitted, so the next checkout submits it and
		pays with it, rather than answering 503 until someone deletes the draft by hand. A draft found unmuted
		(one made in the desk) is submitted muted: the customer is never mailed a payment link."""
		from erpnext.accounts.doctype.payment_request.payment_request import PaymentRequest

		# here, not at the top: test_brand_payu imports this module
		from growthx_core.tests.test_brand_payu import TOKEN, fake_payu

		link = frappe.utils.get_url(f"/payu_checkout?token={TOKEN}")

		def payu_link(pr):
			# frappe_payu, asked for the link in before_submit: create_request_log commits, then the link is set
			frappe.db.commit()
			pr.payment_url = link

		with (
			fake_payu() as gateway,
			patch.object(payu, "start_attempt", real_start_attempt),
			patch.object(PaymentRequest, "set_payment_request_url", payu_link),
		):
			gateway.start_payment.side_effect = frappe.ValidationError("PayU refused the attempt")
			status, body = self._checkout(real_rollback=True)
			self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"), body)
			row = frappe.db.get_value(
				"GX Checkout",
				{"account": self.account, "status": "pending"},
				["name", "sales_invoice", "payment_request"],
				as_dict=True,
			)
			self.assertIsNotNone(row)
			for_invoice = {"reference_doctype": "Sales Invoice", "reference_name": row.sales_invoice}
			draft = frappe.db.get_value(
				"Payment Request", for_invoice, ["name", "docstatus", "payment_url"], as_dict=True
			)
			self.assertIsNone(row.payment_request)
			self.assertEqual((draft.docstatus, draft.payment_url), (0, None))
			frappe.db.set_value("Payment Request", draft.name, "mute_email", 0)  # as a desk draft can be

			gateway.start_payment.side_effect = None
			gateway.reset_mock()
			with patch.object(PaymentRequest, "send_email") as send_email:
				status, body = self._checkout(real_rollback=True)

		self.assertEqual(status, 201, body)
		self.assertEqual(body["reference"], row.name)
		self.assertEqual(frappe.db.get_value("GX Checkout", row.name, "payment_request"), draft.name)
		pr = frappe.db.get_value(
			"Payment Request", draft.name, ["docstatus", "status", "payment_url", "mute_email"]
		)
		self.assertEqual(tuple(pr), (1, "Requested", link, 1))
		send_email.assert_not_called()
		self.assertEqual(frappe.db.count("Payment Request", {**for_invoice, "docstatus": ("!=", 2)}), 1)
		self.assertEqual(gateway.mock_calls, [call.start_payment(TOKEN)])

	def test_replacing_a_checkout_cancels_a_payment_request_made_in_the_desk(self):
		"""A Payment Request the checkout doesn't know about (made for its invoice in the desk) is found
		from the invoice and cancelled with it: ERPNext won't cancel an invoice one points to."""
		_, first = self._checkout()
		row = self._checkout_docs(first["reference"])
		frappe.db.set_value("GX Checkout", first["reference"], "payment_request", None)
		frappe.db.set_value("GX Plan", PLAN, "price", 120000)
		status, second = self._checkout()
		self.assertEqual(status, 201, second)
		self.assertEqual(frappe.db.get_value("GX Checkout", first["reference"], "status"), "cancelled")
		self.assertEqual(frappe.db.get_value("Payment Request", row.payment_request, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Sales Invoice", row.sales_invoice, "docstatus"), 2)

	def test_a_deadlock_while_flagging_a_cancelled_payment_is_raised(self):
		"""As in _activate: the database has undone the whole transaction, so there is nothing to log and
		flag; the Payment Entry's cancellation fails and is tried again."""
		_, body = self._checkout()
		pe = self._pay(self._checkout_docs(body["reference"]).sales_invoice)
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with patch.object(payu, "_void_commission", side_effect=clash):
			self.assertRaises(frappe.QueryDeadlockError, payu.on_payment_entry_cancel, pe)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "paid")

	def _delete_account(self):
		"""With the request's own rollback and commit (request_transaction), and its emails caught."""
		frappe.set_user(self.user)
		try:
			with patch.object(frappe, "sendmail") as self.sendmail:
				return _call(
					customer_api.delete_account, {"confirm": "gx-checkout@example.com"}, real_rollback=True
				)
		finally:
			frappe.set_user("Administrator")

	def _not_closed(self, body, res):
		"""Accounts are closed by the team (Arun, 16 Dec 2026): the customer's request is 409 needs_support and
		closes nothing (the open checkout and its invoice stay, the account isn't churned, the user can still
		sign in)."""
		self.assertEqual(
			(res["error"]["code"], res["error"]["message"]),
			("needs_support", customer_api.CLOSE_REQUEST_MESSAGE),
			res,
		)
		row = self._checkout_docs(body["reference"])
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "pending")
		self.assertEqual(frappe.db.get_value("Sales Invoice", row.sales_invoice, "docstatus"), 1)
		self.assertTrue(frappe.db.get_value("User", self.user, "enabled"))
		self.assertNotEqual(frappe.db.get_value("GX Account", self.account, "status"), "churned")

	def _support_line(self):
		return frappe.db.get_value(
			"GX Audit Log",
			{"reference_name": self.account, "action": "customer.delete_needs_support"},
			"details",
		)

	def _account_errors(self) -> int:
		"""This test's Error Logs on the account. Error Log is MyISAM (a rollback keeps its rows) and account
		names come round again after a rollback: older rows are left out."""
		return frappe.db.count(
			"Error Log", {"reference_name": self.account, "creation": (">=", self.started)}
		)

	def _support_tickets(self) -> list:
		return frappe.get_all(
			"GX Support Ticket",
			{"account": self.account, "subject": customer_api.DELETION_TICKET_SUBJECT},
			["name", "category", "priority", "status", "customer_user"],
			order_by="creation asc",
		)

	def _ticket_messages(self, ticket: str, internal: int) -> list[str]:
		"""The ticket's messages the customer sees (internal=0), or the team's internal notes (1)."""
		return frappe.get_all(
			"GX Ticket Message",
			{"ticket": ticket, "is_internal": internal},
			pluck="body",
			order_by="creation asc, name asc",
		)

	def test_asking_to_close_the_account_opens_a_ticket_and_closes_nothing(self):
		"""A customer's request to close their account is the normal path to the team, not a failure: a
		high-priority billing ticket, emailed to support@ and kept through the error response's rollback, an
		audit line, and no Error Log. Nothing is cancelled, even an open checkout."""
		_, body = self._checkout()
		writes = frappe.db.transaction_writes
		with (
			test_locks.lock_spy(customer_api) as calls,
			patch.object(payu, "cancel_open_checkouts") as cancel,
			patch.object(runner, "archive") as archive,
			patch.object(customer_api.tokens, "revoke_all") as revoke_all,
		):
			status, res = self._delete_account()
		self.assertEqual(status, 409, res)
		self.assertEqual(calls, [(self.account, writes)])  # locked before any write
		self._not_closed(body, res)
		for closing_step in (cancel, archive, revoke_all):
			closing_step.assert_not_called()
		[ticket] = self._support_tickets()
		self.assertEqual(
			(ticket.category, ticket.priority, ticket.status, ticket.customer_user),
			("billing", "high", "open", self.user),
		)
		self.assertEqual(
			self._ticket_messages(ticket.name, internal=0), [customer_api.DELETION_TICKET_MESSAGE]
		)
		self.assertEqual(self._ticket_messages(ticket.name, internal=1), [customer_api.CLOSE_REQUEST_NOTE])
		mail = self.sendmail.call_args.kwargs
		self.assertEqual(
			(mail["recipients"], mail["reference_name"]), ([support.support_inbox()], ticket.name)
		)
		self.assertEqual(
			self._support_line(), f"The customer asked to close their account (ticket {ticket.name})"
		)
		self.assertEqual(self._account_errors(), 0)

	def test_asking_again_adds_a_note_to_the_same_ticket(self):
		"""While the ticket is open, asking again opens no other and emails no one: the team sees a note on
		the same ticket. A closed ticket isn't reused."""
		_, body = self._checkout()
		self._delete_account()
		[ticket] = self._support_tickets()

		status, res = self._delete_account()
		self.assertEqual(status, 409, res)
		self._not_closed(body, res)
		self.assertEqual([t.name for t in self._support_tickets()], [ticket.name])
		self.sendmail.assert_not_called()
		self.assertEqual(
			self._ticket_messages(ticket.name, internal=1),
			[customer_api.CLOSE_REQUEST_NOTE, customer_api.CLOSE_REQUEST_AGAIN_NOTE],
		)
		self.assertEqual(len(self._ticket_messages(ticket.name, internal=0)), 1)
		self.assertEqual(self._account_errors(), 0)

		frappe.db.set_value("GX Support Ticket", ticket.name, "status", "closed")
		self._delete_account()
		self.assertEqual(len(self._support_tickets()), 2)

	# ------------------------------------------------------------ Close account (admin.close_customer)
	# Accounts are closed by the team: the closing delete_account did itself until 16 Dec 2026, with its
	# payment safety checks, is the admin's now (billing/closing.py).

	def _close(self, reason="Asked by phone", confirm="GX-Checkout@example.com", account=None):
		"""admin.close_customer as an admin, with the request's own rollback and commit, and emails caught."""
		from growthx_core.api.v1 import admin

		data = {"id": account or self.account, "reason": reason, "confirm": confirm}
		with patch.object(frappe, "sendmail") as self.sendmail:
			return _call(
				admin.close_customer, {k: v for k, v in data.items() if v is not None}, real_rollback=True
			)

	def _site(self, name="gx-close-test.example.com", **values) -> str:
		"""A site of the account's on Press, ready unless `values` say otherwise."""
		return (
			frappe.get_doc(
				{
					"doctype": "GX Tenant",
					"account": self.account,
					"product": PRODUCT,
					"status": "ready",
					"press_site_id": name,
					"site_url": f"https://{name}",
					**values,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _subscription(self) -> str:
		return frappe.db.get_value("GX Subscription", {"account": self.account})

	def _close_line(self):
		return frappe.db.get_value(
			"GX Audit Log", {"reference_name": self.account, "action": "customer.close"}, "details"
		)

	def _nothing_closed(self, body, res, code, site=None):
		"""A refused close changes nothing: the open checkout and its invoice, the subscription, the site and
		the sign-in are as they were, with no audit line and no support ticket."""
		self.assertEqual(res["error"]["code"], code, res)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "pending")
		invoice = self._checkout_docs(body["reference"]).sales_invoice
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("GX Subscription", self._subscription(), "status"), "trialing")
		if site:
			self.assertEqual(frappe.db.get_value("GX Tenant", site, "status"), "ready")
		self.assertTrue(frappe.db.get_value("User", self.user, "enabled"))
		self.assertNotEqual(frappe.db.get_value("GX Account", self.account, "status"), "churned")
		self.assertIsNone(self._close_line())
		self.assertEqual(self._support_tickets(), [])

	def _cancelled_then(self, error):
		"""A cancel_open_checkouts that cancels the account's open checkouts, as the real one does, then
		raises `error` (as for a later product, or ERPNext at the end): the request's rollback must undo the
		cancel."""

		def cancel(account, product):
			for name in frappe.get_all(
				"GX Checkout", {"account": account, "status": "pending"}, pluck="name"
			):
				frappe.db.set_value("GX Checkout", name, "status", "cancelled")
			raise error

		return cancel

	def test_closing_an_account_cancels_its_checkout_billing_and_sites_and_blocks_signing_in(self):
		"""No payment can land on a closed account: its unpaid checkout and invoice are cancelled. Then its
		subscriptions, its sites (Press backs each one up first) and the sign-in. The customer's open "Close
		my account" ticket gets the team's note and stays open; nothing is emailed. Closing again: 409."""
		_, body = self._checkout()
		row = self._checkout_docs(body["reference"])
		site, sub = self._site(), self._subscription()
		self._delete_account()  # the customer asked first: the ticket
		[ticket] = self._support_tickets()
		from growthx_core.api.v1 import admin

		self.assertFalse(admin._customer_detail(self.account)["closed"])
		writes = frappe.db.transaction_writes
		with (
			test_locks.lock_spy(closing) as calls,
			patch.object(closing.tokens, "revoke_all") as revoke_all,
		):
			status, res = self._close()
		self.assertEqual(status, 200, res)
		self.assertEqual(calls, [(self.account, writes)])  # locked before any write
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "cancelled")
		self.assertEqual(frappe.db.get_value("Sales Invoice", row.sales_invoice, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("GX Subscription", sub, "status"), "canceled")
		self.assertEqual(frappe.db.get_value("GX Tenant", site, "status"), "archived")
		runner.get_client.return_value.archive_site.assert_called_once_with("gx-close-test.example.com")
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "churned")
		self.assertFalse(frappe.db.get_value("User", self.user, "enabled"))
		revoke_all.assert_called_once_with(self.user)
		self.assertEqual(
			self._close_line(), f"Asked by phone (subscriptions canceled: {sub}; sites archived: {site})"
		)
		self.assertEqual(
			(res["id"], res["status"], [x["status"] for x in res["sites"]], res["history"][-1]["action"]),
			(self.account, "churned", ["archived"], "close"),
		)
		self.assertIs(res["closed"], True)
		self.assertEqual(frappe.db.get_value("GX Support Ticket", ticket.name, "status"), "open")
		self.assertEqual(
			self._ticket_messages(ticket.name, internal=1)[-1], "Account closed by the team: Asked by phone"
		)
		self.sendmail.assert_not_called()
		self.assertEqual(self._account_errors(), 0)

		status, res = self._close()
		self.assertEqual(
			(status, res["error"]["code"], res["error"]["message"]),
			(409, "already_closed", "This customer's account is already closed."),
		)

	def test_a_closed_account_takes_no_payment_or_suspension(self):
		"""Closed with no subscription, the account reads "trial" (sync_account_status), so its status alone
		would let the admin record a payment (a plan on a closed account) or suspend it: 409 account_closed,
		checked under the account lock before any write. Extend trial refuses anyway: there's no trialing
		subscription."""
		from growthx_core.api.v1 import admin

		frappe.db.delete("GX Subscription", {"account": self.account})
		status, res = self._close()
		self.assertEqual((status, res["status"], res["closed"]), (200, "trial", True), res)
		audits = frappe.db.count("GX Audit Log", {"reference_name": self.account})
		closed = (409, "account_closed", "This customer's account is closed.")

		writes = frappe.db.transaction_writes
		with test_locks.lock_spy(admin) as calls:
			status, res = self._record_payment()
		self.assertEqual((status, res["error"]["code"], res["error"]["message"]), closed, res)
		self.assertEqual(calls, [(self.account, writes)])
		self.assertFalse(frappe.db.exists("GX Subscription", {"account": self.account}))

		with test_locks.lock_spy(admin) as calls:
			status, res = _call(
				admin.update_customer_status,
				{"id": self.account, "action": "suspend", "reason": "Chargeback"},
			)
		self.assertEqual((status, res["error"]["code"], res["error"]["message"]), closed, res)
		self.assertEqual([account for account, _ in calls], [self.account])
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "trial")

		status, res = _call(
			admin.update_customer_status, {"id": self.account, "action": "extend_trial", "days": 5}
		)
		self.assertEqual(
			(status, res["error"]["code"], res["error"]["message"]),
			(409, "invalid_transition", "This customer has no trial subscription to extend."),
			res,
		)
		self.assertEqual(frappe.db.count("GX Audit Log", {"reference_name": self.account}), audits)
		self.assertTrue(admin._customer_detail(self.account)["closed"])

	def test_closing_needs_a_reason_and_the_customers_email(self):
		_, body = self._checkout()
		confirm = "Type the customer's email address to confirm."
		for data, field, message in (
			({"confirm": "someone-else@example.com"}, "confirm", confirm),
			({"confirm": None}, "confirm", confirm),
			({"reason": None}, "reason", "Reason is required."),
			({"reason": "x" * 501}, "reason", "Reason must be at most 500 characters."),
		):
			with self.subTest(field=field, data=data):
				status, res = self._close(**data)
				self.assertEqual((status, res["error"]["fields"]), (422, {field: message}), res)
				self._nothing_closed(body, res, "validation_failed")
		status, res = self._close(account="GXA-NO-SUCH-ACCOUNT")
		self.assertEqual(status, 404, res)

	def test_closing_waits_for_a_payment_still_on_payus_page(self):
		"""A Queued attempt under 30 minutes old is a matter of minutes: try again, nothing changed."""
		_, body = self._checkout()
		site = self._site()
		self._payu_records(self._with_payment_request(body), "PAYUclose0", "Queued")
		status, res = self._close()
		self.assertEqual(status, 409, res)
		self.assertEqual(res["error"]["message"], closing.PAYMENT_IN_PROGRESS)
		self._nothing_closed(body, res, "payment_in_progress", site)
		runner.get_client.return_value.archive_site.assert_not_called()

	def test_an_authorized_payment_needs_attention_before_closing(self):
		"""PayU has the money and frappe_payu keeps trying to apply it: "try again" could go on for ever. The
		admin is the team: no support ticket, no Error Log."""
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		self._payu_records(pr, "PAYUclose1", "Authorized")
		status, res = self._close()
		self.assertEqual(status, 409, res)
		self._nothing_closed(body, res, "needs_attention")
		self.assertEqual(
			res["error"]["message"],
			f"Can't close this account yet: checkout {body['reference']}: PayU has authorized a payment on"
			f" Payment Request {pr}",
		)
		self.assertEqual(self._account_errors(), 0)

	def test_a_part_paid_invoice_needs_attention_before_closing(self):
		_, body = self._checkout()
		invoice = self._checkout_docs(body["reference"]).sales_invoice
		site = self._site()
		self._pay(invoice, amount=50000)
		status, res = self._close()
		self.assertEqual(status, 409, res)
		self._nothing_closed(body, res, "needs_attention", site)
		self.assertTrue(
			res["error"]["message"].startswith(
				f"Can't close this account yet: checkout {body['reference']}: invoice {invoice} is part-paid"
			),
			res,
		)

	def test_an_invoice_erpnext_wont_cancel_needs_attention(self):
		"""e.g. a closed accounting period or frozen accounts: what was cancelled before the refusal is rolled
		back, and the traceback goes to the Error Log (deferred: the error response rolls back)."""
		_, body = self._checkout()
		refused = frappe.ValidationError("Cannot cancel: the accounting period is closed")
		with (
			patch.object(payu, "cancel_open_checkouts", side_effect=self._cancelled_then(refused)),
			patch.object(frappe, "log_error") as log_error,
		):
			status, res = self._close()
		self.assertEqual(status, 409, res)
		self._nothing_closed(body, res, "needs_attention")
		self.assertEqual(
			res["error"]["message"],
			f"Can't close this account yet: ERPNext refused to cancel the open checkout for {PRODUCT}:"
			" Cannot cancel: the accounting period is closed",
		)
		log_error.assert_called_once()
		logged = log_error.call_args.kwargs
		self.assertEqual(
			(logged["title"], logged["reference_name"], logged["defer_insert"]),
			(f"GrowthX: account {self.account} not closed: ERPNext refused to cancel", self.account, True),
		)
		self.assertIn("accounting period is closed", logged["message"])
		self.assertIn("Traceback", logged["message"])

	def _clash_while_closing(self, error, where="cancel"):
		"""Cancelling (or, `where="lock"`, locking the account) clashed with a payment being applied or the
		renewal job, which clears in minutes: 409 payment_in_progress and what was cancelled first is rolled
		back. A deferred Error Log (it survives the rollback) shows a clash that keeps coming back."""
		_, body = self._checkout()
		if where == "lock":
			clash = patch.object(closing, "lock_account", side_effect=error)
		else:
			clash = patch.object(payu, "cancel_open_checkouts", side_effect=self._cancelled_then(error))
		with clash, patch.object(frappe, "log_error") as log_error:
			status, res = self._close()
		self.assertEqual(status, 409, res)
		self.assertEqual(res["error"]["message"], closing.PAYMENT_IN_PROGRESS)
		self._nothing_closed(body, res, "payment_in_progress")
		log_error.assert_called_once()
		logged = log_error.call_args.kwargs
		self.assertEqual(
			(logged["title"], logged["reference_name"], logged["defer_insert"]),
			(f"GrowthX: account {self.account} not closed: {type(error).__name__}", self.account, True),
		)
		self.assertIn(type(error).__name__, logged["message"])  # the traceback

	def test_closing_in_a_clash_with_a_payment_is_payment_in_progress(self):
		"""A deadlock; or the invoice or Payment Request saved (TimestampMismatchError, a ValidationError) or
		locked by a payment meanwhile: not something to look at."""
		for error in (
			frappe.QueryDeadlockError("Deadlock found when trying to get lock"),
			frappe.TimestampMismatchError("Document has been modified after you have opened it"),
			frappe.DocumentLockedError("This document is currently locked and queued for execution"),
		):
			with self.subTest(type(error).__name__):
				self._clash_while_closing(error)

	def test_a_lock_wait_timeout_while_closing_is_payment_in_progress(self):
		"""innodb_lock_wait_timeout ran out (frappe.QueryTimeoutError): the renewal job holds the account lock
		through its Press calls, or a payment holds a row. Try again, not a 500."""
		timeout = frappe.QueryTimeoutError("Lock wait timeout exceeded; try restarting transaction")
		for where in ("lock", "cancel"):
			with self.subTest(where):
				self._clash_while_closing(timeout, where)

	def test_a_close_press_stopped_is_finished_by_closing_again(self):
		"""runner.archive commits after each site. Press down at the second site: 502, the first site and the
		canceled subscription stay, the account isn't closed yet (the user can still sign in), and closing
		again finishes it."""
		first, second = self._site("gx-close-a.example.com"), self._site("gx-close-b.example.com")
		sub = self._subscription()
		archive_site = runner.get_client.return_value.archive_site
		archive_site.side_effect = [None, press.PressError("Press is down")]
		status, res = self._close()
		self.assertEqual((status, res["error"]["code"]), (502, "press_unavailable"), res)
		self.assertEqual(
			(
				frappe.db.get_value("GX Tenant", first, "status"),
				frappe.db.get_value("GX Tenant", second, "status"),
				frappe.db.get_value("GX Subscription", sub, "status"),
			),
			("archived", "ready", "canceled"),
		)
		self.assertTrue(frappe.db.get_value("User", self.user, "enabled"))
		self.assertIsNone(self._close_line())

		archive_site.side_effect = None
		status, res = self._close()
		self.assertEqual(status, 200, res)
		self.assertEqual(frappe.db.get_value("GX Tenant", second, "status"), "archived")
		self.assertFalse(frappe.db.get_value("User", self.user, "enabled"))
		self.assertEqual(
			self._close_line(),
			f"Asked by phone (subscriptions canceled: none; sites archived: {second})",
		)

	def test_a_busy_account_asks_the_customer_to_try_again(self):
		"""Taking the account lock timed out or deadlocked (a payment being applied, or the renewal job, which
		holds it through its Press calls): 409 payment_in_progress, not a 500. Nothing is recorded but a deferred
		Error Log (it survives the rollback), so a clash that keeps coming back shows."""
		for error in (
			frappe.QueryTimeoutError("Lock wait timeout exceeded; try restarting transaction"),
			frappe.QueryDeadlockError("Deadlock found when trying to get lock"),
		):
			with self.subTest(type(error).__name__):
				with (
					patch.object(customer_api, "lock_account", side_effect=error),
					patch.object(frappe, "log_error") as log_error,
				):
					status, res = self._delete_account()
				self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"), res)
				self.assertEqual(self._support_tickets(), [])
				self.assertIsNone(self._support_line())
				self.sendmail.assert_not_called()
				log_error.assert_called_once()
				logged = log_error.call_args.kwargs
				self.assertEqual(
					(logged["title"], logged["reference_name"], logged["defer_insert"]),
					(
						f"GrowthX: close request for account {self.account} not recorded: {type(error).__name__}",
						self.account,
						True,
					),
				)

	def _refused_for_a_site(self, message, **site):
		"""close_customer refuses before anything changes: 409 sites_not_closable naming the site. Archiving it
		now would race its setting up, or leave an imported site switched off for good."""
		_, body = self._checkout()
		ready = self._site("gx-close-ready.example.com")
		blocked = self._site("gx-close-blocked.example.com", **site)
		status, res = self._close()
		self.assertEqual(status, 409, res)
		self.assertEqual(
			res["error"]["message"], f"Can't close this account yet: gx-close-blocked.example.com {message}"
		)
		self._nothing_closed(body, res, "sites_not_closable", ready)
		self.assertEqual(frappe.db.get_value("GX Tenant", blocked, "status"), site["status"])
		runner.get_client.return_value.archive_site.assert_not_called()

	def test_a_site_still_being_set_up_keeps_the_account_open(self):
		self._refused_for_a_site("is still being set up; wait for it to finish.", status="provisioning")

	def test_a_switched_off_direct_site_keeps_the_account_open(self):
		self._refused_for_a_site(
			"is an ERPNext Direct site that is switched off; switch it back on (Give extra days or Reactivate)"
			" first.",
			origin="imported",
			status="suspended",
		)

	def test_a_direct_site_not_yet_back_on_keeps_the_account_open(self):
		"""Running again in Core, but the Press-side job hasn't switched it back on yet (its sync status)."""
		self._refused_for_a_site(
			"is still switched off on the hosting platform; wait until it is running again (a few minutes after"
			" reactivating).",
			origin="imported",
			status="ready",
			sync_status="Suspended",
		)

	def test_each_blocked_site_is_named(self):
		self._site("gx-close-new.example.com", status="requested")
		self._site("gx-close-direct.example.com", origin="imported", status="suspended")
		status, res = self._close()
		self.assertEqual((status, res["error"]["code"]), (409, "sites_not_closable"), res)
		self.assertEqual(
			res["error"]["message"],
			"Can't close this account yet: gx-close-new.example.com is still being set up; wait for it to finish."
			" gx-close-direct.example.com is an ERPNext Direct site that is switched off; switch it back on (Give"
			" extra days or Reactivate) first.",
		)

	def test_press_failing_at_the_first_site_changes_nothing(self):
		"""The error response rolls back everything before the first archive: the checkout's cancel, the
		subscription's and the account's status."""
		_, body = self._checkout()
		site = self._site()
		runner.get_client.return_value.archive_site.side_effect = press.PressError("Press is down")
		status, res = self._close()
		self.assertEqual(status, 502, res)
		self._nothing_closed(body, res, "press_unavailable", site)

	def test_status_follows_the_payment_and_is_private(self):
		_, body = self._checkout()
		status, result = self._status(reference=body["reference"])
		self.assertEqual((status, result["status"], result["subscription"]), (200, "pending", None))

		self._pay(frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice"))
		status, result = self._status(reference=body["reference"])
		self.assertEqual((status, result["status"]), (200, "paid"))
		self.assertEqual(result["subscription"]["status"], "active")
		self.assertEqual(result["invoice"]["status"], "paid")

		other, _ = self._customer("gx-checkout-other@example.com", "Other Solar")
		status, result = self._status(user=other, reference=body["reference"])
		self.assertEqual(status, 404, result)
		status, result = self._status()
		self.assertEqual(status, 422, result)

	def test_status_by_payu_txnid(self):
		_, body = self._checkout()
		pr = frappe.db.get_value("GX Checkout", body["reference"], "payment_request")
		self._payu_records(pr, "PAYUfailedattempt1", "Failed")
		status, result = self._status(txnid="PAYUfailedattempt1")
		self.assertEqual((status, result["reference"], result["status"]), (200, body["reference"], "failed"))
		status, result = self._status(txnid="PAYUunknown")
		self.assertEqual(status, 404, result)

	def test_a_payment_that_cant_be_applied_needs_attention(self):
		_, body = self._checkout()
		frappe.db.set_value("GX Account", self.account, "status", "churned")
		pe = self._pay(frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice"))

		self.assertEqual(
			frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1
		)  # money still recorded
		checkout = frappe.get_doc("GX Checkout", body["reference"])
		self.assertEqual(checkout.status, "needs_attention")
		self.assertIn("churned", checkout.error)
		status, result = self._status(reference=body["reference"])
		self.assertEqual((status, result["status"]), (200, "attention"))

	def test_unavailable_without_a_payu_gateway_account(self):
		self.patches[1].stop()
		try:
			with patch.dict(frappe.local.conf, {"growthx_payu_gateway_account": None}):
				status, body = self._checkout()
		finally:
			self.patches[1].start()
		self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"))

	def test_a_plan_priced_without_gst_is_refused(self):
		frappe.db.set_value("GX Plan", PLAN, "gst_included", 0)
		status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"))
		self.assertFalse(frappe.db.exists("Sales Invoice", {"customer": self._erp_customer()}))

	def test_a_plan_inserted_without_gst_is_stored_with_it(self):
		plan = frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": PLAN + "-b",
				"product": PRODUCT,
				"plan_name": "Other",
				"billing_interval": "month",
				"price": 10,
				"gst_included": 0,
				"gst_rate": 18,
			}
		).insert()
		self.assertEqual((plan.gst_included, plan.price), (1, 10))
		plan.gst_included = 0
		plan.save()
		self.assertEqual(frappe.db.get_value("GX Plan", plan.name, "gst_included"), 1)
		sub = frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": self.account,
				"plan": PLAN + "-b",
				"status": "trialing",
				"price": 10,
				"gst_included": 0,
			}
		).insert(ignore_permissions=True)
		self.assertEqual((sub.gst_included, sub.price), (1, 10))

	def test_the_patch_makes_old_prices_gst_inclusive_and_is_idempotent(self):
		from growthx_core.patches.v1 import gst_inclusive_prices

		sub = frappe.db.get_value("GX Subscription", {"account": self.account}, "name")
		frappe.db.set_value("GX Plan", PLAN, {"gst_included": 0, "price": 1999})
		frappe.db.set_value("GX Subscription", sub, {"gst_included": 0, "price": 1999})
		before = frappe.db.get_value("GX Plan", PLAN, "modified")
		gst_inclusive_prices.execute()
		self.assertEqual(frappe.db.get_value("GX Plan", PLAN, ["gst_included", "price"]), (1, 1999))
		self.assertEqual(frappe.db.get_value("GX Subscription", sub, ["gst_included", "price"]), (1, 1999))
		self.assertEqual(frappe.db.get_value("GX Plan", PLAN, "modified"), before)
		gst_inclusive_prices.execute()
		self.assertEqual(frappe.db.get_value("GX Plan", PLAN, ["gst_included", "price"]), (1, 1999))
		self.assertEqual(frappe.db.get_value("GX Subscription", sub, ["gst_included", "price"]), (1, 1999))

	def test_a_plan_that_was_priced_without_gst_can_be_checked_out_after_the_patch(self):
		from growthx_core.patches.v1 import gst_inclusive_prices

		frappe.db.set_value("GX Plan", PLAN, {"gst_included": 0, "price": 10})
		status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"))
		gst_inclusive_prices.execute()
		status, body = self._checkout()
		self.assertEqual(status, 201, body)
		self.assertEqual(body["invoice"]["total"]["amount"], 1000)  # paise: ₹10
		si = frappe.get_doc(
			"Sales Invoice", frappe.db.get_value("GX Checkout", body["reference"], "sales_invoice")
		)
		self.assertEqual(si.grand_total, 10)
		self.assertEqual(flt(si.total_taxes_and_charges, 2), 1.52)  # 18% inside ₹10

	def test_unknown_or_mismatched_plan(self):
		status, body = self._checkout(planId="nope")
		self.assertEqual((status, body["error"]["code"]), (422, "invalid_plan"))
		status, body = self._checkout(billingInterval="month")
		self.assertEqual((status, body["error"]["code"]), (422, "invalid_plan"))

	def test_seed_gives_each_active_plan_a_service_item(self):
		frappe.db.set_value("GX Plan", PLAN, "item", None)
		with patch.object(frappe.db, "commit"):
			seed.plan_items()
		code = frappe.db.get_value("GX Plan", PLAN, "item")
		self.assertEqual(code, "GX-TEST-CHECKOUT-LIFETIME")
		item = frappe.db.get_value(
			"Item", code, ["is_stock_item", "is_sales_item", "item_name"], as_dict=True
		)
		self.assertEqual((item.is_stock_item, item.is_sales_item), (0, 1))
		self.assertEqual(item.item_name, "Checkout Test Lifetime")
		frappe.db.set_value("GX Plan", PLAN, "item", ITEM)
		with patch.object(frappe.db, "commit"):
			seed.plan_items()  # a plan's own Item is kept
		self.assertEqual(frappe.db.get_value("GX Plan", PLAN, "item"), ITEM)

	def _erp_customer(self):
		return frappe.db.get_value("GX Account", self.account, "customer")

	def _payu_records(self, payment_request, txnid, attempt_status, link=None):
		"""What frappe_payu stores: a link for the Payment Request and an attempt (txnid) under it.
		Pass `link` (the returned name) to add another attempt under the same link."""
		data = {"reference_doctype": "Payment Request", "reference_docname": payment_request}
		link = link and frappe.get_doc("Integration Request", link)
		link = link or frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "PayU",
				"request_description": "PayU payment link",
				"reference_doctype": "Payment Request",
				"reference_docname": payment_request,
				"data": json.dumps(data),
			}
		).insert(ignore_permissions=True)
		attempt = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "PayU",
				"request_description": "PayU payment attempt",
				"request_id": link.name,
				"reference_doctype": "Payment Request",
				"reference_docname": payment_request,
				"data": json.dumps({**data, "payment_link": link.name}),
				"status": attempt_status,
			}
		)
		attempt.flags._name = txnid
		attempt.insert(ignore_permissions=True)
		return link.name

	def test_checkout_needs_billing_details(self):
		address = billing_details.address_name(frappe.db.get_value("GX Account", self.account, "customer"))
		frappe.db.set_value("Address", address, "disabled", 1)
		status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (422, "billing_details_required"), body)
		self.assertFalse(frappe.db.exists("GX Checkout", {"account": self.account}))

	# ------------------------------------------------------------ payment safety (follow-up to #54)
	# record_payment closes open checkouts, a PayU attempt in flight is never cancelled under the
	# customer, a cancelled Payment Entry is flagged, and activation uses the payment's date.

	def _checkout_docs(self, reference):
		return frappe.db.get_value(
			"GX Checkout", reference, ["status", "sales_invoice", "payment_request"], as_dict=True
		)

	def _record_payment(self, plan=PLAN, reference="NEFT-1"):
		from growthx_core.api.v1 import admin

		return _call(
			admin.record_payment,
			{
				"id": self.account,
				"plan": plan,
				"reference": reference,
				"amount": 15000000,
				"paidOn": nowdate(),
			},
		)

	def _with_payment_request(self, body):
		"""create_checkout makes the Payment Request through ERPNext; give the checkout one we control."""
		row = self._checkout_docs(body["reference"])
		if row.payment_request:
			return row.payment_request
		self.skipTest("this ERPNext set-up made no Payment Request")

	# ------------------------------------------------------------ Record payment: GST invoice (bank transfer)

	def _bank(self):
		bank = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_type": ("in", ["Bank", "Cash"]), "is_group": 0}
		)
		if not bank:
			self.skipTest("the test company has no Bank or Cash account")
		return bank

	def _invoices(self):
		customer = frappe.db.get_value("GX Account", self.account, "customer")
		return frappe.get_all(
			"Sales Invoice",
			{"customer": customer, "docstatus": 1},
			["name", "status", "grand_total", "remarks"],
		)

	def _payment_audit(self):
		return frappe.get_all(
			"GX Audit Log",
			{"action": "customer.record_payment"},
			pluck="details",
			order_by="creation desc",
			limit=1,
		)[0]

	def test_record_payment_makes_a_paid_gst_invoice(self):
		bank = self._bank()
		with patch.dict(frappe.local.conf, {"growthx_bank_account": bank}):
			status, res = self._record_payment(reference="NEFT-INV-1")
		self.assertEqual(status, 200, res)
		invoices = self._invoices()
		self.assertEqual(len(invoices), 1, _last_error())
		si = invoices[0]
		self.assertEqual((si.status, si.grand_total), ("Paid", 150000))
		self.assertIn("bank transfer, reference NEFT-INV-1", si.remarks)
		self.assertTrue(frappe.db.get_value("Sales Invoice", si.name, "taxes_and_charges"))
		entries = frappe.get_all(
			"Payment Entry Reference", {"reference_name": si.name, "docstatus": 1}, pluck="parent"
		)
		self.assertEqual(len(entries), 1)
		self.assertEqual(
			frappe.db.get_value("Payment Entry", entries[0], ["paid_to", "reference_no", "paid_amount"]),
			(bank, "NEFT-INV-1", 150000),
		)
		self.assertIn(f"invoice {si.name}", self._payment_audit())
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, ["status", "gateway"]),
			("active", "manual"),
		)

	def test_a_deadlock_making_the_payments_invoice_is_payment_in_progress(self):
		"""The savepoint went with the deadlock: manual_invoice raises it rather than rolling back to it
		(which would fail with a 500), and record_payment answers 409 so the admin tries again."""
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with (
			patch.dict(frappe.local.conf, {"growthx_bank_account": self._bank()}),
			patch.object(payu, "_make_invoice", side_effect=clash),
		):
			status, res = self._record_payment(reference="NEFT-DEADLOCK")
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"), res)

	def test_record_payment_without_a_bank_account_still_records_it(self):
		with patch.dict(frappe.local.conf, {"growthx_bank_account": None}):
			status, res = self._record_payment(reference="NEFT-NOBANK")
		self.assertEqual(status, 200, res)
		self.assertEqual(self._invoices(), [])
		self.assertNotIn("invoice", self._payment_audit())  # switched off: the audit line is as before
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)

	def test_record_payment_without_billing_details_still_records_it(self):
		address = billing_details.address_name(frappe.db.get_value("GX Account", self.account, "customer"))
		frappe.db.set_value("Address", address, "disabled", 1)
		with patch.dict(frappe.local.conf, {"growthx_bank_account": self._bank()}):
			status, res = self._record_payment(reference="NEFT-NOADDR")
		self.assertEqual(status, 200, res)
		self.assertEqual(self._invoices(), [])
		self.assertIn("no GST invoice (no_billing_details)", self._payment_audit())

	def test_record_payment_with_a_wrong_bank_account_makes_no_invoice(self):
		group = frappe.db.get_value("Account", {"company": COMPANY, "is_group": 1})
		with patch.dict(frappe.local.conf, {"growthx_bank_account": group}):
			status, res = self._record_payment(reference="NEFT-GROUP")
		self.assertEqual(status, 200, res)
		self.assertEqual(self._invoices(), [])
		self.assertIn("no GST invoice (bank_account_invalid)", self._payment_audit())

	def test_record_payment_cancels_the_open_checkout(self):
		_, body = self._checkout()
		row = self._checkout_docs(body["reference"])
		status, res = self._record_payment()
		self.assertEqual(status, 200, res)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "cancelled")
		self.assertEqual(frappe.db.get_value("Sales Invoice", row.sales_invoice, "docstatus"), 2)
		if row.payment_request:
			self.assertEqual(frappe.db.get_value("Payment Request", row.payment_request, "docstatus"), 2)
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, ["status", "gateway"]),
			("active", "manual"),
		)

	def test_record_payment_refuses_a_part_paid_checkout(self):
		_, body = self._checkout()
		self._pay(self._checkout_docs(body["reference"]).sales_invoice, amount=50000)
		status, res = self._record_payment()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"))
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "trialing"
		)

	def test_a_payu_attempt_in_flight_is_never_cancelled(self):
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		self._payu_records(pr, "PAYUinflight1", "Queued")
		# record_payment waits
		status, res = self._record_payment()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"))
		# so does replacing the checkout (here: the plan's price changed)
		frappe.db.set_value("GX Plan", PLAN, "price", 120000)
		status, res = self._checkout()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"))
		self.assertEqual(self._checkout_docs(body["reference"]).status, "pending")
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "trialing"
		)

	def _age_attempt(self, name, minutes):
		frappe.db.set_value(
			"Integration Request",
			name,
			"creation",
			frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-minutes),
			update_modified=False,
		)

	def test_an_old_queued_or_finished_attempt_doesnt_block(self):
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		self._payu_records(pr, "PAYUold1", "Queued")
		name = "PAYUold1"
		self._age_attempt(name, payu.IN_FLIGHT_MINUTES + 1)
		self.assertFalse(payu.attempt_in_flight(pr))
		frappe.db.set_value(
			"Integration Request", name, {"status": "Failed", "creation": frappe.utils.now_datetime()}
		)
		self.assertFalse(payu.attempt_in_flight(pr))
		status, res = self._record_payment()
		self.assertEqual(status, 200, res)

	def test_an_authorized_attempt_blocks_at_any_age(self):
		# PayU has the money; frappe_payu retries completing the Payment Request hourly.
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		self._payu_records(pr, "PAYUauth1", "Authorized")
		self._age_attempt("PAYUauth1", payu.IN_FLIGHT_MINUTES + 1)
		self.assertTrue(payu.attempt_in_flight(pr))
		status, res = self._record_payment()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"))
		self.assertEqual(self._checkout_docs(body["reference"]).status, "pending")
		self.assertEqual(frappe.db.get_value("Payment Request", pr, "docstatus"), 1)
		self._age_attempt("PAYUauth1", 60 * 24 * 3)
		self.assertTrue(payu.attempt_in_flight(pr))

	def test_create_checkout_never_starts_a_second_attempt_after_an_authorized_one(self):
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		start_attempt = payu.start_attempt  # the mock from setUp
		# a recent Queued attempt: the customer retrying on PayU's page gets a new attempt
		link = self._payu_records(pr, "PAYUretry1", "Queued")
		status, res = self._checkout()
		self.assertEqual((status, res["reference"]), (201, body["reference"]), res)
		calls = start_attempt.call_count
		# PayU has the money for this checkout: no new attempt, so no second payment
		self._payu_records(pr, "PAYUauth2", "Authorized", link=link)
		status, res = self._checkout()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"), res)
		self.assertEqual(start_attempt.call_count, calls)
		self.assertEqual(self._checkout_docs(body["reference"]).status, "pending")

	def test_an_authorized_attempt_counts_even_after_a_newer_failed_one(self):
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		link = self._payu_records(pr, "PAYUauth3", "Authorized")
		self._payu_records(pr, "PAYUfail3", "Failed", link=link)
		self._age_attempt("PAYUauth3", 10)  # the Failed one is the newest
		self.assertEqual(payu.last_attempt_status(pr), "Failed")
		self.assertTrue(payu.attempt_in_flight(pr))
		status, res = self._record_payment()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"), res)
		self.assertEqual(self._checkout_docs(body["reference"]).status, "pending")
		self.assertEqual(frappe.db.get_value("Payment Request", pr, "docstatus"), 1)
		# the customer is not told the payment failed (and to try again)
		self.assertEqual(self._status(reference=body["reference"])[1]["status"], "pending")

	def test_checkout_status_is_reversed_after_the_payment_entry_is_cancelled(self):
		_, body = self._checkout()
		pe = self._pay(self._checkout_docs(body["reference"]).sales_invoice)
		self.assertEqual(self._status(reference=body["reference"])[1]["status"], "paid")
		pe.cancel()
		status, res = self._status(reference=body["reference"])
		self.assertEqual((status, res["status"], res["subscription"]), (200, "reversed", None))
		# also when the hook could not flag the checkout: the Payment Entry decides
		frappe.db.set_value("GX Checkout", body["reference"], "status", "paid")
		self.assertEqual(self._status(reference=body["reference"])[1]["status"], "reversed")

	def test_a_cancelled_payment_entry_flags_the_checkout(self):
		_, body = self._checkout()
		pe = self._pay(self._checkout_docs(body["reference"]).sales_invoice)
		self.assertEqual(self._checkout_docs(body["reference"]).status, "paid")
		pe.cancel()
		checkout = frappe.get_doc("GX Checkout", body["reference"])
		self.assertEqual(checkout.status, "needs_attention")
		self.assertIn(pe.name, checkout.error)
		log = frappe.get_last_doc("GX Audit Log", {"reference_name": self.account})
		self.assertEqual(log.action, "customer.online_payment_cancelled")
		self.assertIn(pe.name, log.details)
		# no automatic suspension
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "active")

	def test_activation_uses_the_payment_date(self):
		monthly = frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": "test-checkout-monthly",
				"product": PRODUCT,
				"plan_name": "Monthly",
				"billing_interval": "month",
				"price": 150000,
				"gst_included": 1,
				"gst_rate": 18,
				"is_active": 1,
				"item": ITEM,
			}
		).insert()
		frappe.set_user(self.user)
		try:
			_, body = _call(billing.create_checkout, {"planId": monthly.name})
		finally:
			frappe.set_user("Administrator")
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		paid_on = frappe.utils.add_days(nowdate(), -3)
		pe = get_payment_entry("Sales Invoice", self._checkout_docs(body["reference"]).sales_invoice)
		pe.reference_no = "PAYU-TEST"
		pe.reference_date = paid_on
		pe.posting_date = paid_on
		pe.insert()
		pe.submit()
		period_end = frappe.db.get_value("GX Subscription", {"account": self.account}, "current_period_end")
		self.assertEqual(getdate(period_end), getdate(frappe.utils.add_months(paid_on, 1)))

	# ------------------------------------------------------------ GST tax invoices

	def _invoice(self, body):
		return frappe.get_doc("Sales Invoice", self._checkout_docs(body["reference"]).sales_invoice)

	def _billing(self, **over):
		doc = frappe.get_doc("GX Account", self.account)
		billing_details.save(doc, {**KERALA, **over})

	def _taxes(self, si):
		return [(t.account_head.rsplit(" - ", 1)[0], t.tax_amount) for t in si.taxes]

	def test_a_kerala_customer_gets_cgst_and_sgst_inside_the_plan_price(self):
		status, body = self._checkout()
		self.assertEqual(status, 201, body)
		si = self._invoice(body)
		self.assertRegex(si.name, r"^GX/\d{2}-\d{2}/\d{4}$")
		self.assertEqual(
			(si.net_total, si.total_taxes_and_charges, si.grand_total), (127118.64, 22881.36, 150000)
		)
		self.assertEqual(
			sorted(self._taxes(si)), [("Output Tax CGST", 11440.68), ("Output Tax SGST", 11440.68)]
		)
		self.assertEqual(
			(si.customer_name, si.place_of_supply, si.billing_address_gstin, si.gst_category),
			("Checkout Solar", "32-Kerala", None, "Unregistered"),
		)
		self.assertEqual(si.customer_address, billing_details.address_name(self._erp_customer()))
		self.assertEqual(si.company_gstin, "32AAVFT5109L1ZQ")
		self.assertEqual(si.items[0].item_tax_template, "GST 18% - GXCT")
		self.assertEqual(
			(
				body["invoice"]["number"],
				body["invoice"]["subtotal"]["amount"],
				body["invoice"]["tax"]["amount"],
			),
			(si.name, 12711864, 2288136),
		)
		self.assertEqual(body["amount"]["amount"], 15000000)

	def test_another_state_with_a_gstin_gets_igst_under_the_billing_name(self):
		self._billing(
			billingName="Checkout Solar Private Limited",
			city="Bengaluru",
			state="Karnataka",
			pincode="560001",
			gstin="29AABCG1234M1ZK",
		)
		status, body = self._checkout()
		self.assertEqual(status, 201, body)
		si = self._invoice(body)
		self.assertEqual(self._taxes(si), [("Output Tax IGST", 22881.36)])
		self.assertEqual(si.grand_total, 150000)
		self.assertEqual(
			(si.customer_name, si.place_of_supply, si.billing_address_gstin, si.gst_category),
			("Checkout Solar Private Limited", "29-Karnataka", "29AABCG1234M1ZK", "Registered Regular"),
		)
		self.assertIn("Bengaluru", si.address_display)

	def test_changed_billing_details_replace_the_unpaid_checkout(self):
		_, first = self._checkout()
		self._billing()  # saved again unchanged: same invoice
		_, again = self._checkout()
		self.assertEqual(again["reference"], first["reference"])

		changes = (
			{"addressLine1": "2 Test Street"},
			{"city": "Thrissur", "pincode": "680001"},
			{"billingName": "Checkout Solar LLP"},
			{"gstin": KERALA_GSTIN},
			{"state": "Tamil Nadu", "pincode": "600001", "city": "Chennai"},
		)
		for over in changes:
			old = again["reference"]
			old_invoice = self._checkout_docs(old).sales_invoice
			self._billing(**over)
			status, again = self._checkout()
			self.assertEqual(status, 201, again)
			self.assertNotEqual(again["reference"], old, over)
			self.assertEqual(frappe.db.get_value("GX Checkout", old, "status"), "cancelled", over)
			self.assertEqual(frappe.db.get_value("Sales Invoice", old_invoice, "docstatus"), 2, over)
		si = self._invoice(again)
		self.assertEqual(
			(si.place_of_supply, self._taxes(si)), ("33-Tamil Nadu", [("Output Tax IGST", 22881.36)])
		)
		self.assertIn("Chennai", si.address_display)

	def test_a_billing_change_waits_for_an_authorized_payment(self):
		_, body = self._checkout()
		pr = self._with_payment_request(body)
		self._payu_records(pr, "PAYUauthgst", "Authorized")
		self._billing(state="Karnataka", city="Bengaluru", pincode="560001")
		status, res = self._checkout()
		self.assertEqual((status, res["error"]["code"]), (409, "payment_in_progress"), res)
		self.assertEqual(self._checkout_docs(body["reference"]).status, "pending")

	def test_a_checkout_from_before_gst_invoicing_is_replaced(self):
		_, first = self._checkout()
		old = self._checkout_docs(first["reference"])
		frappe.db.set_value("Sales Invoice", old.sales_invoice, "taxes_and_charges", None)
		status, second = self._checkout()
		self.assertEqual(status, 201, second)
		self.assertNotEqual(second["reference"], first["reference"])
		self.assertEqual(frappe.db.get_value("GX Checkout", first["reference"], "status"), "cancelled")

	def test_an_invoice_that_isnt_the_plan_price_is_never_issued(self):
		from growthx_core.setup import gst

		wrong = gst.item_tax_template(COMPANY, 5)
		with patch.object(gst, "item_tax_template", return_value=wrong):
			status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"), body)
		self.assertFalse(
			frappe.db.exists("Sales Invoice", {"customer": self._erp_customer(), "docstatus": 1})
		)

	def _print_view(self):
		return print_view()

	def _pdf(self, invoice, user=None):
		frappe.set_user(user or self.user)
		try:
			with (
				patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *a, **k: html.encode()) as get_pdf,
				self._print_view() as request,
			):
				status, res = _call(customer_api.invoice_pdf, {"id": invoice}, request=request)
			return status, res, get_pdf
		finally:
			frappe.set_user("Administrator")

	def _print_html(self, invoice, print_format):
		with payu._as_administrator(), self._print_view():
			return frappe.get_print("Sales Invoice", invoice, print_format)

	def test_invoice_pdf_is_the_gst_tax_invoice(self):
		self._billing(gstin=KERALA_GSTIN)
		# as on core-test: a default letterhead (ERPNext's setup wizard makes one), no company logo, and
		# headers repeated on every PDF page
		frappe.get_doc(
			{
				"doctype": "Letter Head",
				"letter_head_name": "GX Test Letterhead",
				"source": "HTML",
				"content": "<p>GX-LETTERHEAD-MARK</p>",
				"is_default": 1,
			}
		).insert()
		frappe.db.set_value("Company", COMPANY, "company_logo", None)
		frappe.db.set_single_value("Print Settings", "repeat_header_footer", 1)
		self.addCleanup(frappe.clear_document_cache, "Print Settings", "Print Settings")  # rolled back
		_, body = self._checkout()
		si = self._invoice(body)
		status, res, _ = self._pdf(si.name)
		self.assertEqual(status, 200, _last_error())
		self.assertEqual(res.mimetype, "application/pdf")
		self.assertEqual(
			res.headers["Content-Disposition"], f'attachment; filename="{si.name.replace("/", "-")}.pdf"'
		)
		html = res.get_data(as_text=True)

		# the supplier: our name, address, state with its code, and GSTIN, at the top
		seller = html[html.index('class="gx-seller"') : html.index('class="gx-title"')]
		for text in (
			COMPANY,
			"Hilite Business Park",
			"Calicut",
			"Kerala, State Code: 32",
			"PIN Code: 673014",
			"GSTIN: 32AAVFT5109L1ZQ",
		):
			self.assertIn(text, seller)
		# the recipient, and the GST against its amount
		row = '{}</td> <td class="gx-num">{}'.format
		inr = lambda amount: fmt_money(amount, currency="INR")  # noqa: E731
		for text in (
			si.name,
			"Checkout Solar",
			f"GSTIN: {KERALA_GSTIN}",
			"32-Kerala",
			"998315",
			row("Taxable value", inr(127118.64)),
			row("CGST @ 9%", inr(11440.68)),
			row("SGST @ 9%", inr(11440.68)),
			row("Total", inr(150000)),
			"Amount due",
		):
			self.assertIn(text, " ".join(html.split()))
		# CGST before SGST, the usual order (India Compliance's In-State template lists SGST first)
		self.assertLess(html.index("CGST @ 9%"), html.index("SGST @ 9%"))
		self.assertEqual(
			[t.gst_tax_type for t in si.taxes], ["sgst", "cgst"], "the template's order changed; drop this"
		)
		# one heading, in the page: no letterhead, logo, or page header that wkhtmltopdf would repeat.
		# (Counted in the format's own HTML: Frappe v16.35's print view also names the format,
		# "GrowthX Tax Invoice", in its "Get PDF" link, which isn't printed.)
		invoice = html[html.index('<div class="gx-invoice">') :]
		self.assertEqual(invoice.count("Tax Invoice"), 1, invoice)
		for text in (
			"GX-LETTERHEAD-MARK",
			'class="letter-head"',
			'class="print-heading"',
			"<img",
			'id="header-html"',
			'id="footer-html"',
		):
			self.assertNotIn(text, html)
		# (India Compliance's format, by contrast, puts its heading in the repeated page header)
		self.assertIn('id="header-html"', self._print_html(si.name, "GST Tax Invoice"))

		self._pay(si.name)
		status, res, _ = self._pdf(si.name)
		self.assertEqual(status, 200)
		self.assertIn("Paid", res.get_data(as_text=True))
		self.assertNotIn("Amount due", res.get_data(as_text=True))

	def test_invoice_pdf_escapes_the_customer_name(self):
		# sign-up and billing details refuse < and >; an account from before they did
		_, body = self._checkout()
		si = self._invoice(body)
		frappe.db.set_value("Sales Invoice", si.name, "customer_name", "<i>Solar</i> & Co")
		status, res, _ = self._pdf(si.name)
		self.assertEqual(status, 200, _last_error())
		html = res.get_data(as_text=True)
		self.assertIn("&lt;i&gt;Solar&lt;/i&gt; &amp; Co", html)
		self.assertNotIn("<i>Solar", html)

	def test_invoice_pdf_only_for_the_customers_issued_invoices(self):
		_, body = self._checkout()
		si = self._invoice(body)
		other, _ = self._customer("gx-checkout-pdf@example.com", "Other Solar")
		status, res, get_pdf = self._pdf(si.name, user=other)
		self.assertEqual((status, res["error"]["code"]), (404, "not_found"))
		get_pdf.assert_not_called()
		self.assertEqual(self._pdf("GX/00-00/9999")[0], 404)
		self.assertEqual(self._pdf("")[0], 422)

		with payu._as_administrator():
			frappe.get_doc("Payment Request", self._checkout_docs(body["reference"]).payment_request).cancel()
			si.reload()
			si.cancel()
		self.assertEqual(self._pdf(si.name)[0], 404)  # void

	# ------------------------------------------------------------ export of services (a client outside India)

	def _lut(self, arn=TEST_ARN, year=None):
		"""GX Billing Settings' LUT, for this financial year unless `year` (e.g. "2025-26") says otherwise."""
		set_lut(arn, year)

	def _refused_checkout(self) -> str:
		"""A checkout refused with 503 payment_unavailable; returns the reason it logged (deferred, so read
		from the call)."""
		with patch.object(frappe, "log_error") as log_error:
			status, body = self._checkout()
		self.assertEqual((status, body["error"]["code"]), (503, "payment_unavailable"), body)
		log_error.assert_called_once()
		return log_error.call_args.kwargs["message"]

	def test_a_client_outside_india_gets_an_export_invoice_without_gst(self):
		self._lut()
		self._billing(**DUBAI)
		status, body = self._checkout()
		self.assertEqual(status, 201, _last_error())
		si = self._invoice(body)
		self.assertRegex(si.name, r"^GX/\d{2}-\d{2}/\d{4}$")  # the same series
		self.assertEqual(si.docstatus, 1)  # India Compliance validated and submitted it
		self.assertEqual(
			(si.gst_category, si.place_of_supply, si.is_export_with_gst, si.billing_address_gstin),
			("Overseas", "96-Other Countries", 0, None),
		)
		self.assertEqual((si.taxes, si.taxes_and_charges or None, si.tax_category or None), ([], None, None))
		self.assertEqual(
			(si.net_total, si.total_taxes_and_charges, si.grand_total, si.rounded_total),
			(150000, 0, 150000, 150000),
		)
		self.assertEqual(
			(si.currency, si.customer_name, si.tax_id), ("INR", "Checkout Solar", DUBAI["taxId"])
		)
		(row,) = si.items
		# the plan's item, SAC and Item Tax Template; India Compliance makes the line Zero-Rated
		self.assertEqual(
			(row.item_code, row.gst_hsn_code, row.item_tax_template, row.gst_treatment),
			(ITEM, "998315", "GST 18% - GXCT", "Zero-Rated"),
		)
		self.assertEqual((row.igst_amount, row.cgst_amount, row.sgst_amount), (0, 0, 0))
		self.assertEqual(si.terms, f"{LUT_TEXT}\nLUT ARN {TEST_ARN}")
		self.assertIn("United Arab Emirates", si.address_display)
		self.assertEqual(
			(body["amount"], body["invoice"]["subtotal"]["amount"], body["invoice"]["tax"]["amount"]),
			({"amount": 15000000, "currency": "INR", "gstIncluded": False, "export": True}, 15000000, 0),
		)
		# the same invoice again on the next call
		_, again = self._checkout()
		self.assertEqual(again["reference"], body["reference"])

		# paid: the plan is active, and a referring partner's commission is on the whole price (no GST)
		partner_user = accounts.create_partner_account(
			email="gx-checkout-partner@example.com", full_name="Partner", password="Long-Enough-Pass-91"
		)
		partner = frappe.db.get_value("GX Partner Profile", {"user": partner_user})
		frappe.db.set_value("GX Partner Profile", partner, "status", "active")
		frappe.db.set_value("GX Account", self.account, "referred_by", partner)
		self._pay(si.name)
		self.assertEqual(frappe.db.get_value("GX Checkout", body["reference"], "status"), "paid")
		self.assertEqual(
			frappe.db.get_value(
				"GX Commission", {"account": self.account}, ["invoice_amount", "gross_amount"]
			),
			(150000, 150000),
		)

	def test_no_export_invoice_without_an_lut_for_this_financial_year(self):
		self._lut()  # saving the address needs it (billing_details._require_lut); then it goes or lapses
		self._billing(**DUBAI)
		cases = (
			("no LUT", None, None, "has no LUT"),
			("last year's", TEST_ARN, "2001-02", "is for 2001-02, not this financial year"),
			("next year's", TEST_ARN, lut_year(1), f"is for {lut_year(1)}, not this financial year"),
		)
		for what, arn, year, reason in cases:
			with self.subTest(what):
				frappe.db.set_single_value(
					"GX Billing Settings", {"lut_arn": arn, "lut_financial_year": year}
				)
				self.assertIn(reason, self._refused_checkout())
		self.assertFalse(frappe.db.exists("Sales Invoice", {"customer": self._erp_customer()}))
		self.assertFalse(frappe.db.exists("GX Checkout", {"account": self.account}))
		# an Indian customer doesn't need one
		self._billing()
		self.assertEqual(self._checkout()[0], 201)

	def test_no_export_invoice_with_overseas_transactions_off(self):
		self._lut()
		self._billing(**DUBAI)
		frappe.db.set_single_value("GST Settings", "enable_overseas_transactions", 0)
		self.addCleanup(frappe.clear_document_cache, "GST Settings", "GST Settings")  # rolled back
		self.assertIn("SEZ / Overseas transactions off", self._refused_checkout())

	def test_no_gst_is_accepted_only_for_a_client_outside_india(self):
		self._lut()
		self._billing(**DUBAI)
		_, body = self._checkout()
		si = self._invoice(body)
		account = frappe.get_doc("GX Account", self.account)
		export_buyer = tax_invoice.buyer(account, COMPANY)
		tax_invoice.check(si, export_buyer, self.plan)  # as issued
		# the same invoice for an Indian buyer: no GST is refused
		self._billing()
		with self.assertRaisesRegex(payu.Unavailable, r"GST 0(\.0)? is not 18"):
			tax_invoice.check(si, tax_invoice.buyer(account, COMPANY), self.plan)
		# an export line India Compliance didn't make Zero-Rated is refused (GSTR-1 would misreport it)
		si.items[0].gst_treatment = "Taxable"
		with self.assertRaisesRegex(payu.Unavailable, "lines are Taxable, not Zero-Rated"):
			tax_invoice.check(si, export_buyer, self.plan)
		si.items[0].gst_treatment = "Zero-Rated"
		# and an export invoice with GST rows is refused for the export buyer
		si.taxes[:] = [frappe._dict(tax_amount=22881.36)]
		si.total_taxes_and_charges = 22881.36
		with self.assertRaisesRegex(payu.Unavailable, "an export invoice has GST"):
			tax_invoice.check(si, export_buyer, self.plan)

	def test_changing_the_country_replaces_the_unpaid_checkout(self):
		self._lut()
		_, first = self._checkout()  # Kerala, with GST
		changes = (
			("to the UAE", DUBAI),
			("to Saudi Arabia", {**DUBAI, "country": "Saudi Arabia", "city": "Riyadh", "state": None}),
			(
				"another tax ID",
				{
					**DUBAI,
					"country": "Saudi Arabia",
					"city": "Riyadh",
					"state": None,
					"taxId": "300000000000003",
				},
			),
			("back to Kerala", {}),
		)
		previous = first
		for what, details in changes:
			with self.subTest(what):
				old_invoice = self._checkout_docs(previous["reference"]).sales_invoice
				self._billing(**details)
				status, body = self._checkout()
				self.assertEqual(status, 201, body)
				self.assertNotEqual(body["reference"], previous["reference"])
				self.assertEqual(
					frappe.db.get_value("GX Checkout", previous["reference"], "status"), "cancelled"
				)
				self.assertEqual(frappe.db.get_value("Sales Invoice", old_invoice, "docstatus"), 2)
				previous = body
		si = self._invoice(previous)
		self.assertEqual((si.place_of_supply, si.total_taxes_and_charges), ("32-Kerala", 22881.36))
		self.assertEqual((body["amount"]["gstIncluded"], body["amount"]["export"]), (True, False))
		# unchanged details keep the same invoice, abroad too
		self._billing(**DUBAI)
		_, abroad = self._checkout()
		self._billing(**DUBAI)
		self.assertEqual(self._checkout()[1]["reference"], abroad["reference"])

	def test_record_payment_for_a_client_outside_india_makes_a_paid_export_invoice(self):
		self._lut()
		self._billing(**DUBAI)
		bank = self._bank()
		with patch.dict(frappe.local.conf, {"growthx_bank_account": bank}):
			status, res = self._record_payment(reference="NEFT-EXPORT")
		self.assertEqual(status, 200, res)
		(row,) = self._invoices()
		self.assertEqual((row.status, row.grand_total), ("Paid", 150000))
		si = frappe.get_doc("Sales Invoice", row.name)
		self.assertEqual(
			(si.place_of_supply, si.gst_category, si.total_taxes_and_charges, si.taxes, si.terms),
			("96-Other Countries", "Overseas", 0, [], f"{LUT_TEXT}\nLUT ARN {TEST_ARN}"),
		)
		self.assertEqual(si.items[0].gst_treatment, "Zero-Rated")
		self.assertIn(f"invoice {si.name}", self._payment_audit())

	def test_record_payment_for_a_client_outside_india_without_an_lut_makes_no_invoice(self):
		self._lut()
		self._billing(**DUBAI)
		# the LUT taken out again (or never renewed for the new year)
		frappe.db.set_single_value("GX Billing Settings", {"lut_arn": None, "lut_financial_year": None})
		with patch.dict(frappe.local.conf, {"growthx_bank_account": self._bank()}):
			status, res = self._record_payment(reference="NEFT-NOLUT")
		self.assertEqual(status, 200, res)
		self.assertEqual(self._invoices(), [])
		self.assertIn("no GST invoice (gst_not_set_up)", self._payment_audit())
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)

	def test_the_export_invoice_pdf(self):
		self._lut()
		self._billing(**DUBAI, billingName="Noor Solar FZ-LLC")
		_, body = self._checkout()
		si = self._invoice(body)
		status, res, _ = self._pdf(si.name)
		self.assertEqual(status, 200, _last_error())
		html = " ".join(res.get_data(as_text=True).split())
		row = '{}</td> <td class="gx-num">{}'.format
		inr = lambda amount: fmt_money(amount, currency="INR")  # noqa: E731
		buyer = html[html.index('class="gx-buyer"') : html.index('class="gx-supply"')]
		for text in (
			"Noor Solar FZ-LLC",
			"Business Bay Tower",
			"Dubai",
			"United Arab Emirates",
			"Tax ID: 100123456700003",
		):
			self.assertIn(text, buyer)
		self.assertNotIn("PIN Code", buyer)
		supply = html[html.index('class="gx-supply"') : html.index('class="gx-items"')]
		self.assertIn("<div>Other Countries</div>", supply)
		self.assertNotIn("96-", supply)
		for text in (
			row("Taxable value", inr(150000)),
			row("IGST @ 0%", inr(0)),
			row("Total", inr(150000)),
			f"{LUT_TEXT}<br>LUT ARN {TEST_ARN}",
			"998315",
		):
			self.assertIn(text, html)
		for text in ("CGST", "SGST", "IGST @ 18%"):
			self.assertNotIn(text, html)
		# an Indian invoice has none of it
		self._billing()
		_, body = self._checkout()
		html = self._pdf(self._invoice(body).name)[1].get_data(as_text=True)
		for text in ("Tax ID", "LUT", "Other Countries", "IGST @ 0%"):
			self.assertNotIn(text, html)
