"""GST tax invoices for plans paid online (India Compliance).

The plan price includes GST, so the invoice total is always the plan price:
₹1,50,000 = ₹1,27,118.64 + ₹22,881.36 GST.

- The seller is the company and its own address, as growthx_core.setup.gst.run sets them up.
- The buyer is the customer's billing details (growthx_core.billing.billing_details): the billing name
  as the invoice's customer name, plus the Billing Address and its GSTIN.
- GST is CGST + SGST (In-State template) when the customer's state is the company's, and IGST
  (Out-State) otherwise. The Item Tax Template for the plan's rate goes on the item row.
- The invoice is refused (Unavailable, so 503 for the customer) when anything is missing, and when the
  total isn't the plan price or the GST isn't the plan's rate. A customer must never be charged a
  different amount, or get an invoice without the GST.

`buyer_snapshot` is what an unpaid invoice must still match (the billing name, the address as printed,
the place of supply and the GSTIN; for an export, also the tax ID and the LUT declaration); otherwise the
checkout is replaced.

A billing address outside India makes an export of services without payment of GST, under TBO's LUT
(India Compliance: GST category Overseas, place of supply 96-Other Countries, is_export_with_gst off; Core
sets all three on the invoice, and saves the Address as Overseas, which India Compliance requires of an address
outside India). The invoice has no GST rows, so its total is the plan price with no GST; the line keeps the
plan's item, SAC and Item Tax Template, and India Compliance makes it Zero-Rated (check requires it). The LUT declaration (LUT_WORDING and the
ARN) goes in the invoice's Terms, as issued, and the PDF prints it. The LUT is GX Billing Settings' ARN and
financial year: an export invoice is refused (Unavailable) without one for the invoice's financial year,
or with SEZ / Overseas transactions off in GST Settings.

The PDF is GrowthX's own print format, "GrowthX Tax Invoice" (billing/print_format), also the Sales
Invoice default in the desk (setup.gst). India Compliance's "GST Tax Invoice" doesn't print the
supplier's address (it expects a letterhead to), shows the company logo even when there is none, and
puts its heading in the page header, which wkhtmltopdf repeats on every page. Ours has one heading in
the page: the company with its address, state, state code and GSTIN, "Tax Invoice", the number and
the date. No letterhead.

The print format follows the brand stored on the invoice when it was issued (Sales Invoice gx_brand,
print_format_for), never the account's brand now: an invoice issued under tbo is always "Team Back Office
Tax Invoice", the same invoice with the Team Back Office logo, and one issued under growthx (or before
brands) always GrowthX's. The logo is in the page as a data: URI (tbo_invoice_logo), since wkhtmltopdf
fetches any other image from the site's own address, and a failed fetch fails the whole PDF.

A Team Back Office invoice's PDF page refers to nothing outside itself (self_contained): Frappe's PDF step
writes the site's address into every relative link (frappe.utils.pdf.get_pdf, scrub_urls), and Core's
address names GrowthX. So the print view's stylesheet is put in the page, its script and its "Get PDF"
banner (neither printed) are left out, and its CSS loads no fonts or images. A GrowthX invoice's page goes
to wkhtmltopdf exactly as before.
"""

import base64
import os
import re
from urllib.parse import urlsplit

import frappe
from frappe.utils import cint, flt, nowdate

from growthx_core import brands

# GrowthX's print format: growthx invoices' (brands.settings), and the Sales Invoice default in the desk.
PRINT_FORMAT = brands.GROWTHX_PRINT_FORMAT
TBO_LOGO = ("public", "images", "tbo-logo.png")
# A url(...) in CSS that wkhtmltopdf would load from somewhere (a font, an image); data: URIs and #fragments
# are part of the page.
CSS_EXTERNAL_URL = re.compile(r"""url\(\s*(['"]?)(?!data:|#)[^'")]*\1\s*\)""", re.IGNORECASE)
# GST on each line is rounded to the paisa, so the computed tax may differ from the exact split by a
# paisa or two.
TAX_TOLERANCE = 0.05
OVERSEAS = "Overseas"
EXPORT_PLACE_OF_SUPPLY = "96-Other Countries"
ZERO_RATED = "Zero-Rated"  # India Compliance's gst_treatment of an export line (GSTR-1)
# Rule 46's wording, until the accountant gives the exact text.
LUT_WORDING = "Supply meant for export of services under LUT without payment of integrated tax"
SETTINGS = "GX Billing Settings"


