"""The PayU receipt in Core's email layout, for both brands: the payu_confirmation_overrides hook (hooks.py).

frappe_payu mails the customer a receipt when a payment completes (with the invoice attached, if PayU Settings
say so). It calls confirmation_overrides() first. For a payment on a Core Sales Invoice (the reference of the
attempt's Payment Request), Core supplies the whole email, the copy deck's payu-payment-receipt: `subject`,
`message_html` (layout.render of emails.billing.payu_payment_receipt) and `inline_images` (the layout's
images, layout.images), with replies to the brand's support inbox. frappe_payu sends that HTML as it is (raw_html, no frame)
and still attaches the invoice itself.

The brand is the invoice's, fixed when it was issued (its stored gx_brand, tax_invoice.issued_brand), never the
account's now. tbo also keeps today's keys: Team Back Office's sender, name, footer, logo, colour and the
invoice's print format (a frappe_payu from before message_html still sends Team Back Office's receipt with
them). growthx adds no print format, so the attachment stays as it is today, and no sender (the default
outgoing Email Account).

Any other payment (a reference that isn't a Core invoice's Payment Request) gets {}: frappe_payu's own receipt
as before. The function never raises for an unexpected reference. frappe_payu is never imported.

If the receipt can't be built (any error in gathering its values or rendering it), the hook still returns
the brand's keys, without subject, message_html and inline_images, and logs the cause named by the invoice:
frappe_payu then sends its own receipt with them, so a tbo customer keeps Team Back Office's sender, branding
and print format. growthx's are then only the replies to its support inbox.
"""

import html
import json
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import (
	cint,
	flt,
	fmt_money,
	get_datetime,
	get_system_timezone,
	now_datetime,
	strip_html_tags,
)

from growthx_core import brands
from growthx_core.billing import tax_invoice
from growthx_core.emails import billing, formats, layout
from growthx_core.emails.layout import Item

# PayU's payment mode (the "mode" of its response, kept in the attempt's Integration Request output), as
# customers know it: frappe_payu's own labels (email_templates.MODE_LABELS). Any other mode is shown as sent.
MODE_LABELS = {
	"CC": "Credit card",
	"DC": "Debit card",
	"NB": "Net banking",
	"UPI": "UPI",
	"CASH": "Wallet",
	"EMI": "EMI",
}


def confirmation_overrides(attempt_name: str, data: dict) -> dict:
	"""What frappe_payu changes in this payment attempt's receipt (see the module docstring). If the receipt
	can't be built, the brand's keys alone (logged, named by the invoice): frappe_payu then sends its own
	receipt with them, so a tbo customer still gets Team Back Office's, never GrowthX's."""
	invoice = _invoice(data)
	if not invoice:
		return {}
	brand = tax_invoice.issued_brand(invoice.name)
	overrides = _brand_keys(brand)
	try:
		email = _receipt(brand, invoice, attempt_name, data)
		overrides.update(
			{
				"subject": email.subject,
				"message_html": layout.render(brand, email),
				"inline_images": layout.images(brand),
			}
		)
	except Exception:
		frappe.log_error(title=f"GrowthX: could not build the PayU receipt for {invoice.name}")
	return overrides


def _brand_keys(brand: str) -> dict:
	"""The receipt's keys that come from the brand, with or without the new email: replies to the brand's
	support inbox; for tbo also Team Back Office's sender, name, footer (so PayU Settings' GrowthX footer note
	doesn't show), logo, colour and print format."""
	if brand != "tbo":
		return {"reply_to": brands.settings(brand).support_email}
	return {
		**brands.mail_kwargs("tbo"),  # sender, and replies to the support inbox
		"company": "Team Back Office",
		"footer_html": "Team Back Office · https://teambackoffice.com",  # the TBO Email Account's footer line
		"email_logo": brands.settings("tbo").logo_url,
		"brand_color": "#17667f",
		"print_format": brands.TBO_PRINT_FORMAT,
	}


def _invoice(data):
	"""The Sales Invoice the attempt pays: the reference of its Payment Request (the attempt data's
	reference_doctype / reference_docname). None for any other reference, or an invoice that doesn't exist."""
	if not isinstance(data, dict) or data.get("reference_doctype") != "Payment Request":
		return None
	payment_request = data.get("reference_docname")
	if not payment_request or not isinstance(payment_request, str):
		return None
	row = frappe.db.get_value(
		"Payment Request", payment_request, ["reference_doctype", "reference_name"], as_dict=True
	)
	if not row or row.reference_doctype != "Sales Invoice" or not row.reference_name:
		return None
	if not frappe.db.exists("Sales Invoice", row.reference_name):
		return None
	return frappe.get_doc("Sales Invoice", row.reference_name)


