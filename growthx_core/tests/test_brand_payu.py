"""PayU for tbo accounts: the payment comes back to the portal (frappe_payu's set_return_url, for that payment
link only), and the receipt is Team Back Office's when the invoice was issued under tbo (the
payu_confirmation_overrides hook, billing.payu_brand). growthx: no return address is set and the hook changes
nothing.

frappe_payu isn't installed here or in CI, so its gateway module is a mock (fake_payu); the invoices and
Payment Requests are real ERPNext documents."""

import sys
import types
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, call, patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import brands
from growthx_core.billing import payu, tax_invoice
from growthx_core.tests.test_checkout_payu import (
	COMPANY,
	FORM,
	IC,
	ensure_erpnext_company,
	ensure_gst_company,
	make_customer,
	make_plan,
)

DIRECT = "erpnext-direct-test"  # a Direct product (direct.is_direct_product), as in test_brands
APP = "test-brand-payu-app"  # a GrowthX app
GATEWAY = "PayU-test - INR - GXCT"
TOKEN = "brandpayutoken0123456789"  # a PayU payment link's token (24 characters, as frappe_payu makes them)
ATTEMPT = "PAYUbrandtest"
PORTAL_BILLING = "https://portal.teambackoffice.com/customer/billing"
HOOK = "growthx_core.billing.payu_brand.confirmation_overrides"
TBO_RECEIPT = {
	"sender": "Team Back Office <noreply@teambackoffice.com>",
	"reply_to": "support@teambackoffice.com",
	"company": "Team Back Office",
	"footer_html": "Team Back Office · https://teambackoffice.com",
	"email_logo": "https://portal.teambackoffice.com/brand/tbo-logo.png",
	"brand_color": "#17667f",
	"print_format": "Team Back Office Tax Invoice",
}


@contextmanager
def fake_payu():
	"""frappe_payu's gateway module as a mock, whose start_payment returns PayU's form. Yields the mock. Only its
	two sys.modules entries change (patch.dict would also drop every module imported meanwhile)."""
	gateway = Mock(spec=["set_return_url", "start_payment"])
	gateway.start_payment.return_value = FORM
	package = types.ModuleType("frappe_payu")
	package.gateway = gateway
	fakes = {"frappe_payu": package, "frappe_payu.gateway": gateway}
	saved = {name: sys.modules.get(name) for name in fakes}
	sys.modules.update(fakes)
	try:
		yield gateway
	finally:
		for name, module in saved.items():
			if module is None:
				sys.modules.pop(name, None)
			else:
				sys.modules[name] = module


def overrides(data):
	"""The hook, called the way frappe_payu calls each payu_confirmation_overrides path."""
	return frappe.get_attr(HOOK)(attempt_name=ATTEMPT, data=data)


def attempt_data(payment_request) -> frappe._dict:
	"""A PayU attempt's data as frappe_payu passes it to the hook (a copy, as a frappe._dict)."""
	return frappe._dict(
		{
			"amount": "150000.00",
			"currency": "INR",
			"reference_doctype": "Payment Request",
			"reference_docname": payment_request,
			"payment_link": "brandpayulink",
		}
	)


