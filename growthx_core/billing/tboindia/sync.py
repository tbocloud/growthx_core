"""Record each completed payment as a Sales Order in tboindia (TBO's ERP).

A payment only adds a row to the GX tboindia Sales Order queue, inside its own transaction; no call to
tboindia happens there. A background job sends the order afterwards, so tboindia being down or slow never
touches a customer's payment.
"""

import frappe

from growthx_core.partners import commissions

SETTINGS = "GX Billing Settings"
DOCTYPE = "GX tboindia Sales Order"
ALERT = "GrowthX: tboindia sales order failed"
MODES = ("off", "dry_run", "on")


def mode() -> str:
	"""`off`, `dry_run` or `on` (anything else reads as off)."""
	value = frappe.db.get_single_value(SETTINGS, "tboindia_sales_orders", cache=False)
	return value if value in MODES else "off"


def queue_payment(
	account,
	sub_name: str,
	plan,
	reference: str,
	paid_on,
	gateway: str,
	amount,
	sales_invoice: str | None,
) -> str | None:
	"""Add the queue row for a payment and ask for the background job to run once the payment commits.
	Returns the row name (the existing one when the payment was queued before), or None when the switch is off."""
	if mode() == "off":
		return None
	if amount is None:
		amount = commissions.to_rupees(commissions.plan_gross_paise(plan))
	if sales_invoice:
		existing = frappe.db.get_value(DOCTYPE, {"key": sales_invoice})
		if existing:
			return existing
	row = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"account": account.name,
			"subscription": sub_name,
			"plan": plan.name,
			"product": plan.product,
			"amount": amount,
			"paid_on": paid_on,
			"gateway": gateway,
			"reference": reference,
			"sales_invoice": sales_invoice,
			"key": sales_invoice,  # else the row's autoname sets GX-PAY-<name>
			"status": "pending",
		}
	).insert(ignore_permissions=True)
	# Our own after-commit callback, so a queue that is down can't turn a committed payment into an error.
	frappe.db.after_commit.add(lambda: _enqueue(row.name))
	return row.name


def _enqueue(row_name: str) -> None:
	try:
		frappe.enqueue("growthx_core.billing.tboindia.sync.process", row_name=row_name, queue="short")
	except Exception:
		# The row stays pending; the hourly retry picks it up.
		frappe.log_error(title=ALERT, message=f"{row_name} not queued\n{frappe.get_traceback()}")


def process(row_name: str) -> None:
	"""Send the row's Sales Order to tboindia. Filled in by a later task."""
