"""PayU for tbo accounts: the payment comes back to the portal (frappe_payu's set_return_url, for that payment
link only). growthx: no return address is set.

The receipt (the payu_confirmation_overrides hook, billing.payu_brand): for a payment on a Core Sales Invoice,
in either brand, Core supplies the whole email in its layout, the copy deck's payu-payment-receipt
(docs/superpowers/plans/2026-12-15-email-copy.md), in the brand the invoice was issued under. tbo also keeps
today's Team Back Office keys (sender, branding, print format); growthx adds no print format. Any other
reference gets {}.

frappe_payu isn't installed here or in CI, so its gateway module is a mock (fake_payu) and the hook is called
directly, as frappe_payu calls it; the invoices, Payment Requests and the attempt's Integration Request are
real documents."""

import json
import re
import sys
import types
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, call, patch

import frappe
from frappe.core.utils import html_to_plain_text
from frappe.email.email_body import get_formatted_html
from frappe.tests import IntegrationTestCase

from growthx_core import brands
from growthx_core.billing import billing_details, payu, payu_brand, tax_invoice
from growthx_core.emails import billing, gallery, layout
from growthx_core.emails.layout import Item
from growthx_core.tests.test_brand_emails import TBO_FOOTER_LINKS, deck
from growthx_core.tests.test_checkout_payu import (
	COMPANY,
	DUBAI,
	FORM,
	IC,
	ITEM,
	KERALA,
	ensure_erpnext_company,
	ensure_gst_company,
	make_customer,
	make_plan,
	set_lut,
)

DIRECT = "erpnext-direct-test"  # a Direct product (direct.is_direct_product), as in test_brands
APP = "test-brand-payu-app"  # a GrowthX app
GATEWAY = "PayU-test - INR - GXCT"
PAYU_SETTINGS = "PayU-test"  # the attempt data's gateway_settings (frappe_payu's PayU Settings record)
TOKEN = "brandpayutoken0123456789"  # a PayU payment link's token (24 characters, as frappe_payu makes them)
ATTEMPT = "PAYUbrandtest"
PORTAL = "https://portal.teambackoffice.com"
PORTAL_BILLING = f"{PORTAL}/customer/billing"
GROWTHX_WEB = "https://tbogrowthx.com"
WEB = {"growthx": GROWTHX_WEB, "tbo": PORTAL}
INBOX = {"growthx": "support@tbogrowthx.com", "tbo": "support@teambackoffice.com"}
HOOK = "growthx_core.billing.payu_brand.confirmation_overrides"
TBO_RECEIPT = {  # today's Team Back Office keys, kept
	"sender": "Team Back Office <noreply@teambackoffice.com>",
	"reply_to": "support@teambackoffice.com",
	"company": "Team Back Office",
	"footer_html": "Team Back Office · https://teambackoffice.com",
	"email_logo": "https://portal.teambackoffice.com/brand/tbo-logo.png",
	"brand_color": "#17667f",
	"print_format": "Team Back Office Tax Invoice",
}
EMAIL_KEYS = {"subject", "message_html", "inline_images", "reply_to"}  # the whole email, both brands
# The attempt: PayU's response as frappe_payu keeps it in the Integration Request's output (gateway.safe_details),
# and the time it completed (the Integration Request's modified, in the site's time zone, Asia/Kolkata).
PAYU_ID = "403993715521911341"  # PayU's own payment id (mihpayid)
OUTPUT = {"mihpayid": PAYU_ID, "status": "success", "mode": "UPI", "bank_ref_num": "634012345678"}
COMPLETED = "2026-12-02 15:40:00"
PAID_AT = "2 Dec 2026, 3:40 pm IST"
AMOUNT = "₹ 150,000.00"  # the attempt's amount, 150000.00 INR, as frappe_payu writes it (fmt_money)
NAME = "Checkout Test"  # make_customer's full name
# the plan's line on the invoice (payu.invoice_line), then its period (one_time)
LINE = {
	"growthx": "Checkout Test, Lifetime plan (one-time payment)",
	"tbo": "TBO Cloud, Lifetime plan (one-time payment)",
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
			"payer_email": "payer@example.com",
			"gateway_settings": PAYU_SETTINGS,
			"payment_link": "brandpayulink",
		}
	)