@unittest.skipUnless(IC, "GST invoices need India Compliance (CI installs it)")
class TestBrandPayU(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		ensure_erpnext_company()
		ensure_gst_company()

	def setUp(self):
		frappe.set_user("Administrator")
		self.plan = make_plan()
		for slug, availability in ((DIRECT, "hidden"), (APP, "available")):
			if not frappe.db.exists("GX Product", slug):
				frappe.get_doc(
					{
						"doctype": "GX Product",
						"slug": slug,
						"product_name": slug,
						"availability": availability,
					}
				).insert()
		brands.ensure_brands()
		frappe.db.set_value("GX Brand", "tbo", "enabled", 1)
		self.patches = [
			patch.dict(frappe.local.conf, {"growthx_company": COMPANY}),
			patch.object(payu, "gateway_account", return_value=GATEWAY),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in reversed(self.patches):
			p.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	# ------------------------------------------------------------ helpers

	def _account(self, key: str, product: str):
		"""The GX Account doc of a customer trialing the plan, with Kerala billing details and a ready site of
		`product`."""
		_, account = make_customer(f"brand-payu-{key}@example.com", f"Brand PayU {key.title()}")
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": account,
				"product": product,
				"origin": "imported" if product == DIRECT else "provisioned",
				"subdomain": "brandpayu-" + frappe.generate_hash(length=10),
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		return frappe.get_doc("GX Account", account)

	def _payu_link(self):
		"""What frappe_payu does when a Payment Request is made for its gateway: it gives it a PayU payment link
		(payment_url /payu_checkout?token=…)."""
		real = payu._payment_request

		def make(invoice, account, gateway):
			name = real(invoice, account, gateway)
			url = frappe.utils.get_url(f"/payu_checkout?token={TOKEN}")
			frappe.db.set_value("Payment Request", name, "payment_url", url)
			return name

		return patch.object(payu, "_payment_request", side_effect=make)

	def _payment_request(self, account) -> str:
		"""A Payment Request for the plan's tax invoice to the account, both made as checkout makes them."""
		invoice = payu._make_invoice(account, self.plan, tax_invoice.buyer(account, COMPANY))
		return payu._payment_request(invoice.name, account, GATEWAY)

	def _invoice(self, payment_request: str) -> str:
		return frappe.db.get_value("Payment Request", payment_request, "reference_name")

	# ------------------------------------------------------------ checkout return address

	def test_tbo_checkout_sets_portal_return(self):
		account = self._account("tbo", DIRECT)
		with fake_payu() as gateway, self._payu_link():
			checkout, form = payu.create_checkout(account, self.plan)
		self.assertEqual(form, FORM)
		# before the attempt starts: each attempt copies its link's data (the return address) when it starts
		self.assertEqual(
			gateway.mock_calls, [call.set_return_url(TOKEN, PORTAL_BILLING), call.start_payment(TOKEN)]
		)
		self.assertEqual(frappe.db.get_value("Sales Invoice", checkout.sales_invoice, "gx_brand"), "tbo")

	def test_growthx_checkout_no_return_override(self):
		account = self._account("growthx", APP)
		with fake_payu() as gateway, self._payu_link():
			_, form = payu.create_checkout(account, self.plan)
		self.assertEqual(form, FORM)
		self.assertEqual(gateway.mock_calls, [call.start_payment(TOKEN)])

		# While the switch is off, a customer of Direct sites only is growthx too: no return address either.
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		direct_only = self._account("switch-off", DIRECT)
		with fake_payu() as gateway, self._payu_link():
			payu.create_checkout(direct_only, self.plan)
		self.assertEqual(gateway.mock_calls, [call.start_payment(TOKEN)])

	def test_tbo_checkout_fails_when_the_return_address_is_refused(self):
		"""Never a tbo payment that would come back to GrowthX's page: the checkout is unavailable (503), as for
		any other PayU set-up failure, and no attempt starts."""
		account = self._account("refused", DIRECT)
		with fake_payu() as gateway, self._payu_link():
			gateway.set_return_url.side_effect = frappe.ValidationError(
				"The return address must start with https://"
			)
			with self.assertRaises(payu.Unavailable):
				payu.create_checkout(account, self.plan)
		gateway.start_payment.assert_not_called()

	# ------------------------------------------------------------ receipt (payu_confirmation_overrides)

	def test_overrides_tbo_invoice(self):
		self.assertIn(HOOK, frappe.get_hooks("payu_confirmation_overrides"))
		account = self._account("tbo-receipt", DIRECT)
		payment_request = self._payment_request(account)
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", self._invoice(payment_request), "gx_brand"), "tbo"
		)
		self.assertEqual(overrides(attempt_data(payment_request)), TBO_RECEIPT)

		# The brand was fixed on the invoice when it was issued: still Team Back Office's once the account is
		# growthx (here, the switch turned off).
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		self.assertEqual(overrides(attempt_data(payment_request)), TBO_RECEIPT)

	def test_overrides_growthx_invoice_empty(self):
		payment_request = self._payment_request(self._account("growthx-receipt", APP))
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", self._invoice(payment_request), "gx_brand"), "growthx"
		)
		self.assertEqual(overrides(attempt_data(payment_request)), {})

		# An invoice from before brands (gx_brand empty) is growthx's, whatever its account is now.
		payment_request = self._payment_request(self._account("no-brand", DIRECT))
		frappe.db.set_value("Sales Invoice", self._invoice(payment_request), "gx_brand", "")
		self.assertEqual(overrides(attempt_data(payment_request)), {})

	def test_overrides_unknown_reference_empty(self):
		payment_request = self._payment_request(self._account("unknown", DIRECT))
		invoice = self._invoice(payment_request)
		self.assertEqual(overrides(attempt_data(payment_request)), TBO_RECEIPT)  # the record the cases bend
		cases = {
			"no data": None,
			"empty data": frappe._dict(),
			"no reference": frappe._dict(amount="150000.00"),
			"not a Payment Request": frappe._dict(
				reference_doctype="Sales Invoice", reference_docname=invoice
			),
			"no name": frappe._dict(reference_doctype="Payment Request", reference_docname=""),
			"not a name": frappe._dict(
				reference_doctype="Payment Request", reference_docname=[payment_request]
			),
			"no such Payment Request": attempt_data("ACC-PRQ-NONE-00000"),
		}
		for label, data in cases.items():
			with self.subTest(label):
				self.assertEqual(overrides(data), {})

		# The Payment Request's own reference: another doctype, or an invoice that doesn't exist.
		frappe.db.set_value("Payment Request", payment_request, "reference_doctype", "Sales Order")
		self.assertEqual(overrides(attempt_data(payment_request)), {})
		frappe.db.set_value(
			"Payment Request",
			payment_request,
			{"reference_doctype": "Sales Invoice", "reference_name": "SINV-NONE-00000"},
		)
		self.assertEqual(overrides(attempt_data(payment_request)), {})