def _receipt(brand: str, invoice, attempt_name: str, data) -> layout.Email:
	"""The receipt's Email: the attempt's amount, when it completed and how it was paid (its Integration
	Request), and the invoice's lines."""
	attempt = None
	if attempt_name and isinstance(attempt_name, str):
		attempt = frappe.db.get_value(
			"Integration Request", attempt_name, ["output", "modified"], as_dict=True
		)
	output = _output(attempt.output if attempt else None)
	amount = fmt_money(
		data.get("amount") or invoice.grand_total, currency=data.get("currency") or invoice.currency
	)
	mode = str(output.get("mode") or "").strip()
	return billing.payu_payment_receipt(
		brand,
		name=_name(invoice, data),
		amount=amount,
		paid_at=_paid_at(attempt.modified if attempt else None),
		invoice_name=invoice.name,
		attached=_invoice_attached(data),
		payment_method=MODE_LABELS.get(mode.upper(), mode) or None,
		payu_reference=str(output.get("mihpayid") or "").strip() or None,
		items=_items(invoice),
	)


def _output(text) -> dict:
	"""The Integration Request's output: PayU's response as frappe_payu keeps it (gateway.safe_details)."""
	try:
		output = json.loads(text or "{}")
	except ValueError:
		return {}
	return output if isinstance(output, dict) else {}


def _paid_at(modified) -> str:
	"""{paid_at}: when the payment completed (the Integration Request's modified, in the site's time zone), as
	"2 Dec 2026, 3:40 pm IST"."""
	value = get_datetime(modified) if modified else now_datetime()
	value = value.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return f"{formats.day(value)}, {formats.time_label(value)}"


def _name(invoice, data) -> str | None:
	"""{name}: the full name of the invoice's account's user, else the account name (as the renewal emails
	greet). An invoice with no GX Account: the payer's, else the invoice's customer name."""
	account = frappe.db.get_value(
		"GX Account", {"customer": invoice.customer}, ["user", "account_name"], as_dict=True
	)
	if account:
		return formats.greeting_name(account.user, account.account_name)
	return formats.greeting_name(data.get("payer_email"), invoice.customer_name)


def _invoice_attached(data) -> bool:
	"""frappe_payu attaches the invoice when the attempt's PayU Settings say so (attach_invoice_to_confirmation).
	False when that can't be read (no PayU Settings: frappe_payu isn't installed), so the receipt never claims an
	attachment it may not have."""
	settings = data.get("gateway_settings")
	if not settings or not isinstance(settings, str) or not frappe.db.table_exists("PayU Settings"):
		return False
	return bool(cint(frappe.db.get_value("PayU Settings", settings, "attach_invoice_to_confirmation")))


def _items(invoice) -> tuple[Item, ...]:
	"""The invoice's lines: description, then the period of the plan whose Item is on the line ({item}), the
	quantity, rate and amount with the invoice's GST wording ({line_price})."""
	wording = _gst_wording(invoice)
	items = []
	for row in invoice.items:
		description = " ".join(html.unescape(strip_html_tags(row.description or row.item_name or "")).split())
		intervals = (
			set(frappe.get_all("GX Plan", {"item": row.item_code}, pluck="billing_interval"))
			if row.item_code
			else set()
		)
		if len(intervals) == 1:  # one Item per plan; plans that share an Item and disagree give no period
			description = billing.item_label(description, intervals.pop())
		qty = flt(row.qty)
		items.append(
			Item(
				description,
				int(qty) if qty.is_integer() else qty,
				_money(row.rate, invoice.currency, wording),
				_money(row.amount, invoice.currency, wording),
			)
		)
	return tuple(items)


def _gst_wording(invoice) -> str | None:
	"""The GST wording of {price} for this invoice: "no GST (export of services)" on an export invoice,
	"incl. GST" when its GST is inside its prices (every Core invoice in India). None otherwise."""
	if tax_invoice.is_export(invoice):
		return "no GST (export of services)"
	if invoice.taxes and all(cint(tax.included_in_print_rate) for tax in invoice.taxes):
		return "incl. GST"
	return None


def _money(value, currency: str, wording: str | None) -> str:
	text = fmt_money(value, currency=currency)
	return f"{text} {wording}" if wording else text
