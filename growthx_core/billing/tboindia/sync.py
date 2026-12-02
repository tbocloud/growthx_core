"""Record each completed payment as a Sales Order in tboindia (TBO's ERP).

A payment only adds a row to the GX tboindia Sales Order queue, inside its own transaction; no call to
tboindia happens there. A background job sends the order afterwards, so tboindia being down or slow never
touches a customer's payment.
"""

import frappe
from frappe.utils import cint

from growthx_core.billing import billing_details
from growthx_core.billing.tboindia import customers, orders
from growthx_core.billing.tboindia.client import Client, TboindiaError
from growthx_core.partners import commissions

SETTINGS = "GX Billing Settings"
DOCTYPE = "GX tboindia Sales Order"
ALERT = "GrowthX: tboindia sales order failed"
MODES = ("off", "dry_run", "on")
MAX_ATTEMPTS = 10
BATCH = 50  # rows per hourly run
LIMIT = 50
MAX_ERROR = 500
# Errors a person must fix in tboindia (or Core); the row fails at once and alerts.
NEEDS_A_PERSON = ("ambiguous_customer", "item_missing", "tax_mismatch")
ROW_FIELDS = [
	"name",
	"status",
	"attempts",
	"account",
	"plan",
	"product",
	"paid_on",
	"gateway",
	"reference",
	"sales_invoice",
	"key",
]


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
	"""Send the row's Sales Order to tboindia: find or create the customer, insert the order, submit it and
	close it, then mark the row `done`. In a dry run only read, and store the order on the row (`dry_run`).

	The row stays locked until the caller commits, so two workers (the after-commit job and the hourly
	retry) never both send it: the second one waits, then finds it `done`. Safe to repeat after a partial
	success: an order already carrying the row's key as its PO number is finished, never made again.
	A failure is recorded on the row (see _failed) and not raised; only a deadlock or lock timeout is (the
	database undid the transaction, lock included: the row is left as it was, for the next run)."""
	row = frappe.db.get_value(DOCTYPE, row_name, ROW_FIELDS, as_dict=True, for_update=True)
	if not row or row.status == "done":
		return
	current = mode()
	if current == "off" or (current == "dry_run" and row.status == "dry_run"):
		return
	progress = {}
	try:
		with Client.from_config() as client:
			_send(client, row, current == "dry_run", progress)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception as e:
		_failed(row, e, progress)


def _send(client, row, dry_run: bool, progress: dict) -> None:
	existing = _existing_order(client, row.key)
	if existing:
		_finish(client, row, existing, dry_run)
		return
	item = _item(client, orders.item_code(row.product))
	account = frappe.get_doc("GX Account", row.account)
	customer, _created = customers.resolve_customer(client, account, dry_run)
	progress["tboindia_customer"] = customer
	address, state = _order_address(client, customer, account)
	template = orders.template_for(state)
	taxes = client.get("Sales Taxes and Charges Template", template).get("taxes")
	doc = orders.build_order(row, customer, _invoice(row.sales_invoice), state, taxes, address, item)
	payload = frappe.as_json(doc)
	if dry_run:
		_set(row.name, status="dry_run", payload=payload, tboindia_customer=customer)
		return
	name = client.insert(doc)["name"]
	progress["tboindia_sales_order"] = name
	client.submit("Sales Order", name)
	client.close_sales_order(name)
	_set(row.name, status="done", payload=payload, tboindia_customer=customer, tboindia_sales_order=name)


def _existing_order(client, key: str):
	"""tboindia's Sales Order with this PO number, if any (a cancelled one only if that's all there is:
	someone in tboindia cancelled it on purpose, so it's never made again)."""
	rows = client.find(
		"Sales Order", [["po_no", "=", key]], ["name", "docstatus", "status", "customer"], limit=LIMIT
	)
	live = [r for r in rows if r.get("docstatus") != 2]
	return (live or rows or [None])[0]