def receipt_deck(brand: str, invoice: str, **changes) -> dict:
	"""The copy deck's payu-payment-receipt for the test customer's invoice, as `deck` writes an Email: paid by
	UPI, the invoice attached. `changes` replace parts."""
	price = f"{AMOUNT} incl. GST"
	return {
		"subject": f"Payment received: {AMOUNT} ({invoice})",
		"label": "PAID",
		"tone": "success",
		"title": "Thank you for your payment",
		"greeting": NAME,
		"intro": [
			f"We've received your payment of {AMOUNT}.",
			f"Your invoice {invoice} is attached, marked as paid.",
		],
		"details_heading": "Payment details",
		"details": [
			f"Amount: {AMOUNT}",
			f"Date: {PAID_AT}",
			f"Invoice: {invoice}",
			"Payment method: UPI",
			f"PayU reference: {PAYU_ID}",
			"Status: Paid",
		],
		"items": [(LINE[brand], 1, price, price)],
		"total": ("Total paid", AMOUNT),
		"button": ("Download invoice", f"{WEB[brand]}/customer/invoices", False),
		"closing": [f"If anything here looks wrong, write to {INBOX[brand]}."],
		**changes,
	}


def text_lines(html: str) -> list[str]:
	"""The plain-text part Frappe makes from the HTML, one entry per non-empty line, whitespace collapsed."""
	return [" ".join(line.split()) for line in html_to_plain_text(html).splitlines() if line.strip()]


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
			patch.dict(frappe.local.conf, {"growthx_company": COMPANY, "growthx_web_url": GROWTHX_WEB}),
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
		self._site(account, product)
		return frappe.get_doc("GX Account", account)

	def _site(self, account: str, product: str):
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

	def _checkout(self, account):
		"""payu.create_checkout for the account and the plan, with frappe_payu mocked: (GX Checkout, gateway
		mock)."""
		with fake_payu() as gateway, self._payu_link():
			checkout, form = payu.create_checkout(account, self.plan)
		self.assertEqual(form, FORM)
		return checkout, gateway

	def _brand(self, invoice: str) -> str | None:
		return frappe.db.get_value("Sales Invoice", invoice, "gx_brand")

	def _assert_replaced(self, old):
		"""The old checkout was cancelled with its invoice and Payment Request (payu._cancel)."""
		self.assertEqual(frappe.db.get_value("GX Checkout", old.name, "status"), "cancelled")
		self.assertEqual(frappe.db.get_value("Sales Invoice", old.sales_invoice, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Payment Request", old.payment_request, "docstatus"), 2)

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

	def _attempt(self, output: dict | None = OUTPUT, completed: str = COMPLETED):
		"""The attempt's Integration Request (ATTEMPT) as frappe_payu leaves it once the payment is applied:
		Completed, PayU's response in its output (None: no output), modified when it completed."""
		frappe.db.delete("Integration Request", {"name": ATTEMPT})
		frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "PayU",
				"request_description": "Payment",
				"status": "Completed",
				"data": "{}",
				"output": None if output is None else json.dumps(output),
			}
		).insert(ignore_permissions=True, set_name=ATTEMPT)
		frappe.db.set_value("Integration Request", ATTEMPT, "modified", completed, update_modified=False)

	def _receipt(self, payment_request: str, *, attached: bool = True):
		"""The hook's result for a payment on the Payment Request, and the (brand, Email) whose layout.render is
		its message_html. `attached`: the attempt's PayU Settings attach the invoice."""
		with (
			patch.object(payu_brand, "_invoice_attached", return_value=attached),
			patch.object(layout, "render", wraps=layout.render) as render,
		):
			result = overrides(attempt_data(payment_request))
		render.assert_called_once()
		brand, email = render.call_args.args
		self.assertEqual(result["message_html"], layout.render(brand, email))
		self.assertNotIn("frappe_payu", sys.modules)  # Core never imports frappe_payu for the receipt
		return result, brand, email

	def assertReceipt(self, result: dict, brand: str, invoice: str):
		"""The hook supplies the whole receipt for the invoice in the brand's layout: its subject, the HTML with
		the brand's images (each named in an embed=, which is how Frappe matches an inline image), and
		replies to the brand's support inbox. tbo also keeps today's Team Back Office keys; growthx sets no
		sender (the default outgoing Email Account) and no print format (the attachment as today)."""
		self.assertEqual(set(result), EMAIL_KEYS | (set(TBO_RECEIPT) if brand == "tbo" else set()))
		self.assertEqual(result["subject"], f"Payment received: {AMOUNT} ({invoice})")
		self.assertEqual(result["inline_images"], layout.images(brand))
		for image in result["inline_images"]:
			self.assertIn(f'embed="{image["filename"]}"', result["message_html"])
		self.assertEqual(result["reply_to"], INBOX[brand])
		footer = {
			"growthx": "TBO GrowthX · https://tbogrowthx.com",
			"tbo": "Team Back Office · https://teambackoffice.com",
		}
		self.assertEqual(text_lines(result["message_html"])[-1], footer[brand])
		if brand == "tbo":
			self.assertEqual({key: result[key] for key in TBO_RECEIPT}, TBO_RECEIPT)

	def assertTboLeakRule(self, result: dict):
		"""Nothing in the tbo receipt says GrowthX: subject, HTML, its plain-text part, the same after Frappe's own
		passes (get_formatted_html, as frappe.sendmail formats it), image alt texts and file names, and the
		attachment's print format. Every link is on the portal or one of the layout's Team Back Office footer
		links."""
		html = result["message_html"]
		formatted = get_formatted_html(result["subject"], html, raw_html=True, add_css=False)
		contents = {
			"subject": result["subject"],
			"html": html,
			"text": html_to_plain_text(html),
			"formatted": formatted,
			"formatted text": html_to_plain_text(formatted),
			"images": " ".join(image["filename"] for image in result["inline_images"]),
			"print format": result["print_format"],
		}
		for where, content in contents.items():
			self.assertNotIn("growthx", content.lower(), where)
			self.assertNotIn("tbogrowthx", content.lower(), where)
		social = {text for field, text in brands.SOCIAL_LINKS if brands.settings("tbo")[field]}  # icon alts
		self.assertEqual(set(re.findall(r'\balt="([^"]*)"', html)), {"Team Back Office", "", *social})
		hrefs = re.findall(r'href="([^"]*)"', html)
		self.assertIn(f"{PORTAL}/customer/invoices", hrefs)
		for href in hrefs:
			self.assertTrue(href == PORTAL or href.startswith(PORTAL + "/") or href in TBO_FOOTER_LINKS, href)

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

	# ------------------------------------------------------------ a brand change between checkouts

	def test_growthx_checkout_is_reissued_under_tbo(self):
		"""A checkout left pending from before the switch went on (billing was live before brands): the next
		checkout doesn't reuse its GrowthX invoice, so the portal return, the invoice and the receipt agree."""
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		account = self._account("to-tbo", DIRECT)
		old, gateway = self._checkout(account)
		self.assertEqual(self._brand(old.sales_invoice), "growthx")
		self.assertEqual(gateway.mock_calls, [call.start_payment(TOKEN)])

		frappe.db.set_value("GX Brand", "tbo", "enabled", 1)
		new, gateway = self._checkout(account)
		self.assertNotEqual(new.name, old.name)
		self._assert_replaced(old)
		self.assertEqual(self._brand(new.sales_invoice), "tbo")
		self.assertTrue(new.sales_invoice.startswith("TBO/"), new.sales_invoice)
		self.assertEqual(
			gateway.mock_calls, [call.set_return_url(TOKEN, PORTAL_BILLING), call.start_payment(TOKEN)]
		)
		self.assertReceipt(overrides(attempt_data(new.payment_request)), "tbo", new.sales_invoice)

	def test_tbo_checkout_is_reissued_under_growthx(self):
		"""The account adds a GrowthX app site, so it is growthx now: no portal return, and GrowthX's receipt,
		not Team Back Office's, on its next checkout."""
		account = self._account("to-growthx", DIRECT)
		old, _ = self._checkout(account)
		self.assertEqual(self._brand(old.sales_invoice), "tbo")

		self._site(account.name, APP)
		new, gateway = self._checkout(account)
		self.assertNotEqual(new.name, old.name)
		self._assert_replaced(old)
		self.assertEqual(self._brand(new.sales_invoice), "growthx")
		self.assertTrue(new.sales_invoice.startswith("GX/"), new.sales_invoice)
		self.assertEqual(gateway.mock_calls, [call.start_payment(TOKEN)])  # the After-payment Link, as before
		self.assertReceipt(overrides(attempt_data(new.payment_request)), "growthx", new.sales_invoice)

	def test_a_checkout_under_the_same_brand_is_reused(self):
		account = self._account("same-brand", DIRECT)
		first, _ = self._checkout(account)
		again, gateway = self._checkout(account)
		self.assertEqual(
			(again.name, again.sales_invoice, again.payment_request),
			(first.name, first.sales_invoice, first.payment_request),
		)
		self.assertEqual(frappe.db.get_value("GX Checkout", first.name, "status"), "pending")
		self.assertEqual(
			gateway.mock_calls, [call.set_return_url(TOKEN, PORTAL_BILLING), call.start_payment(TOKEN)]
		)

	# ------------------------------------------------------------ receipt (payu_confirmation_overrides)

	def test_overrides_tbo_invoice(self):
		self.assertIn(HOOK, frappe.get_hooks("payu_confirmation_overrides"))
		account = self._account("tbo-receipt", DIRECT)
		payment_request = self._payment_request(account)
		invoice = self._invoice(payment_request)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "gx_brand"), "tbo")
		self._attempt()
		result, brand, email = self._receipt(payment_request)
		self.assertReceipt(result, "tbo", invoice)
		self.assertEqual(brand, "tbo")
		self.assertEqual(deck(email), receipt_deck("tbo", invoice))
		self.assertTboLeakRule(result)

		# The brand was fixed on the invoice when it was issued: still Team Back Office's once the account is
		# growthx, whether the switch is turned off or the account adds a GrowthX app site.
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		result, brand, email = self._receipt(payment_request)
		self.assertEqual(brand, "tbo")
		self.assertReceipt(result, "tbo", invoice)
		self.assertTboLeakRule(result)
		frappe.db.set_value("GX Brand", "tbo", "enabled", 1)
		self._site(account.name, APP)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		result, brand, email = self._receipt(payment_request)
		self.assertEqual(brand, "tbo")
		self.assertEqual(deck(email), receipt_deck("tbo", invoice))
		self.assertTboLeakRule(result)

	def test_overrides_growthx_invoice(self):
		payment_request = self._payment_request(self._account("growthx-receipt", APP))
		invoice = self._invoice(payment_request)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "gx_brand"), "growthx")
		self._attempt()
		result, brand, email = self._receipt(payment_request)
		self.assertEqual(brand, "growthx")
		self.assertReceipt(result, "growthx", invoice)
		self.assertNotIn("print_format", result)  # the attachment as today
		self.assertNotIn("sender", result)  # the default outgoing Email Account
		self.assertEqual(deck(email), receipt_deck("growthx", invoice))

		# The receipt as the customer reads it: the plain-text part Frappe makes from the HTML.
		lines = text_lines(result["message_html"])
		start, end = lines.index("PAID"), lines.index(f"{GROWTHX_WEB}/customer/invoices")
		self.assertEqual(
			lines[start : end + 1],
			[
				"PAID",
				"Thank you for your payment",
				f"Hello {NAME},",
				f"We've received your payment of {AMOUNT}.",
				f"Your invoice {invoice} is attached, marked as paid.",
				"Payment details",
				f"Amount: {AMOUNT}",
				f"Date: {PAID_AT}",
				f"Invoice: {invoice}",
				"Payment method: UPI",
				f"PayU reference: {PAYU_ID}",
				"Status: Paid",
				"Item Total",
				f"{LINE['growthx']} {AMOUNT} incl. GST",
				f"Total paid {AMOUNT}",
				"If anything here looks wrong, write to support@tbogrowthx.com.",
				"Download invoice",
				f"{GROWTHX_WEB}/customer/invoices",
			],
		)
		# the button is teal: it doesn't lead to paying
		button = re.search(
			r"background-color:(#[0-9a-f]{6});[^>]*>\s*<a\b[^>]*>Download invoice</a>", result["message_html"]
		)
		self.assertEqual(button.group(1), layout.DARK_TEAL)
		self.assertNotIn(layout.ORANGE, result["message_html"])

		# An invoice from before brands (gx_brand empty) is growthx's, whatever its account is now (tbo here).
		account = self._account("no-brand", DIRECT)
		payment_request = self._payment_request(account)
		invoice = self._invoice(payment_request)
		frappe.db.set_value("Sales Invoice", invoice, "gx_brand", "")
		self.assertEqual(brands.account_brand(account.name), "tbo")
		result, brand, email = self._receipt(payment_request)
		self.assertEqual(brand, "growthx")
		self.assertReceipt(result, "growthx", invoice)

	def test_receipt_without_payment_method(self):
		"""PayU reported no mode (Review Focus 2) and no payment id: those rows are left out, never "None" or a
		label with nothing after it."""
		payment_request = self._payment_request(self._account("no-mode", APP))
		invoice = self._invoice(payment_request)
		expected = receipt_deck(
			"growthx",
			invoice,
			details=[f"Amount: {AMOUNT}", f"Date: {PAID_AT}", f"Invoice: {invoice}", "Status: Paid"],
		)
		for label, output in {
			"no mode or id": {"status": "success"},
			"empty mode and id": {"status": "success", "mode": "", "mihpayid": ""},
			"no output": None,
		}.items():
			with self.subTest(label):
				self._attempt(output)
				result, _, email = self._receipt(payment_request)
				self.assertEqual(deck(email), expected)
				html = result["message_html"]
				for text in (html, html_to_plain_text(html)):
					self.assertNotIn("Payment method", text)
					self.assertNotIn("PayU reference", text)
					self.assertNotIn("None", text)
					self.assertNotIn("null", text)

	def test_receipt_payment_method_labels(self):
		"""PayU's mode codes as customers know them (as frappe_payu labels them today); any other code as PayU
		sent it."""
		payment_request = self._payment_request(self._account("modes", APP))
		for mode, label in {
			"CC": "Credit card",
			"DC": "Debit card",
			"NB": "Net banking",
			"UPI": "UPI",
			"CASH": "Wallet",
			"EMI": "EMI",
			"cc": "Credit card",
			"BNPL": "BNPL",
		}.items():
			with self.subTest(mode):
				self._attempt({**OUTPUT, "mode": mode})
				result, _, email = self._receipt(payment_request)
				self.assertIn(("Payment method", label), email.details)
				self.assertIn(f"Payment method: {label}", text_lines(result["message_html"]))

	def test_receipt_without_the_invoice_attached(self):
		"""PayU Settings don't attach the invoice: the intro doesn't say it is attached (deck variant)."""
		payment_request = self._payment_request(self._account("not-attached", DIRECT))
		invoice = self._invoice(payment_request)
		self._attempt()
		result, _, email = self._receipt(payment_request, attached=False)
		self.assertEqual(
			deck(email), receipt_deck("tbo", invoice, intro=[f"We've received your payment of {AMOUNT}."])
		)
		self.assertNotIn("attached", result["message_html"])

	def test_receipt_items_are_the_invoice_lines(self):
		"""Each invoice line is an item: its description (the text of a desk-edited one, without its HTML), the
		period only for a plan's Item, its quantity, rate and amount with the invoice's GST wording. Qty and Price
		show once a line has a quantity other than 1."""
		invoice = frappe.get_doc(  # not saved: only its lines and taxes are read
			{
				"doctype": "Sales Invoice",
				"currency": "INR",
				"taxes": [{"included_in_print_rate": 1}, {"included_in_print_rate": 1}],
				"items": [
					{
						"description": "Checkout Test, Lifetime plan",
						"item_code": ITEM,
						"qty": 1,
						"rate": 150000,
						"amount": 150000,
					},
					{
						"description": "<div><p>Setup &amp; training</p></div>",
						"item_code": "NOT-A-PLAN-ITEM",
						"qty": 2,
						"rate": 500,
						"amount": 1000,
					},
					{"item_name": "Data import", "qty": 1, "rate": 250, "amount": 250},
				],
			}
		)
		items = payu_brand._items(invoice)
		self.assertEqual(
			items,
			(
				Item(LINE["growthx"], 1, f"{AMOUNT} incl. GST", f"{AMOUNT} incl. GST"),
				Item("Setup & training", 2, "₹ 500.00 incl. GST", "₹ 1,000.00 incl. GST"),
				Item("Data import", 1, "₹ 250.00 incl. GST", "₹ 250.00 incl. GST"),
			),
		)
		email = billing.payu_payment_receipt(
			"growthx",
			name=None,
			amount=AMOUNT,
			paid_at=PAID_AT,
			invoice_name=None,
			attached=False,
			items=items,
		)
		lines = text_lines(layout.render("growthx", email))
		self.assertIn("Item Qty Price Total", lines)
		self.assertIn("Setup & training 2 ₹ 500.00 incl. GST ₹ 1,000.00 incl. GST", lines)

		# GST outside the prices (Core never issues such an invoice): no wording; no taxes at all: none either
		invoice.set("taxes", [{"included_in_print_rate": 0}])
		self.assertEqual(payu_brand._items(invoice)[1].total, "₹ 1,000.00")
		invoice.set("taxes", [])
		self.assertEqual(payu_brand._items(invoice)[1].total, "₹ 1,000.00")

	def test_invoice_attached_follows_payu_settings(self):
		"""frappe_payu attaches the invoice when the attempt's PayU Settings say so. Without PayU Settings (frappe_payu
		isn't installed here) or a gateway_settings, the receipt doesn't claim an attachment."""
		data = attempt_data("ACC-PRQ-ANY")
		self.assertFalse(frappe.db.table_exists("PayU Settings"))
		self.assertFalse(payu_brand._invoice_attached(data))
		self.assertFalse(payu_brand._invoice_attached(frappe._dict(data, gateway_settings=None)))
		for value, attached in ((1, True), (0, False)):
			with (
				patch.object(frappe.db, "table_exists", return_value=True),
				patch.object(frappe.db, "get_value", return_value=value) as get_value,
			):
				self.assertIs(payu_brand._invoice_attached(data), attached)
			get_value.assert_called_once_with(
				"PayU Settings", PAYU_SETTINGS, "attach_invoice_to_confirmation"
			)

	def test_receipt_for_an_export_invoice(self):
		"""A client outside India pays with no GST: the line says so, as {price} does for that invoice."""
		set_lut()
		account = self._account("export", APP)
		billing_details.save(account, {**KERALA, **DUBAI})
		payment_request = self._payment_request(account)
		invoice = self._invoice(payment_request)
		self.assertTrue(tax_invoice.is_export(frappe.get_doc("Sales Invoice", invoice)))
		self._attempt()
		_, _, email = self._receipt(payment_request)
		price = f"{AMOUNT} no GST (export of services)"
		self.assertEqual(
			deck(email), receipt_deck("growthx", invoice, items=[(LINE["growthx"], 1, price, price)])
		)

	def test_overrides_unknown_reference_empty(self):
		payment_request = self._payment_request(self._account("unknown", DIRECT))
		invoice = self._invoice(payment_request)
		self.assertReceipt(
			overrides(attempt_data(payment_request)), "tbo", invoice
		)  # the record the cases bend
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

	def test_a_receipt_that_fails_to_build_keeps_the_brand(self):
		"""Building the receipt fails (layout.render or layout.images raise, e.g. a DB error or a missing image
		file; or the receipt's values can't be gathered). The hook doesn't raise: it returns the brand's keys
		without the email, so frappe_payu sends its own receipt with them. A tbo customer still gets Team Back
		Office's sender, branding and print format, never GrowthX's; growthx gets what it gets without the new
		email (replies to its support inbox). The cause is in the Error Log, named by the invoice."""
		brand_keys = {"tbo": TBO_RECEIPT, "growthx": {"reply_to": INBOX["growthx"]}}
		requests = {
			"tbo": self._payment_request(self._account("tbo-broken", DIRECT)),
			"growthx": self._payment_request(self._account("growthx-broken", APP)),
		}
		self._attempt()
		failures = {
			"layout.render": patch.object(layout, "render", side_effect=frappe.db.InternalError("lost")),
			"layout.images": patch.object(layout, "images", side_effect=FileNotFoundError("logo.png")),
			"_receipt": patch.object(payu_brand, "_receipt", side_effect=KeyError("one_week")),
		}
		for where, failure in failures.items():
			for brand, payment_request in requests.items():
				invoice = self._invoice(payment_request)
				self.assertEqual(self._brand(invoice), brand)
				title = f"GrowthX: could not build the PayU receipt for {invoice}"
				logged = frappe.db.count("Error Log", {"method": title})
				with self.subTest(where=where, brand=brand), failure:
					result = overrides(attempt_data(payment_request))
					self.assertEqual(result, brand_keys[brand])
					self.assertNotIn("message_html", result)
					self.assertEqual(frappe.db.count("Error Log", {"method": title}), logged + 1)

		# Built as usual once nothing fails.
		for brand, payment_request in requests.items():
			self.assertReceipt(
				overrides(attempt_data(payment_request)), brand, self._invoice(payment_request)
			)


