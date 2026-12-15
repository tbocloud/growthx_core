"""Invoices by brand: the brand is fixed on the Sales Invoice when it is issued (gx_brand), and the invoice's
naming series and print format follow it. tbo: the brand's series (a setting) and "Team Back Office Tax
Invoice"; growthx: the GX series and "GrowthX Tax Invoice", exactly as before.

What a tbo invoice sells is the brand's product, TBO Cloud: its line (description and item_name) and remarks name
it, on every path that issues one (PayU checkout, Record payment), never the GX Product (ERPNext Direct). The Item
is shared with growthx invoices and stays as it is; a growthx invoice's line and remarks are as before."""

import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import brands
from growthx_core.api.v1 import customer as customer_api
from growthx_core.billing import manual_invoice, payu, tax_invoice
from growthx_core.setup import gst
from growthx_core.tests.test_brand_payu import GATEWAY, TOKEN, fake_payu
from growthx_core.tests.test_checkout_payu import (
	COMPANY,
	IC,
	_call,
	_last_error,
	ensure_erpnext_company,
	ensure_gst_company,
	make_customer,
	make_plan,
	print_view,
)

DIRECT = "erpnext-direct-test"  # a Direct product (direct.is_direct_product), as in test_brands
APP = "test-brand-invoices-app"  # a GrowthX app
TBO_FORMAT = "Team Back Office Tax Invoice"
GX_FORMAT = "GrowthX Tax Invoice"
TBO_SERIES = "TBO/.GXFY./.####"
GX_REMARKS = "GrowthX Checkout Test Lifetime, paid online (PayU)"  # today's text, byte for byte
GX_LINE = ("Checkout Test, Lifetime plan", "Checkout Test Lifetime")  # today's (description, item_name)
TBO_LINE = ("TBO Cloud, Lifetime plan", "TBO Cloud Lifetime")
TBO_REMARKS = "TBO Cloud Lifetime, paid online (PayU)"
TBO_FOLDER = ("billing", "print_format", "team_back_office_tax_invoice")
GX_FOLDER = ("billing", "print_format", "growthx_tax_invoice")
CORE_HOST = "https://growthx-core.tbogrowthx.com"  # Core's production address
BUNDLE = "/assets/frappe/dist/css/print.bundle.TEST1234.css"  # as assets.json names a built bundle
# Besides Frappe's Bootstrap (part of the real print bundle): a child selector, a font and an image that url()
# would load, and a data: URI, which is part of the page.
BUNDLE_EXTRA_CSS = """
.tbo-test-bundle > .marker { color: #17667f; }
@font-face { font-family: "Test"; src: url("/assets/frappe/dist/fonts/test-font.woff2") format("woff2"); }
.tbo-test-bundle { background-image: url(../images/test-background.png); }
.tbo-test-check { background: url("data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg'></svg>"); }
"""


@contextmanager
def built_print_bundle():
	"""A built print.bundle.css as `bench build` leaves it (this bench and CI have none): named in assets.json and
	kept in sites/assets."""
	with open(frappe.get_app_path("frappe", "public", "css", "bootstrap.css")) as f:
		css = f.read() + BUNDLE_EXTRA_CSS
	with tempfile.TemporaryDirectory() as root:
		path = os.path.join(root, BUNDLE.removeprefix("/assets/"))
		os.makedirs(os.path.dirname(path))
		with open(path, "w") as f:
			f.write(css)
		built = {
			"print.bundle.css": BUNDLE,
			"print.bundle.js": "/assets/frappe/dist/js/print.bundle.TEST1234.js",
		}
		with (
			patch("frappe.utils.get_assets_json", return_value=built),
			patch.object(tax_invoice, "_assets_dir", return_value=root),
		):
			yield


def _blank_pdf() -> bytes:
	"""A one-page PDF, for a wkhtmltopdf that isn't run."""
	from pypdf import PdfWriter

	writer = PdfWriter()
	writer.add_blank_page(width=72, height=72)
	out = io.BytesIO()
	writer.write(out)
	return out.getvalue()


def _format_files(folder: tuple, name: str) -> tuple[str, dict]:
	"""A print format's template and JSON."""
	path = frappe.get_app_path("growthx_core", *folder, name)
	with open(f"{path}.html") as html, open(f"{path}.json") as doc:
		return html.read(), json.load(doc)