def _finish(client, row, so, dry_run: bool) -> None:
	"""A retry after a partial success: submit and close the order already there."""
	steps = []
	if so.get("docstatus") == 0:
		steps.append("submit")
	if so.get("docstatus") in (0, 1) and so.get("status") != "Closed":
		steps.append("close")
	if dry_run:
		payload = frappe.as_json({"existing_sales_order": so["name"], "would": steps})
		_set(row.name, status="dry_run", payload=payload, tboindia_customer=so.get("customer"))
		return
	if "submit" in steps:
		client.submit("Sales Order", so["name"])
	if "close" in steps:
		client.close_sales_order(so["name"])
	_set(row.name, status="done", tboindia_customer=so.get("customer"), tboindia_sales_order=so["name"])


def _item(client, code: str) -> str:
	rows = client.find("Item", [["item_code", "=", code]], ["name", "disabled"], limit=1)
	if not rows or rows[0].get("disabled"):
		raise TboindiaError(
			"item_missing", f"{code} isn't in tboindia" if not rows else f"{code} is disabled"
		)
	return rows[0]["name"]


def _order_address(client, customer: str | None, account):
	"""(address name, state) the order is for: the customer's primary address in tboindia, else the one
	it has, as ERPNext picks it. For a customer a dry run would create, the state Core holds."""
	if not customer:
		details = billing_details.get(account)
		if not details.get("complete"):
			return None, None
		return None, details["address"]["state"]
	rows = client.find(
		"Address",
		[["Dynamic Link", "link_doctype", "=", "Customer"], ["Dynamic Link", "link_name", "=", customer]],
		["name", "state", "is_primary_address", "disabled"],
		limit=LIMIT,
	)
	rows = [r for r in rows if not r.get("disabled")]
	if not rows:
		return None, None
	address = next((r for r in rows if r.get("is_primary_address")), rows[0])
	return address["name"], address.get("state")


def _invoice(sales_invoice: str | None):
	if not sales_invoice:
		return None
	return frappe.db.get_value(
		"Sales Invoice", sales_invoice, ["name", "posting_date", "grand_total"], as_dict=True
	)


def _set(row_name: str, **values) -> None:
	frappe.db.set_value(DOCTYPE, row_name, values)


def _failed(row, error: Exception, progress: dict) -> None:
	"""Count the attempt and keep the error. `failed`, with the alert, at MAX_ATTEMPTS, or at once when a
	person must act (still retried hourly, in case they did); else it stays `pending` for the next run."""
	if isinstance(error, TboindiaError):
		kind, message, trace = error.kind, error.message, ""
	else:
		kind, message, trace = type(error).__name__, str(error), "\n" + frappe.get_traceback()
	last_error = (f"{kind}: {message}" if message else kind)[:MAX_ERROR]
	attempts = cint(row.attempts) + 1
	alert = attempts >= MAX_ATTEMPTS or kind in NEEDS_A_PERSON
	values = {"attempts": attempts, "last_error": last_error, "status": "failed" if alert else "pending"}
	values.update({k: v for k, v in progress.items() if v})
	_set(row.name, **values)
	if alert:
		frappe.log_error(
			title=ALERT,
			message=f"{row.name} ({row.key}, account {row.account}), attempt {attempts}: {last_error}{trace}",
			reference_doctype=DOCTYPE,
			reference_name=row.name,
		)


def retry_pending() -> None:
	"""Scheduler (hourly): send the rows still to do, oldest first, BATCH a run. Each row is its own
	transaction, committed before the next, and the first statement of each is the row's lock (see process).
	Rows that reached MAX_ATTEMPTS are left for a person. Once the switch is on, rows a dry run kept are
	sent too."""
	current = mode()
	if current == "off":
		return
	statuses = ["pending", "failed"] + (["dry_run"] if current == "on" else [])
	names = frappe.get_all(
		DOCTYPE,
		filters={"status": ("in", statuses), "attempts": ("<", MAX_ATTEMPTS)},
		order_by="creation asc",
		limit=BATCH,
		pluck="name",
	)
	frappe.db.commit()
	for name in names:
		try:
			process(name)
			frappe.db.commit()
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			frappe.db.rollback()  # another worker holds the row; it's done there, or next hour
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title=ALERT, message=f"{name}: the hourly retry failed\n{frappe.get_traceback()}"
			)