def _unavailable(reason: str):
	from growthx_core.billing.payu import Unavailable

	return Unavailable(reason)


def buyer(account, company: str) -> frappe._dict:
	from frappe.contacts.doctype.address.address import render_address

	"""Who the invoice is for, and which GST applies, from the account's current billing details."""
	from growthx_core.billing import billing_details
	from growthx_core.setup import gst

	if not billing_details.available():
		raise _unavailable("india_compliance isn't installed: no GST invoices")
	customer_address = billing_details.address_name(account.customer)
	if not customer_address:
		raise _unavailable(f"account {account.name} has no billing address")
	company_address = gst._company_address(company)
	if not company_address:
		raise _unavailable(f"{company} has no company address; run growthx_core.setup.gst.run")

	address = frappe.db.get_value(
		"Address", customer_address, ["address_title", "state", "gstin", "country"], as_dict=True
	)
	if (address.country or billing_details.COUNTRY) != billing_details.COUNTRY:
		return _export_buyer(account, company, customer_address, address, company_address)
	company_state = frappe.db.get_value("Address", company_address, "state")
	codes = billing_details.states()
	if address.state not in codes:
		raise _unavailable(f"billing address {customer_address} has an unknown state {address.state!r}")
	tax_category = gst.IN_STATE if address.state == company_state else gst.OUT_STATE
	try:
		template = gst.sales_template(company, tax_category)
	except frappe.ValidationError as e:
		raise _unavailable(str(e)) from e
	return frappe._dict(
		customer_name=address.address_title or account.account_name,
		customer_address=customer_address,
		# as ERPNext prints it on the invoice (address_display)
		address_display=render_address(customer_address, check_permissions=False),
		company_address=company_address,
		gstin=address.gstin or None,
		place_of_supply=f"{codes[address.state]}-{address.state}",
		tax_category=tax_category,
		taxes_and_charges=template,
	)


def _export_buyer(account, company: str, customer_address: str, address, company_address: str):
	"""buyer() for a billing address outside India: an export of services under the LUT, without GST."""
	from frappe.contacts.doctype.address.address import render_address

	declaration = lut(company)
	if not frappe.db.get_single_value("GST Settings", "enable_overseas_transactions", cache=False):
		raise _unavailable(
			"GST Settings has SEZ / Overseas transactions off: no export invoices;"
			" run growthx_core.setup.gst.run"
		)
	return frappe._dict(
		customer_name=address.address_title or account.account_name,
		customer_address=customer_address,
		address_display=render_address(customer_address, check_permissions=False),
		company_address=company_address,
		gstin=None,
		gst_category=OVERSEAS,
		place_of_supply=EXPORT_PLACE_OF_SUPPLY,
		tax_category="",
		taxes_and_charges="",
		tax_id=frappe.db.get_value("Customer", account.customer, "tax_id") or None,
		lut=declaration,
	)


def is_export(doc) -> bool:
	"""An export invoice, or buyer(): GST category Overseas and place of supply 96-Other Countries (India
	Compliance's export; is_export_with_gst is always off on ours)."""
	return doc.get("gst_category") == OVERSEAS and doc.get("place_of_supply") == EXPORT_PLACE_OF_SUPPLY


def lut(company: str) -> str:
	"""The LUT declaration for an export invoice made today: LUT_WORDING and GX Billing Settings' ARN, which
	must be for today's financial year (as the invoice number writes it, "26-27"). Unavailable otherwise."""
	from growthx_core.billing.doctype.gx_billing_settings.gx_billing_settings import short_year
	from growthx_core.setup import gst

	try:
		arn = frappe.db.get_single_value(SETTINGS, "lut_arn", cache=False)
		year = frappe.db.get_single_value(SETTINGS, "lut_financial_year", cache=False)
	except frappe.ValidationError:  # "Field … does not exist": before the Migrate that adds them
		arn = year = None
	if not arn or not year:
		raise _unavailable("GX Billing Settings has no LUT (ARN and financial year): no export invoices")
	try:
		current = gst.naming_fiscal_year(frappe._dict(posting_date=nowdate(), company=company))
	except frappe.ValidationError as e:  # no Fiscal Year for today
		raise _unavailable(str(e)) from e
	if short_year(year) != current:
		raise _unavailable(
			f"the LUT in GX Billing Settings is for {year}, not this financial year ({current}):"
			" no export invoices"
		)
	return f"{LUT_WORDING}\nLUT ARN {arn}"