class TestReceiptBuilder(IntegrationTestCase):
	"""emails.billing.payu_payment_receipt against the copy deck, with its gallery sample values, in both brands
	(the receipt reaches tbo customers, F-SCOPE)."""

	def setUp(self):
		frappe.set_user("Administrator")
		brands.ensure_brands()
		self.conf = patch.dict(frappe.local.conf, {"growthx_web_url": GROWTHX_WEB})
		self.conf.start()

	def tearDown(self):
		self.conf.stop()
		frappe.db.rollback()

	def test_gallery_sample_is_the_decks(self):
		gallery.load()
		builder, growthx_only = gallery.SAMPLES["payu-payment-receipt"]
		self.assertFalse(growthx_only)
		samples = {
			"growthx": ("₹ 1,499.00", "GX/26-27/0012", "UPI", "Billax, Starter plan (1 month)"),
			"tbo": ("₹ 2,950.00", "TBO/26-27/0003", "Net banking", "TBO Cloud, Standard plan (1 month)"),
		}
		for brand, (amount, invoice, method, item) in samples.items():
			price = f"{amount} incl. GST"
			self.assertEqual(
				deck(builder(brand)),
				{
					"subject": f"Payment received: {amount} ({invoice})",
					"label": "PAID",
					"tone": "success",
					"title": "Thank you for your payment",
					"greeting": "Priya Nair",
					"intro": [
						f"We've received your payment of {amount}.",
						f"Your invoice {invoice} is attached, marked as paid.",
					],
					"details_heading": "Payment details",
					"details": [
						f"Amount: {amount}",
						"Date: 2 Dec 2026, 3:40 pm IST",
						f"Invoice: {invoice}",
						f"Payment method: {method}",
						f"PayU reference: {PAYU_ID}",
						"Status: Paid",
					],
					"items": [(item, 1, price, price)],
					"total": ("Total paid", amount),
					"button": ("Download invoice", f"{WEB[brand]}/customer/invoices", False),
					"closing": [f"If anything here looks wrong, write to {INBOX[brand]}."],
				},
				brand,
			)

	def test_receipt_variants(self):
		"""No invoice: no "({invoice_name})" in the subject, no Invoice row and no attachment line. Not attached:
		no attachment line. No greeting name: no greeting."""
		values = {
			"name": None,
			"amount": "₹ 1,499.00",
			"paid_at": "2 Dec 2026, 3:40 pm IST",
			"items": (
				Item("Billax, Starter plan (1 month)", 1, "₹ 1,499.00 incl. GST", "₹ 1,499.00 incl. GST"),
			),
		}
		email = billing.payu_payment_receipt("growthx", **values, invoice_name=None, attached=True)
		self.assertEqual(email.subject, "Payment received: ₹ 1,499.00")
		self.assertIsNone(email.greeting_name)
		self.assertEqual(email.intro, ("We've received your payment of ₹ 1,499.00.",))
		self.assertEqual(
			deck(email)["details"], ["Amount: ₹ 1,499.00", "Date: 2 Dec 2026, 3:40 pm IST", "Status: Paid"]
		)
		email = billing.payu_payment_receipt("tbo", **values, invoice_name="TBO/26-27/0003", attached=False)
		self.assertEqual(email.subject, "Payment received: ₹ 1,499.00 (TBO/26-27/0003)")
		self.assertEqual(email.intro, ("We've received your payment of ₹ 1,499.00.",))
		self.assertIn(("Invoice", "TBO/26-27/0003"), email.details)
