"""The tboindia Sales Order for one queued GrowthX payment (spec section 6, step 3).

The order only records the sale: Core's GST invoice is the legal one, and the order is closed once submitted.
Its totals must equal that invoice to the paisa. Core prices include GST, and Core's ERPNext backs the net
amount and GST out of the price (tax rows "included in print rate"); for many prices it then moves a paisa
into or out of the grand total (₹10 in-state: ₹8.47 + ₹0.76 + ₹0.76, grand total ₹10.00). No net rate with
GST added on top gives that, so the order's line carries the GST-inclusive price and tboindia's own GST
template rows, marked included in the print rate, with tboindia's Item Tax Template for the GST rate on the
line (as Core's invoice has Core's): tboindia's ERPNext then makes the same computation as Core's did.
"""

import json

import frappe
from frappe.utils import flt, getdate

from growthx_core.billing.tboindia.client import TboindiaError
from growthx_core.partners import commissions

COMPANY = "TBO TEAM BACK OFFICE INTERNATIONAL LLP"
COMPANY_STATE = "Kerala"
COMPANY_STATE_CODE = "32"  # Kerala's GST state code, a GSTIN's first two digits
IN_STATE = "Output GST In-state - TBO"
OUT_STATE = "Output GST Out-state - TBO"
PERIODS = {"one_time": "Lifetime", "month": "Monthly", "year": "Yearly"}
REMARK = (
	"GrowthX payment {gateway} {reference}; GST invoice {invoice} issued by GrowthX Core. "
	"Record only: do not invoice."
)
TAX_FIELDS = ("charge_type", "account_head", "description", "rate", "cost_center")


def item_code(product: str) -> str:
	"""tboindia's Item for a Core product: `solar` -> `GX-SOLAR`."""
	return f"GX-{product.upper()}"


def item_tax_template(gst_rate) -> str:
	"""tboindia's Item Tax Template for a GST rate (India Compliance's): 18 -> `GST 18% - TBO`."""
	return f"GST {flt(gst_rate):g}% - TBO"


def template_for(place_state: str | None, gstin: str | None = None) -> str:
	"""In-state GST when the order's address is in the company's state, or there's no address. An address
	with a GSTIN is in the state its first two digits name, as India Compliance reads it."""
	gstin = (gstin or "").strip()
	if gstin:
		return IN_STATE if gstin[:2] == COMPANY_STATE_CODE else OUT_STATE
	if not place_state or place_state.strip().casefold() == COMPANY_STATE.casefold():
		return IN_STATE
	return OUT_STATE


def remark(row) -> str:
	return REMARK.format(gateway=row.gateway, reference=row.reference, invoice=row.sales_invoice or "none")


def inclusive_taxes(template: str, rows: list, item_tax: dict) -> list[dict]:
	"""The template's tax rows with GST inside the line's rate. On the line, ERPNext charges each row at
	the rate the Item Tax Template gives its account, else the row's own; together they must be the GST
	rate Core charged, or the order wouldn't match Core's invoice (`tax_mismatch`, for a person to fix)."""
	rows = sorted(rows or [], key=lambda t: t.get("idx") or 0)
	charged = sum(flt(item_tax["rates"].get(t.get("account_head"), t.get("rate"))) for t in rows)
	if (
		not rows
		or any(t.get("charge_type") != "On Net Total" for t in rows)
		or flt(charged, 3) != flt(item_tax["rate"], 3)
	):
		raise TboindiaError(
			"tax_mismatch",
			f"{template} with {item_tax['name']} charges {charged:g}% GST on the net total, "
			f"not {item_tax['rate']:g}%",
		)
	return [
		{**{f: t[f] for f in TAX_FIELDS if t.get(f) not in (None, "")}, "included_in_print_rate": 1}
		for t in rows
	]


def build_order(row, customer, invoice, template, taxes, item_tax, address=None, item=None) -> dict:
	"""The Sales Order for `Client.insert`.

	row: the GX tboindia Sales Order row; customer: tboindia's Customer (None in a dry run that would create
	it); invoice: Core's Sales Invoice (grand_total, posting_date) or None; template: tboindia's GST template
	for the order's address (template_for) and taxes: its rows; item_tax: tboindia's Item Tax Template for
	the GST rate ({"name", "rate", "rates": {account: rate}}); address: the address in tboindia;
	item: tboindia's Item name (default `GX-<PRODUCT>`)."""
	plan = frappe.db.get_value(
		"GX Plan",
		row.plan,
		["plan_name", "billing_interval", "price", "gst_included", "gst_rate"],
		as_dict=True,
	)
	product = frappe.db.get_value("GX Product", row.product, "product_name") or row.product
	period = PERIODS.get(plan.billing_interval, plan.billing_interval)
	if invoice:
		rate = flt(invoice["grand_total"], 2)
	else:
		# The price when the payment was made (a row queued before that was kept: the plan's price now).
		rate = flt(row.get("gross_amount"), 2) or commissions.to_rupees(commissions.plan_gross_paise(plan))
	paid_on = getdate(row.paid_on)
	po_date = getdate(invoice["posting_date"]) if invoice else paid_on
	# Core dates its invoice the day it's made, which can be after the payment (a Record payment for an
	# earlier one); ERPNext refuses a delivery date before the PO date.
	delivery = str(max(paid_on, po_date))
	order = {
		"doctype": "Sales Order",
		"company": COMPANY,
		"customer": customer,
		"currency": "INR",
		"transaction_date": str(paid_on),
		"delivery_date": delivery,
		"po_no": row.key,
		"po_date": str(po_date),
		"ignore_pricing_rule": 1,  # the rate is Core's price; no tboindia discount may change it
		"taxes_and_charges": template,
		"taxes": inclusive_taxes(template, taxes, item_tax),
		"items": [
			{
				"item_code": item or item_code(row.product),
				"qty": 1,
				"rate": rate,
				"description": f"{product} · {plan.plan_name} · {period}",
				"delivery_date": delivery,
				"item_tax_template": item_tax["name"],
				# as ERPNext stores it from the template; sent too, so an Item Tax Template that tboindia's
				# item or item group lists can't change the rates checked above
				"item_tax_rate": json.dumps(item_tax["rates"]),
			}
		],
		"terms": remark(row),
	}
	if address:
		order["customer_address"] = address
	return order
