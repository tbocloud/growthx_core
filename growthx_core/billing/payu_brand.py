"""Team Back Office receipts for PayU payments: the payu_confirmation_overrides hook (hooks.py).

frappe_payu mails the customer a receipt when a payment completes (with the invoice attached, if PayU
Settings say so). It calls confirmation_overrides() first. For a payment on an invoice issued under tbo (its
stored gx_brand, tax_invoice.issued_brand), the receipt becomes Team Back Office's: sender and replies, name,
footer, logo, colour and the invoice's print format. Any other payment (an invoice issued under growthx or
before brands, or a reference that isn't a Core invoice's Payment Request) gets {}: frappe_payu's receipt as
before.

The brand is the invoice's, fixed when it was issued, never the account's now. The function never raises for
an unexpected reference.
"""

import frappe

from growthx_core import brands
from growthx_core.billing import tax_invoice


def confirmation_overrides(attempt_name: str, data: dict) -> dict:
	"""What frappe_payu changes in this payment attempt's receipt (see the module docstring)."""
	invoice = _invoice(data)
	if not invoice or tax_invoice.issued_brand(invoice) != "tbo":
		return {}
	return {
		**brands.mail_kwargs("tbo"),  # sender, and replies to the support inbox
		"company": "Team Back Office",
		"footer_html": "Team Back Office · https://teambackoffice.com",  # the TBO Email Account's footer line
		"email_logo": brands.settings("tbo").logo_url,
		"brand_color": "#17667f",
		"print_format": brands.TBO_PRINT_FORMAT,
	}


def _invoice(data) -> str | None:
	"""The Sales Invoice the attempt pays: the reference of its Payment Request (the attempt data's
	reference_doctype / reference_docname). None for any other reference."""
	if not isinstance(data, dict) or data.get("reference_doctype") != "Payment Request":
		return None
	payment_request = data.get("reference_docname")
	if not payment_request or not isinstance(payment_request, str):
		return None
	row = frappe.db.get_value(
		"Payment Request", payment_request, ["reference_doctype", "reference_name"], as_dict=True
	)
	if not row or row.reference_doctype != "Sales Invoice":
		return None
	return row.reference_name or None