@unittest.skipUnless(IC, "GST invoices need India Compliance (CI installs it)")
class TestBrandInvoices(IntegrationTestCase):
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
		self.conf = patch.dict(frappe.local.conf, {"growthx_company": COMPANY})
		self.conf.start()

	def tearDown(self):
		self.conf.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_cache(doctype="Sales Invoice")  # naming-series options a test added

	# ------------------------------------------------------------ helpers

	def _account(self, key: str, *products: str):
		"""(user, GX Account doc) of a customer with Kerala billing details and a ready site of each product."""
		user, account = make_customer(f"brand-invoices-{key}@example.com", f"Brand Invoices {key.title()}")
		for product in products:
			self._site(account, product)
		return user, frappe.get_doc("GX Account", account)

	def _site(self, account: str, product: str, status: str = "ready") -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "GX Tenant",
					"account": account,
					"product": product,
					"origin": "imported" if product == DIRECT else "provisioned",
					"subdomain": "brandinv-" + frappe.generate_hash(length=10),
					"status": status,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _invoice(self, account, **kwargs):
		"""The plan's tax invoice for the account, issued as checkout and Record payment issue it."""
		return payu._make_invoice(account, self.plan, tax_invoice.buyer(account, COMPANY), **kwargs)

	def _checkout_invoice(self, account):
		"""The invoice payu.create_checkout issues (PayU checkout), with frappe_payu mocked as in
		test_brand_payu: its Payment Request gets a PayU payment link."""
		real = payu._payment_request

		def with_link(invoice, account, gateway):
			name = real(invoice, account, gateway)
			url = frappe.utils.get_url(f"/payu_checkout?token={TOKEN}")
			frappe.db.set_value("Payment Request", name, "payment_url", url)
			return name

		with (
			fake_payu(),
			patch.object(payu, "gateway_account", return_value=GATEWAY),
			patch.object(payu, "_payment_request", side_effect=with_link),
		):
			checkout, _ = payu.create_checkout(account, self.plan)
		return frappe.get_doc("Sales Invoice", checkout.sales_invoice)

	def _recorded_invoice(self, account, reference: str):
		"""The invoice Record payment issues for a bank transfer (manual_invoice.make, as admin.record_payment and
		add_direct_site's "already paid offline" call it)."""
		bank = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_type": ("in", ["Bank", "Cash"]), "is_group": 0}
		)
		if not bank:
			self.skipTest("the test company has no Bank or Cash account")
		with patch.dict(frappe.local.conf, {"growthx_bank_account": bank}):
			invoice, why = manual_invoice.make(account, self.plan, reference, 150000, date.today())
		self.assertIsNone(why, _last_error())
		return frappe.get_doc("Sales Invoice", invoice)

	def _line(self, si) -> tuple[str, str]:
		"""The invoice's one line: (description, item_name)."""
		self.assertEqual(len(si.items), 1)
		row = frappe.db.get_value("Sales Invoice Item", si.items[0].name, ["description", "item_name"])
		return tuple(row)

	def _year(self, si) -> str:
		"""The invoice's financial year as the series writes it ("26-27"), from its posting date."""
		from erpnext.accounts.utils import get_fiscal_year

		start, end = get_fiscal_year(si.posting_date, company=COMPANY)[1:3]
		return f"{start.year % 100:02d}-{end.year % 100:02d}"

	def _brand(self, invoice: str) -> str | None:
		return frappe.db.get_value("Sales Invoice", invoice, "gx_brand")

	def _series_field(self):
		return frappe.get_meta("Sales Invoice").get_field("naming_series")

	def _pdf_html(self, invoice: str) -> str:
		"""The page tax_invoice.pdf hands Frappe's get_pdf, before get_pdf writes the site's address into its
		relative links (_wkhtmltopdf_html has the page after that)."""
		with (
			patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *a, **k: html.encode()),
			print_view(),
			built_print_bundle(),
		):
			return tax_invoice.pdf(invoice).decode()

	def _wkhtmltopdf_html(self, invoice: str) -> str:
		"""The page wkhtmltopdf gets for the invoice's PDF (what get_pdf passes pdfkit.from_string, after its
		scrub_urls and the rest), on a site at Core's production address."""
		pages = []

		def from_string(html, *args, **kwargs):
			pages.append(html)
			return _blank_pdf()

		with (
			print_view(),
			built_print_bundle(),
			patch.dict(frappe.local.conf, {"host_name": CORE_HOST}),
			patch("frappe.utils.pdf.pdfkit.from_string", side_effect=from_string),
		):
			tax_invoice.pdf(invoice)
		self.assertEqual(len(pages), 1)
		return pages[0]

	# ------------------------------------------------------------ series and brand at issue

	def test_tbo_invoice_series_and_brand(self):
		_, account = self._account("tbo", DIRECT)
		self.assertEqual(brands.account_brand(account.name), "tbo")
		si = self._invoice(account)
		self.assertEqual(si.docstatus, 1)
		self.assertRegex(si.name, r"^TBO/\d{2}-\d{2}/\d{4}$")
		self.assertTrue(si.name.startswith(f"TBO/{self._year(si)}/"), si.name)
		self.assertLessEqual(len(si.name), 16)  # GST's limit on an invoice number
		self.assertEqual(si.naming_series, TBO_SERIES)
		self.assertEqual(self._brand(si.name), "tbo")
		self.assertEqual(si.remarks, TBO_REMARKS)
		self.assertEqual(tax_invoice.print_format_for(si.name), TBO_FORMAT)

	def test_growthx_invoice_unchanged(self):
		cases = {
			"a GrowthX app customer": (self._account("app", APP)[1], 1),
			"a customer with no sites": (self._account("nosites")[1], 1),
			"a Direct-only customer, switch off": (self._account("off", DIRECT)[1], 0),
		}
		# GrowthX's remarks don't follow a display name edited in the desk
		frappe.db.set_value("GX Brand", "growthx", "display_name", "Edited In Desk")
		for label, (account, switch) in cases.items():
			with self.subTest(label):
				frappe.db.set_value("GX Brand", "tbo", "enabled", switch)
				si = self._invoice(account)
				self.assertRegex(si.name, r"^GX/\d{2}-\d{2}/\d{4}$")
				self.assertTrue(si.name.startswith(f"GX/{self._year(si)}/"), si.name)
				self.assertEqual(si.naming_series, gst.SERIES)
				self.assertEqual(self._brand(si.name), "growthx")
				self.assertEqual(si.remarks, GX_REMARKS)
				self.assertEqual(self._line(si), GX_LINE)
				self.assertEqual(tax_invoice.print_format_for(si.name), GX_FORMAT)
		# Record payment's own remarks are kept as given
		si = self._invoice(cases["a GrowthX app customer"][0], remarks="GrowthX bank transfer remarks")
		self.assertEqual(si.remarks, "GrowthX bank transfer remarks")

	# ------------------------------------------------------------ what the invoice sells: TBO Cloud for tbo

	def test_tbo_checkout_invoice_names_tbo_cloud(self):
		_, account = self._account("checkout", DIRECT)
		si = self._checkout_invoice(account)
		self.assertEqual(self._brand(si.name), "tbo")
		self.assertEqual(self._line(si), TBO_LINE)
		self.assertEqual(si.remarks, TBO_REMARKS)
		# the Item, shared with growthx invoices, is as it was
		self.assertEqual(frappe.db.get_value("Item", self.plan.item, "item_name"), "Checkout Test Lifetime")

	def test_tbo_record_payment_invoice_names_tbo_cloud(self):
		_, account = self._account("recorded", DIRECT)
		si = self._recorded_invoice(account, "NEFT-TBO-1")
		self.assertEqual((self._brand(si.name), si.status), ("tbo", "Paid"))
		self.assertEqual(self._line(si), TBO_LINE)
		self.assertEqual(si.remarks, "TBO Cloud Lifetime, paid by bank transfer, reference NEFT-TBO-1")

	def test_growthx_checkout_and_record_payment_invoices_unchanged(self):
		_, account = self._account("gxpaths", APP)
		si = self._checkout_invoice(account)
		self.assertEqual((self._brand(si.name), self._line(si), si.remarks), ("growthx", GX_LINE, GX_REMARKS))
		si = self._recorded_invoice(account, "NEFT-GX-1")
		self.assertEqual(self._line(si), GX_LINE)
		self.assertEqual(
			si.remarks, "GrowthX Checkout Test Lifetime, paid by bank transfer, reference NEFT-GX-1"
		)

	def test_tbo_invoice_line_follows_the_product_name_setting(self):
		_, account = self._account("setting", DIRECT)
		frappe.db.set_value("GX Brand", "tbo", "product_name", "TBO Cloud ERP")
		si = self._invoice(account)
		self.assertEqual(self._line(si), ("TBO Cloud ERP, Lifetime plan", "TBO Cloud ERP Lifetime"))
		self.assertEqual(si.remarks, "TBO Cloud ERP Lifetime, paid online (PayU)")
		# item_name is cut to its 140 characters; the description is whole
		frappe.db.set_value("GX Brand", "tbo", "product_name", "P" * 140)
		si = self._invoice(account)
		self.assertEqual(self._line(si), ("P" * 140 + ", Lifetime plan", "P" * 140))
		# and empty: TBO Cloud
		frappe.db.set_value("GX Brand", "tbo", "product_name", None)
		self.assertEqual(self._line(self._invoice(account)), TBO_LINE)

	def test_tbo_pdf_names_tbo_cloud_not_the_gx_product(self):
		"""The product and Item named as seed.py names them for ERPNext Direct: the tbo invoice's page says TBO
		Cloud; a growthx invoice of the same plan still names the GX Product."""
		frappe.db.set_value("GX Product", self.plan.product, "product_name", "ERPNext Direct")
		frappe.db.set_value(
			"Item",
			self.plan.item,
			{"item_name": "ERPNext Direct Lifetime", "description": "ERPNext Direct, Lifetime plan"},
		)
		_, account = self._account("pdfline", DIRECT)
		si = self._invoice(account)
		html = self._pdf_html(si.name)
		self.assertIn("<td>TBO Cloud, Lifetime plan</td>", html)
		self.assertNotIn("ERPNext Direct", html)
		self.assertNotIn("ERPNext Direct", self._wkhtmltopdf_html(si.name))

		_, app_account = self._account("pdfline-gx", APP)
		gx = self._invoice(app_account)
		self.assertEqual(self._line(gx), ("ERPNext Direct, Lifetime plan", "ERPNext Direct Lifetime"))

	def test_series_change_registers_option(self):
		_, account = self._account("series", DIRECT)
		before = self._invoice(account)
		tbo = frappe.get_doc("GX Brand", "tbo")
		tbo.invoice_series = "TBOX/.GXFY./.####"
		tbo.save()

		field = self._series_field()
		options = field.options.split("\n")
		self.assertIn("TBOX/.GXFY./.####", options)
		self.assertIn(TBO_SERIES, options)  # the old option stays
		self.assertEqual((field.default, options[0]), (gst.SERIES, gst.SERIES))
		after = self._invoice(account)
		self.assertTrue(after.name.startswith(f"TBOX/{self._year(after)}/"), after.name)
		self.assertTrue(before.name.startswith(f"TBO/{self._year(before)}/"), before.name)
		self.assertTrue(frappe.db.exists("Sales Invoice", before.name))  # issued invoices keep their numbers

	def test_ensure_series_adds_an_option_once_and_keeps_the_default(self):
		series = "TBOZ/.GXFY./.####"
		brands.ensure_series(series)
		before = self._series_field().options
		brands.ensure_series(series)  # again: nothing changes
		brands.ensure_series(gst.SERIES)  # already an option: nothing changes
		field = self._series_field()
		self.assertEqual(field.options, before)
		options = field.options.split("\n")
		self.assertEqual((options.count(series), options.count(gst.SERIES)), (1, 1))
		self.assertEqual((field.default, options[0]), (gst.SERIES, gst.SERIES))
		# GST set-up keeps a brand's series (it only moves GX to the top)
		gst._series()
		self.assertIn(series, self._series_field().options.split("\n"))
		self.assertEqual(self._series_field().default, gst.SERIES)

	def test_ensure_brands_adds_the_field_series_and_print_format_once(self):
		frappe.db.set_value("GX Brand", "tbo", "print_format", None)
		brands.ensure_brands()
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "print_format"), TBO_FORMAT)
		self.assertEqual(brands.settings("tbo").print_format, TBO_FORMAT)
		self.assertEqual(brands.settings("growthx").print_format, GX_FORMAT)
		brand = frappe.get_meta("Sales Invoice").get_field("gx_brand")
		self.assertEqual(
			(brand.fieldtype, brand.options, brand.read_only, brand.label),
			("Select", "growthx\ntbo", 1, "Brand"),
		)
		field = self._series_field()
		self.assertIn(TBO_SERIES, field.options.split("\n"))
		self.assertEqual((field.default, field.options.split("\n")[0]), (gst.SERIES, gst.SERIES))

		def state():
			return (
				self._series_field().options,
				self._series_field().default,
				frappe.get_all(
					"Custom Field", {"dt": "Sales Invoice", "fieldname": "gx_brand"}, ["name", "modified"]
				),
				frappe.get_all(
					"Property Setter",
					{"doc_type": "Sales Invoice", "field_name": "naming_series"},
					["name", "value", "modified"],
					order_by="name",
				),
				frappe.get_all("GX Brand", fields=["name", "modified", "print_format"], order_by="name"),
			)

		before = state()
		brands.ensure_brands()
		self.assertEqual(state(), before)
		# a print format chosen in the desk stays
		frappe.db.set_value("GX Brand", "tbo", "print_format", "GST Tax Invoice")
		brands.ensure_brands()
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "print_format"), "GST Tax Invoice")

	# ------------------------------------------------------------ print format by the brand stored at issue

	def test_pdf_uses_issue_brand_after_account_change(self):
		_, account = self._account("turns", DIRECT)
		tbo_invoice = self._invoice(account)
		app_site = self._site(account.name, APP)  # a live GrowthX app: the account is growthx from now on
		self.assertEqual(brands.account_brand(account.name), "growthx")
		self.assertEqual(tax_invoice.print_format_for(tbo_invoice.name), TBO_FORMAT)
		self.assertIn('alt="Team Back Office"', self._pdf_html(tbo_invoice.name))

		gx_invoice = self._invoice(account)
		self.assertTrue(gx_invoice.name.startswith("GX/"), gx_invoice.name)
		self.assertEqual(tax_invoice.print_format_for(gx_invoice.name), GX_FORMAT)
		self.assertNotIn("<img", self._pdf_html(gx_invoice.name))

		# back to tbo (the app archived), and then the switch off: neither invoice changes
		frappe.db.set_value("GX Tenant", app_site, "status", "archived")
		self.assertEqual(brands.account_brand(account.name), "tbo")
		self.assertEqual(tax_invoice.print_format_for(gx_invoice.name), GX_FORMAT)
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		self.assertEqual(tax_invoice.print_format_for(tbo_invoice.name), TBO_FORMAT)
		# an invoice issued before brands has no gx_brand: GrowthX's
		frappe.db.set_value("Sales Invoice", gx_invoice.name, "gx_brand", None)
		self.assertEqual(tax_invoice.print_format_for(gx_invoice.name), GX_FORMAT)

	def test_tbo_print_format_html_no_growthx(self):
		user, account = self._account("pdf", DIRECT)
		si = self._invoice(account)
		frappe.set_user(user)
		try:
			with (
				patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *a, **k: html.encode()),
				print_view() as request,
				built_print_bundle(),
			):
				status, res = _call(customer_api.invoice_pdf, {"id": si.name}, request=request)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(status, 200, _last_error())
		self.assertEqual(
			res.headers["Content-Disposition"], f'attachment; filename="{si.name.replace("/", "-")}.pdf"'
		)
		self.assertTrue(si.name.startswith("TBO/"), si.name)
		html = res.get_data(as_text=True)
		self.assertNotIn("growthx", html.lower())

		invoice = html[html.index('<div class="gx-invoice">') :]
		path = frappe.get_app_path("growthx_core", "public", "images", "tbo-logo.png")
		with open(path, "rb") as f:
			logo = base64.b64encode(f.read()).decode()
		# the logo is in the page itself, so wkhtmltopdf never fetches it
		self.assertIn(f'src="data:image/png;base64,{logo}"', invoice)
		self.assertIn('alt="Team Back Office"', invoice)
		self.assertEqual(invoice.count("Tax Invoice"), 1, invoice)  # one heading
		seller = html[html.index('class="gx-seller"') : html.index('class="gx-title"')]
		for text in (COMPANY, "Hilite Business Park", "GSTIN: 32AAVFT5109L1ZQ"):
			self.assertIn(text, seller)  # the same seller as GrowthX's invoices
		for text in (si.name, "Brand Invoices Pdf", "Amount due"):
			self.assertIn(text, invoice)

		# and nowhere in the format's own files
		for name in ("team_back_office_tax_invoice.html", "team_back_office_tax_invoice.json"):
			with open(frappe.get_app_path("growthx_core", *TBO_FOLDER, name)) as f:
				self.assertNotIn("growthx", f.read().lower(), name)
		self.assertEqual(
			frappe.db.get_value("Print Format", TBO_FORMAT, ["standard", "doc_type", "disabled"]),
			("Yes", "Sales Invoice", 0),
		)

	# ------------------------------------------------------------ the page wkhtmltopdf gets

	def test_tbo_pdf_page_names_no_core_address(self):
		"""Frappe writes the site's address into every relative link of the page it hands wkhtmltopdf, and Core's
		address names GrowthX: a tbo invoice's page refers to nothing outside itself."""
		_, account = self._account("host", DIRECT)
		si = self._invoice(account)
		html = self._wkhtmltopdf_html(si.name)
		self.assertNotIn("growthx", html.lower())
		self.assertNotIn(CORE_HOST.removeprefix("https://"), html)
		self.assertIn('alt="Team Back Office"', html)
		self.assertIn(si.name, html)
		# no link, script or image from anywhere but the page itself
		self.assertNotRegex(html, r"""\b(src|href)\s*=\s*(?!["']?data:)""")
		self.assertNotIn("<link", html)
		self.assertNotIn("action-banner", html)  # the "Get PDF" link, not printed
		# the print stylesheet is in the page, child selectors intact; its font and image are left out
		self.assertIn(".tbo-test-bundle > .marker { color: #17667f; }", html)
		self.assertIn(".table-bordered", html)  # Bootstrap, from the bundle
		self.assertNotIn("test-font.woff2", html)
		self.assertNotIn("test-background.png", html)
		self.assertIn("url(\"data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg'></svg>\")", html)

	def test_growthx_pdf_page_unchanged(self):
		_, account = self._account("gxhost", APP)
		si = self._invoice(account)
		with (
			patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *a, **k: html.encode()),
			print_view(),
			built_print_bundle(),
		):
			handed = tax_invoice.pdf(si.name).decode()
			with payu._as_administrator():
				rendered = frappe.get_print("Sales Invoice", si.name, GX_FORMAT, no_letterhead=1)
		self.assertEqual(handed, rendered)  # byte for byte what Frappe renders, as before

		html = self._wkhtmltopdf_html(si.name)
		# (get_pdf has re-written the tags by then: attributes in another order)
		self.assertIn(f'<link href="{CORE_HOST}{BUNDLE}" rel="stylesheet"', html)
		self.assertIn(f'href="{CORE_HOST}/api/method/frappe.utils.print_format.download_pdf', html)
		self.assertNotIn(".tbo-test-bundle", html)

	def test_tbo_pdf_refuses_a_missing_stylesheet(self):
		"""Styles are never silently left out: without the built print stylesheet the PDF fails."""
		_, account = self._account("nobundle", DIRECT)
		si = self._invoice(account)
		pdf = patch("frappe.utils.pdf.get_pdf", side_effect=lambda html, *a, **k: html.encode())
		with self.subTest("not in assets.json"), pdf as get_pdf, print_view():  # links /print.bundle.css
			with self.assertRaisesRegex(FileNotFoundError, "print.bundle.css"):
				tax_invoice.pdf(si.name)
			get_pdf.assert_not_called()
		with self.subTest("not on disk"), pdf as get_pdf, print_view(), built_print_bundle():
			with patch.object(tax_invoice, "_assets_dir", return_value=frappe.get_app_path("growthx_core")):
				with self.assertRaisesRegex(FileNotFoundError, "print.bundle.TEST1234.css"):
					tax_invoice.pdf(si.name)
			get_pdf.assert_not_called()

	# ------------------------------------------------------------ the TBO format is GrowthX's plus the logo

	def test_tbo_format_is_the_growthx_format_with_the_logo(self):
		"""The Team Back Office template is a copy of GrowthX's: a GST fix to one must be made to both."""
		gx_html, gx = _format_files(GX_FOLDER, "growthx_tax_invoice")
		tbo_html, tbo = _format_files(TBO_FOLDER, "team_back_office_tax_invoice")

		def without_header(html: str) -> str:
			self.assertTrue(html.startswith("{#-"), html[:40])
			return html[html.index("-#}") + len("-#}") :]

		logo = '\t<div class="gx-logo"><img src="{{ tbo_invoice_logo() }}" alt="Team Back Office"></div>\n'
		self.assertEqual(without_header(tbo_html).count(logo), 1)
		self.assertEqual(without_header(tbo_html).replace(logo, ""), without_header(gx_html))

		self.assertTrue(tbo["css"].startswith(gx["css"]))
		added = tbo["css"][len(gx["css"]) :].splitlines()
		self.assertTrue(added and all(line.startswith(".gx-logo") for line in added), added)
		for key in ("name", "creation", "modified", "css"):
			del gx[key], tbo[key]
		self.assertEqual(tbo, gx)  # margins, page number, PDF generator: the same