def buyer_snapshot(details) -> tuple:
	"""What an invoice for this buyer() says about them: billing name, address, place of supply, GSTIN, and
	for an export the tax ID and the LUT declaration."""
	return (
		details.customer_name,
		details.address_display,
		details.place_of_supply,
		details.gstin or None,
		details.get("tax_id") or None,
		details.get("lut") or None,
	)


def invoice_snapshot(si) -> tuple | None:
	"""The same for a Sales Invoice (a doc or a name); None if it was issued before GST invoicing."""
	if isinstance(si, str):
		si = frappe.db.get_value(
			"Sales Invoice",
			si,
			[
				"customer_name",
				"address_display",
				"place_of_supply",
				"billing_address_gstin",
				"taxes_and_charges",
				"gst_category",
				"tax_id",
				"terms",
			],
			as_dict=True,
		)
	export = bool(si) and is_export(si)
	if not si or not (si.taxes_and_charges or export):
		return None
	return (
		si.customer_name,
		si.address_display,
		si.place_of_supply,
		si.billing_address_gstin or None,
		(si.tax_id or None) if export else None,
		(si.terms or None) if export else None,
	)


def sync_customer_name(customer: str, details):
	"""ERPNext copies the Customer's customer_name onto the invoice; it must be the billing name
	(billing_details.save keeps them equal, this covers details saved before it did)."""
	if frappe.db.get_value("Customer", customer, "customer_name") != details.customer_name:
		frappe.db.set_value("Customer", customer, "customer_name", details.customer_name)


def apply(si, details, plan, company: str):
	"""Set the GST parts of a new (unsaved) Sales Invoice for the plan."""
	from erpnext.controllers.accounts_controller import get_taxes_and_charges

	from growthx_core.setup import gst

	if flt(plan.gst_rate) and not cint(plan.gst_included):
		raise _unavailable(f"plan {plan.name} is priced without GST; invoices need GST-inclusive prices")
	try:
		item_tax_template = gst.item_tax_template(company, flt(plan.gst_rate))
	except frappe.ValidationError as e:
		raise _unavailable(str(e)) from e

	si.update(
		{
			"customer_address": details.customer_address,
			"company_address": details.company_address,
			"tax_category": details.tax_category,
			"taxes_and_charges": details.taxes_and_charges,
		}
	)
	for row in si.items:
		row.item_tax_template = item_tax_template
	if is_export(details):
		# No GST rows (with none, the line's Item Tax Template charges nothing), and none added by ERPNext
		# from the Item Tax Template either (Accounts Settings' add_taxes_from_item_tax_template).
		si.update(
			{
				"gst_category": details.gst_category,
				"place_of_supply": details.place_of_supply,
				"is_export_with_gst": 0,
				"terms": details.lut,
			}
		)
		si.set("taxes", [])
		si.flags.dont_auto_add_taxes = True
		return
	si.set("taxes", get_taxes_and_charges("Sales Taxes and Charges Template", details.taxes_and_charges))


