"""The tboindia Sales Order for one queued GrowthX payment (spec section 6, step 3).

The order only records the sale: Core's GST invoice is the legal one, and the order is closed once submitted.
Its totals must equal that invoice to the paisa. Core prices include GST, and Core's ERPNext backs the net
amount and GST out of the price (tax rows "included in print rate"); for many prices it then moves a paisa
into or out of the grand total (₹10 in-state: ₹8.47 + ₹0.76 + ₹0.76, grand total ₹10.00). No net rate with
GST added on top gives that, so the order's line carries the GST-inclusive price and tboindia's own GST
template rows, marked included in the print rate: tboindia's ERPNext then makes the same computation as
Core's did.
"""

import frappe
from frappe.utils import flt, getdate

from growthx_core.billing.tboindia.client import TboindiaError
from growthx_core.partners import commissions

COMPANY = "TBO TEAM BACK OFFICE INTERNATIONAL LLP"
COMPANY_STATE = "Kerala"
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


def template_for(place_state: str | None) -> str:
	"""In-state GST when the order's address is in the company's state, or there's no address."""
	if not place_state or place_state.strip().casefold() == COMPANY_STATE.casefold():
		return IN_STATE
	return OUT_STATE


def remark(row) -> str:
	return REMARK.format(gateway=row.gateway, reference=row.reference, invoice=row.sales_invoice or "none")


def inclusive_taxes(template: str, rows: list, gst_rate) -> list[dict]:
	"""The template's tax rows with GST inside the line's rate. They must charge the plan's GST rate on the
	net total, or the order wouldn't match Core's invoice (`tax_mismatch`, for a person to fix)."""
	rows = sorted(rows or [], key=lambda t: t.get("idx") or 0)
	total = sum(flt(t.get("rate")) for t in rows)
	if (
		not rows
		or any(t.get("charge_type") != "On Net Total" for t in rows)
		or flt(total, 3) != flt(gst_rate, 3)
	):
		raise TboindiaError(
			"tax_mismatch", f"{template} doesn't charge {flt(gst_rate)}% GST on the net total ({total}%)"
		)
	return [
		{**{f: t[f] for f in TAX_FIELDS if t.get(f) not in (None, "")}, "included_in_print_rate": 1}
		for t in rows
	]


def build_order(row, customer, invoice, place_state, taxes, address=None, item=None) -> dict:
	"""The Sales Order for `Client.insert`.

	row: the GX tboindia Sales Order row; customer: tboindia's Customer (None in a dry run that would create
	it); invoice: Core's Sales Invoice (grand_total, posting_date) or None; place_state: the state of the
	address the order is for; taxes: the rows of tboindia's template for that state; address: that address
	in tboindia; item: tboindia's Item name (default `GX-<PRODUCT>`)."""
	plan = frappe.db.get_value(
		"GX Plan",
		row.plan,
		["plan_name", "billing_interval", "price", "gst_included", "gst_rate"],
		as_dict=True,
	)
	product = frappe.db.get_value("GX Product", row.product, "product_name") or row.product
	period = PERIODS.get(plan.billing_interval, plan.billing_interval)
	template = template_for(place_state)
	if invoice:
		rate = flt(invoice["grand_total"], 2)
	else:
		rate = commissions.to_rupees(commissions.plan_gross_paise(plan))
	paid_on = str(getdate(row.paid_on))
	order = {
		"doctype": "Sales Order",
		"company": COMPANY,
		"customer": customer,
		"transaction_date": paid_on,
		"delivery_date": paid_on,
		"po_no": row.key,
		"po_date": str(getdate(invoice["posting_date"])) if invoice else paid_on,
		"ignore_pricing_rule": 1,  # the rate is Core's price; no tboindia discount may change it
		"taxes_and_charges": template,
		"taxes": inclusive_taxes(template, taxes, plan.gst_rate),
		"items": [
			{
				"item_code": item or item_code(row.product),
				"qty": 1,
				"rate": rate,
				"description": f"{product} · {plan.plan_name} · {period}",
			}
		],
		"terms": remark(row),
	}
	if address:
		order["customer_address"] = address
	return order
