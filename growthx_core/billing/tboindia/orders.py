"""The tboindia Sales Order for one queued GrowthX payment (spec section 6, step 3).

The order only records the sale: Core's GST invoice is the legal one, and the order is closed once submitted.
Its totals must equal that invoice to the paisa. Core prices include GST, and Core's ERPNext backs the net
amount and GST out of the price (tax rows "included in print rate"); for many prices it then moves a paisa
into or out of the grand total (₹10 in-state: ₹8.47 + ₹0.76 + ₹0.76, grand total ₹10.00). No net rate with
GST added on top gives that, so the order's line carries the GST-inclusive price and tboindia's own GST
template rows, marked included in the print rate, with tboindia's Item Tax Template for the GST rate on the
line (as Core's invoice has Core's): tboindia's ERPNext then makes the same computation as Core's did.
ERPNext can still charge another Item Tax Template (one tboindia's item or item group lists), so the totals
tboindia computed are checked before an order is submitted (sync._check_totals, expected_totals).

An export payment (Core's invoice is an export of services, without GST: a client outside India) makes an order
with no tax rows and no Item Tax Template, its line at Core's total, place of supply 96-Other Countries (which
tboindia's India Compliance allows only for an Overseas address) and is_export_with_gst off.
"""

import frappe
from frappe.utils import flt, getdate

from growthx_core.billing.tboindia.client import TboindiaError

COMPANY = "TBO TEAM BACK OFFICE INTERNATIONAL LLP"
COMPANY_STATE = "Kerala"
COMPANY_STATE_CODE = "32"  # Kerala's GST state code, a GSTIN's first two digits
IN_STATE = "Output GST In-state - TBO"
OUT_STATE = "Output GST Out-state - TBO"
# Core's invoices name the same split by tax category (growthx_core.setup.gst).
TAX_CATEGORIES = {IN_STATE: "In-State", OUT_STATE: "Out-State"}
PERIODS = {"one_time": "Lifetime", "month": "Monthly", "year": "Yearly"}
REMARK = (
	"GrowthX payment {gateway} {reference}; GST invoice {invoice} issued by GrowthX Core. "
	"Record only: do not invoice."
)
TAX_FIELDS = ("charge_type", "account_head", "description", "rate", "cost_center")
EXPORT_PLACE_OF_SUPPLY = "96-Other Countries"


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


def gross(row, invoice) -> float:
	"""The order's price, GST included: Core's invoice total, else the plan's price when it was paid."""
	return flt(invoice["grand_total"] if invoice else row.gross_amount, 2)


def expected_totals(gross_price, rates) -> dict:
	"""What ERPNext computes for one line at `gross_price` (GST included) with inclusive tax rows charged at
	`rates` (taxes_and_totals): the net amount backed out, each row's tax on it rounded to the paisa, and
	the paisa or two left over put into the grand total (adjust_grand_total_for_inclusive_tax)."""
	net = gross_price / (1 + sum(rates) / 100)
	net_total = flt(net, 2)
	last_total = flt(net_total + sum(flt(rate / 100 * net, 2) for rate in rates), 2)
	diff = flt(gross_price - last_total, 2)
	diff = diff if abs(diff) <= 0.05 else 0
	grand_total = flt(last_total + diff, 2)
	return {"grand_total": grand_total, "total_taxes_and_charges": flt(grand_total - net_total - diff, 2)}


def build_order(
	row, customer, invoice, template, taxes, item_tax, address=None, item=None, export=False
) -> dict:
	"""The Sales Order for `Client.insert`.

	row: the GX tboindia Sales Order row (gross_amount: the price without an invoice); customer: tboindia's Customer (None in a dry run that would create
	it); invoice: Core's Sales Invoice (grand_total, posting_date) or None; template: tboindia's GST template
	for the order's address (template_for) and taxes: its rows; item_tax: tboindia's Item Tax Template for
	the GST rate ({"name", "rate", "rates": {account: rate}}); address: the address in tboindia;
	item: tboindia's Item name (default `GX-<PRODUCT>`); export: an export payment (template, taxes and item_tax
	are then not used)."""
	plan = frappe.db.get_value("GX Plan", row.plan, ["plan_name", "billing_interval"], as_dict=True)
	product = frappe.db.get_value("GX Product", row.product, "product_name") or row.product
	period = PERIODS.get(plan.billing_interval, plan.billing_interval)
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
		"taxes": [] if export else inclusive_taxes(template, taxes, item_tax),
		"items": [
			{
				"item_code": item or item_code(row.product),
				"qty": 1,
				"rate": gross(row, invoice),
				"description": f"{product} · {plan.plan_name} · {period}",
				"delivery_date": delivery,
				# ERPNext keeps it unless tboindia's item or item group lists others (then it charges one of
				# those, whatever is sent): the totals are checked before submitting
				"item_tax_template": None if export else item_tax["name"],
			}
		],
		"terms": remark(row),
	}
	if export:
		del order["taxes_and_charges"], order["items"][0]["item_tax_template"]
		order.update(place_of_supply=EXPORT_PLACE_OF_SUPPLY, is_export_with_gst=0)
	if address:
		order["customer_address"] = address
	return order