def check(si, details, plan):
	"""After insert, before submit: the invoice must be exactly the plan price, with the plan's GST,
	for the buyer it was made for. No GST only for a buyer outside India, on an export invoice."""
	price = flt(plan.price, 2)
	export = is_export(details)
	expected_tax = 0 if export else flt(price - price / (1 + flt(plan.gst_rate) / 100), 2)
	total = flt(si.rounded_total or si.grand_total, 2)
	problems = []
	if flt(si.grand_total, 2) != price or total != price:
		problems.append(f"total {si.grand_total} (rounded {si.rounded_total}) is not the plan price {price}")
	if export and (si.taxes or flt(si.total_taxes_and_charges) or cint(si.is_export_with_gst)):
		problems.append(f"an export invoice has GST {si.total_taxes_and_charges} in {len(si.taxes)} rows")
	elif export and any(row.get("gst_treatment") != ZERO_RATED for row in si.items):
		treatments = sorted({row.get("gst_treatment") or "none" for row in si.items})
		problems.append(f"an export invoice's lines are {', '.join(treatments)}, not {ZERO_RATED}")
	elif abs(flt(si.total_taxes_and_charges) - expected_tax) > TAX_TOLERANCE:
		problems.append(
			f"GST {si.total_taxes_and_charges} is not {plan.gst_rate}% of {price} ({expected_tax})"
		)
	if invoice_snapshot(si) != buyer_snapshot(details):
		problems.append(f"buyer {invoice_snapshot(si)} is not {buyer_snapshot(details)}")
	if problems:
		raise _unavailable(f"invoice for plan {plan.name}: " + "; ".join(problems))


def issued_brand(invoice: str) -> str:
	"""The brand stored on the invoice when it was issued (gx_brand). Empty, on invoices from before brands,
	is growthx."""
	return frappe.db.get_value("Sales Invoice", invoice, "gx_brand") or "growthx"


def print_format_for(invoice: str) -> str:
	"""The invoice's print format: that of the brand it was issued under."""
	return brands.settings(issued_brand(invoice)).print_format


def tbo_invoice_logo() -> str:
	"""Jinja method (hooks.py) for the Team Back Office Tax Invoice: its logo, as a data: URI."""
	with open(frappe.get_app_path("growthx_core", *TBO_LOGO), "rb") as f:
		return "data:image/png;base64," + base64.b64encode(f.read()).decode()


def pdf(invoice: str) -> bytes:
	"""What frappe.get_print(as_pdf=True) does for wkhtmltopdf, with no letterhead, in the invoice's own
	print format (print_format_for). A tbo invoice's page is made self-contained first; a growthx one goes
	as Frappe renders it, as before."""
	from frappe.utils.pdf import get_pdf

	from growthx_core.billing.payu import _as_administrator

	brand = issued_brand(invoice)
	print_format = brands.settings(brand).print_format
	with _as_administrator():
		html = frappe.get_print("Sales Invoice", invoice, print_format, no_letterhead=1)
		if brand != "growthx":
			html = self_contained(html)
		return get_pdf(html)


def self_contained(html: str) -> str:
	"""Frappe's print view page with nothing that points outside it, so that no site address is written in
	(get_pdf's scrub_urls) and wkhtmltopdf fetches nothing: the "Get PDF" banner and the linked scripts go
	(neither is printed; get_pdf turns JavaScript off), each linked stylesheet is put in the page, and no
	CSS url() loads a font or an image. A stylesheet that can't be read is an error, never left out."""
	from bs4 import BeautifulSoup
	from bs4.element import Stylesheet

	soup = BeautifulSoup(html, "html.parser")
	for tag in soup.select(".action-banner"):
		tag.decompose()
	for tag in soup.find_all("script", src=True):
		tag.decompose()
	for link in soup.find_all("link", rel="stylesheet"):
		style = soup.new_tag("style")
		style.string = Stylesheet(_asset_text(link.get("href")))
		link.replace_with(style)
	for style in soup.find_all("style"):
		if style.string:
			style.string = Stylesheet(CSS_EXTERNAL_URL.sub("none", style.string))
	return str(soup)


def _asset_text(href: str | None) -> str:
	"""A built asset the print view links (/assets/…, from assets.json), read from where the web server serves
	/assets/: the bench's sites/assets."""
	path = urlsplit(href or "").path
	file = os.path.join(_assets_dir(), path.removeprefix("/assets/"))
	if not path.startswith("/assets/") or not os.path.isfile(file):
		raise FileNotFoundError(
			f"Team Back Office invoice PDF: the print view's stylesheet {href!r} isn't a built asset in"
			f" {_assets_dir()} (bench build)"
		)
	with open(file, encoding="utf-8") as f:
		return f.read()


def _assets_dir() -> str:
	return os.path.join(frappe.local.sites_path, "assets")


def filename(invoice: str) -> str:
	return invoice.replace("/", "-") + ".pdf"
