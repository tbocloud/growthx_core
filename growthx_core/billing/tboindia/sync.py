"""Record each completed payment as a Sales Order in tboindia (TBO's ERP).

A payment only adds a row to the GX tboindia Sales Order queue, inside its own transaction; no call to
tboindia happens there. A background job sends the order afterwards, so tboindia being down or slow never
touches a customer's payment.
"""

import hashlib
import json
from contextlib import contextmanager
from time import monotonic

import frappe
from frappe.utils import cint, flt
from rq.timeouts import BaseTimeoutException

from growthx_core.billing import billing_details, tax_invoice
from growthx_core.billing.tboindia import customers, orders
from growthx_core.billing.tboindia.client import Client, TboindiaError
from growthx_core.partners import commissions

SETTINGS = "GX Billing Settings"
DOCTYPE = "GX tboindia Sales Order"
ALERT = "GrowthX: tboindia sales order failed"
MODES = ("off", "dry_run", "on")
MAX_ATTEMPTS = 10
BATCH = 50  # rows per hourly run
# Hourly jobs run on the default queue, killed after 300 s: no new row is started after this many seconds.
BUDGET_SECONDS = 200
LIMIT = 50
MAX_ERROR = 500
# Errors a person must look at; the row fails at once and alerts (still retried hourly, alerted again only if
# the error changes). `refused` is any 4xx from tboindia (a validation, a permission, a credit limit), and
# `not_configured` a missing or bad growthx_tboindia_sync: neither goes away by waiting.
# `customer_country_mismatch`: the sale (an export or not) is on the other side of India's border than its
# tboindia customer's address (a matched customer, not ours and never written to, or ours while Core's billing
# details are incomplete), or than Core's billing details, which crossed it since the payment (a new customer, or
# ours). Found before anything is written to tboindia.
NEEDS_A_PERSON = (
	"ambiguous_customer",
	"item_missing",
	"tax_mismatch",
	"refused",
	"not_configured",
	"customer_country_mismatch",
)
# How long a worker waits for another one sending an order for the same account (see _account_lock).
LOCK_WAIT_SECONDS = 30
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
	"gross_amount",
	"gst_rate",
	"export",
	"last_error",
]
# Raised, never recorded on the row: the database undid the transaction, the row's lock included.
NOT_RECORDED = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)


def mode() -> str:
	"""`off`, `dry_run` or `on` (anything else reads as off). Off too while the setting can't be read: between
	a deploy and its Migrate, the field doesn't exist yet (and a payment mustn't log an alert for that)."""
	try:
		value = frappe.db.get_single_value(SETTINGS, "tboindia_sales_orders", cache=False)
	except frappe.ValidationError:  # "Field … does not exist": anything else is raised as before
		return "off"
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
	gross_amount = commissions.to_rupees(commissions.plan_gross_paise(plan))
	if amount is None:
		amount = gross_amount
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
			# the price and GST rate as they were, for an order without an invoice
			"gross_amount": gross_amount,
			"gst_rate": plan.gst_rate,
			"export": _sold_as_export(account, sales_invoice),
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


def _sold_as_export(account, sales_invoice: str | None) -> int:
	"""1 for an export payment (no GST), as decided when it was paid: Core's invoice is an export of services;
	without an invoice, the account is billed outside India (as its commission, partners.commissions)."""
	if sales_invoice:
		invoice = frappe.db.get_value(
			"Sales Invoice", sales_invoice, ["gst_category", "place_of_supply"], as_dict=True
		)
		return int(bool(invoice) and tax_invoice.is_export(invoice))
	return int(billing_details.is_export(account.customer))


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
	retry) never both send it: the second one waits for the lock, and finds it `done` if it gets the lock
	within innodb_lock_wait_timeout; otherwise its job fails with a lock timeout and leaves the row to the
	next run. Two rows of one account are sent one at a time (see _account_lock). Safe to repeat after a
	partial success: an order already carrying the row's key as its PO number is finished, never made again.
	A failure is recorded on the row (see _failed) and not raised, except NOT_RECORDED: a deadlock or lock
	timeout (the database undid the transaction, lock included), which leaves the row as it was for the
	next run. The job's own timeout is recorded and committed, then raised: a row that always times out
	still reaches MAX_ATTEMPTS and the alert."""
	row = frappe.db.get_value(DOCTYPE, row_name, ROW_FIELDS, as_dict=True, for_update=True)
	if not row or row.status == "done":
		return
	current = mode()
	if current == "off" or (current == "dry_run" and row.status == "dry_run"):
		return
	dry_run = current == "dry_run"
	progress = {}
	sent = False  # once _send returns, the row already says what happened (done, dry_run)
	try:
		with Client.from_config() as client:
			_send(client, row, dry_run, progress)
			sent = True
	except NOT_RECORDED:
		raise
	except _Busy:
		pass  # another worker is sending this account's order: left pending, no attempt used
	except BaseTimeoutException as e:
		try:
			if not sent:
				_failed(row, e, progress, dry_run)
			frappe.db.commit()
		except Exception:
			pass  # the connection may have been mid-query: the row is left as it was
		raise
	except Exception as e:
		if not sent:  # else only closing the HTTP session failed
			_failed(row, e, progress, dry_run)


def _send(client, row, dry_run: bool, progress: dict) -> None:
	existing = _existing_order(client, row.key)
	if existing:
		_finish(client, row, existing, dry_run, progress)
		return
	# What a person must fix in tboindia is checked before anything is written there.
	item = _item(client, orders.item_code(row.product))
	invoice = _invoice(row.sales_invoice)
	export = _export(row, invoice)
	item_tax = None if export else _item_tax(client, _gst_rate(row, invoice))
	account = frappe.get_doc("GX Account", row.account)
	with _account_lock(row.account):
		# [1]: created; not needed
		customer = customers.resolve_customer(client, account, dry_run, export)[0]
		progress["tboindia_customer"] = customer
		address, state, gstin = _order_address(client, customer, account)
		if export:  # no GST: no template
			template, taxes = None, []
		else:
			template = orders.template_for(state, gstin)
			taxes = client.get("Sales Taxes and Charges Template", template).get("taxes")
		doc = orders.build_order(row, customer, invoice, template, taxes, item_tax, address, item, export)
		payload = frappe.as_json(doc)
		if dry_run:
			_set(row.name, status="dry_run", payload=payload, tboindia_customer=customer, last_error=None)
			return
		draft = client.insert(doc)
		name = draft["name"]
		progress["tboindia_sales_order"] = name
		_check_totals(draft, row, invoice, item_tax, export)
		client.submit("Sales Order", name)
		client.close_sales_order(name)
		_set(
			row.name,
			status="done",
			payload=payload,
			tboindia_customer=customer,
			tboindia_sales_order=name,
			last_error=None,
		)


def _lock_name(account: str) -> str:
	"""The account's lock. Named locks are server-wide and core-test shares production's database server,
	so the site's database is part of the name; MariaDB allows 64 characters."""
	name = f"gx_tboindia_{frappe.conf.db_name}_{account}"
	if len(name) > 64:
		name = "gx_tboindia_" + hashlib.sha1(name.encode()).hexdigest()
	return name


class _Busy(Exception):
	"""Another worker holds the account's lock."""


@contextmanager
def _account_lock(account: str):
	"""One worker at a time per account, from finding or creating its tboindia customer to the order: two
	rows of one account sent at once (the after-commit job and the hourly retry run on different queues)
	would otherwise both find no customer and both create one. A MariaDB named lock, not a lock on the
	account's rows: it holds no row, so a payment queueing a row for the account never waits on tboindia.
	Not had within LOCK_WAIT_SECONDS: _Busy (the row is left for the next run)."""
	name = _lock_name(account)
	if frappe.db.sql("select get_lock(%s, %s)", (name, LOCK_WAIT_SECONDS))[0][0] != 1:
		raise _Busy(account)
	try:
		yield
	finally:
		try:
			frappe.db.sql("select release_lock(%s)", (name,))
		except Exception:
			pass  # a broken connection (a job timeout mid-statement): the server frees the lock with it


def _existing_order(client, key: str):
	"""tboindia's Sales Order with this PO number, if any (a cancelled one only if that's all there is:
	someone in tboindia cancelled it on purpose, so it's never made again). An insert whose response was
	lost is found here on the next run; and tboindia's Selling Settings has allow_against_multiple_purchase_orders
	off (checked 2 Dec), so ERPNext itself refuses a second order with this PO number for the same customer."""
	rows = client.find(
		"Sales Order", [["po_no", "=", key]], ["name", "docstatus", "status", "customer"], limit=LIMIT
	)
	live = [r for r in rows if r.get("docstatus") != 2]
	return (live or rows or [None])[0]


def _finish(client, row, so, dry_run: bool, progress: dict) -> None:
	"""A retry after a partial success: submit and close the order already there. A draft is submitted, or
	a submitted order closed, only if it charges Core's GST (see _check_totals)."""
	steps = []
	if so.get("docstatus") == 0:
		steps.append("submit")
	if so.get("docstatus") in (0, 1) and so.get("status") != "Closed":
		steps.append("close")
	if dry_run:
		payload = frappe.as_json({"existing_sales_order": so["name"], "would": steps})
		_set(
			row.name, status="dry_run", payload=payload, tboindia_customer=so.get("customer"), last_error=None
		)
		return
	progress.update(tboindia_customer=so.get("customer"), tboindia_sales_order=so["name"])
	if steps:
		invoice = _invoice(row.sales_invoice)
		export = _export(row, invoice)
		item_tax = None if export else _item_tax(client, _gst_rate(row, invoice))
		_check_totals(client.get("Sales Order", so["name"]), row, invoice, item_tax, export)
	if "submit" in steps:
		client.submit("Sales Order", so["name"])
	if "close" in steps:
		client.close_sales_order(so["name"])
	_set(
		row.name,
		status="done",
		tboindia_customer=so.get("customer"),
		tboindia_sales_order=so["name"],
		last_error=None,
	)


def _item(client, code: str) -> str:
	rows = client.find("Item", [["item_code", "=", code]], ["name", "disabled"], limit=1)
	if not rows or rows[0].get("disabled"):
		raise TboindiaError(
			"item_missing", f"{code} isn't in tboindia" if not rows else f"{code} is disabled"
		)
	return rows[0]["name"]


def _item_tax(client, gst_rate) -> dict:
	"""tboindia's Item Tax Template for the GST rate: {"name", "rate", "rates": {account: rate}}."""
	name = orders.item_tax_template(gst_rate)
	rows = client.find("Item Tax Template", [["name", "=", name]], ["name", "disabled"], limit=1)
	if not rows or rows[0].get("disabled"):
		raise TboindiaError(
			"tax_mismatch", f"{name} isn't in tboindia" if not rows else f"{name} is disabled"
		)
	taxes = client.get("Item Tax Template", name).get("taxes") or []
	return {"name": name, "rate": flt(gst_rate), "rates": {t["tax_type"]: flt(t["tax_rate"]) for t in taxes}}


def _gst_rate(row, invoice):
	"""The GST rate Core charged: its invoice's, else the plan's when it was paid."""
	return invoice.gst_rate if invoice else flt(row.gst_rate)


def _export(row, invoice) -> bool:
	"""An export payment, without GST, as the row was queued (see _sold_as_export): never what the client's
	billing details say by the time the order is sent. Core's invoice must agree."""
	export = bool(cint(row.export))
	if invoice and invoice.export != export:
		raise TboindiaError(
			"tax_mismatch",
			f"{invoice.name} is {'an export' if invoice.export else 'invoiced with GST'}, the queued payment"
			f" {'with GST' if invoice.export else 'an export'}",
		)
	return export


def _check_totals(order: dict, row, invoice, item_tax: dict | None, export: bool = False) -> None:
	"""Before an order is submitted (just inserted, or a draft found by its PO number), what tboindia holds
	must charge Core's GST, to the paisa. ERPNext charges another Item Tax Template than the line's when
	tboindia's item or item group lists one, and anyone in tboindia can edit a draft.

	The rate is always Core's (its invoice's, else the plan's when paid), never the draft's. The draft must
	have our In-state or Out-state template, and tax rows that are all "On Net Total" and included in the
	rate; charged at the rates Core's Item Tax Template gives their accounts (else their own), the rows must
	add up to Core's rate. Then the totals: Core's invoice's when the draft has the invoice's GST split,
	else what ERPNext computes for Core's price at those rates (only the CGST+SGST versus IGST split can
	differ then). Anything else is `tax_mismatch`, and the order is left a draft.

	An export payment's draft must have no tax rows and place of supply 96-Other Countries, and Core's total."""
	if export:
		_check_export_totals(order, row, invoice)
		return
	core_rate = _gst_rate(row, invoice)
	template = order.get("taxes_and_charges")
	taxes = order.get("taxes") or []
	rates = [flt(item_tax["rates"].get(t.get("account_head"), t.get("rate"))) for t in taxes]
	if template not in orders.TAX_CATEGORIES:
		problem = f"its GST template is {template!r}"
	elif not taxes or any(
		t.get("charge_type") != "On Net Total" or not cint(t.get("included_in_print_rate")) for t in taxes
	):
		problem = "its tax rows aren't GST included in the rate"
	elif flt(sum(rates), 3) != flt(core_rate, 3):
		problem = f"its tax rows charge {sum(rates):g}% GST, Core {flt(core_rate):g}%"
	else:
		problem = None
	if problem:
		raise TboindiaError("tax_mismatch", f"{order['name']} in tboindia: {problem}. Left as a draft.")
	if invoice and orders.TAX_CATEGORIES[template] == invoice.tax_category:
		expected = {
			"grand_total": flt(invoice.grand_total, 2),
			"total_taxes_and_charges": flt(invoice.total_taxes_and_charges, 2),
		}
	else:
		expected = orders.expected_totals(orders.gross(row, invoice), rates)
	_compare_totals(order, expected)


def _check_export_totals(order: dict, row, invoice) -> None:
	if order.get("taxes"):
		problem = "it has tax rows, and Core's sale is an export without GST"
	elif cint(order.get("is_export_with_gst")):
		problem = "it is an export with GST, and Core's sale is an export without GST"
	elif order.get("place_of_supply") != orders.EXPORT_PLACE_OF_SUPPLY:
		problem = (
			f"its place of supply is {order.get('place_of_supply')!r}, not {orders.EXPORT_PLACE_OF_SUPPLY}"
		)
	else:
		problem = None
	if problem:
		raise TboindiaError("tax_mismatch", f"{order['name']} in tboindia: {problem}. Left as a draft.")
	_compare_totals(order, {"grand_total": orders.gross(row, invoice), "total_taxes_and_charges": 0})


def _compare_totals(order: dict, expected: dict) -> None:
	got = {k: flt(order.get(k), 2) for k in expected}
	if got != expected:
		raise TboindiaError(
			"tax_mismatch",
			f"{order['name']} in tboindia has total {got['grand_total']:g}, GST "
			f"{got['total_taxes_and_charges']:g}; Core's are {expected['grand_total']:g}, "
			f"{expected['total_taxes_and_charges']:g}. Left as a draft.",
		)


def _order_address(client, customer: str | None, account):
	"""(address name, state, GSTIN) the order is for: the customer's primary address in tboindia, else the
	one it has, as ERPNext picks it. For a customer a dry run would create, what Core holds."""
	if not customer:
		details = billing_details.get(account)
		if not details.get("complete"):
			return None, None, None
		return None, details["address"]["state"], details.get("gstin")
	rows = client.find(
		"Address",
		[["Dynamic Link", "link_doctype", "=", "Customer"], ["Dynamic Link", "link_name", "=", customer]],
		["name", "state", "gstin", "is_primary_address", "disabled"],
		limit=LIMIT,
	)
	rows = [r for r in rows if not r.get("disabled")]
	if not rows:
		return None, None, None
	address = next((r for r in rows if r.get("is_primary_address")), rows[0])
	return address["name"], address.get("state"), address.get("gstin")


def _invoice(sales_invoice: str | None):
	"""Core's invoice: its date, grand total, the GST rate it charged (its tax rows at the rates its line's
	Item Tax Template gives them, as ERPNext applies them) and whether it is an export (no GST)."""
	if not sales_invoice:
		return None
	invoice = frappe.db.get_value(
		"Sales Invoice",
		sales_invoice,
		[
			"name",
			"posting_date",
			"grand_total",
			"total_taxes_and_charges",
			"tax_category",
			"gst_category",
			"place_of_supply",
		],
		as_dict=True,
	)
	if not invoice:
		return None
	invoice.export = tax_invoice.is_export(invoice)
	item_rates = json.loads(
		frappe.db.get_value(
			"Sales Invoice Item", {"parent": sales_invoice, "parenttype": "Sales Invoice"}, "item_tax_rate"
		)
		or "{}"
	)
	taxes = frappe.get_all(
		"Sales Taxes and Charges",
		{"parent": sales_invoice, "parenttype": "Sales Invoice", "charge_type": "On Net Total"},
		["account_head", "rate"],
	)
	invoice.gst_rate = sum(flt(item_rates.get(t.account_head, t.rate)) for t in taxes)
	return invoice


def _set(row_name: str, **values) -> None:
	frappe.db.set_value(DOCTYPE, row_name, values)


def _failed(row, error: Exception, progress: dict, dry_run: bool) -> None:
	"""Keep the error and, outside a dry run, count the attempt (a dry run leaves all MAX_ATTEMPTS for when
	the switch is on). The row becomes `failed` at MAX_ATTEMPTS, or at once when a person must act (still
	retried hourly, in case they did); else it stays `pending` for the next run.

	The alert is logged when the row first fails, when a failed row's error changes, and when it reaches
	MAX_ATTEMPTS: a row stuck on one error mustn't keep the payments alarm red for hours."""
	if isinstance(error, TboindiaError):
		kind, message, trace = error.kind, error.message, ""
	elif isinstance(error, BaseTimeoutException):
		kind, message, trace = "job timeout", "", ""
	else:
		kind, message, trace = type(error).__name__, str(error), "\n" + frappe.get_traceback()
	last_error = (f"{kind}: {message}" if message else kind)[:MAX_ERROR]
	attempts = cint(row.attempts) + (0 if dry_run else 1)
	given_up = not dry_run and attempts == MAX_ATTEMPTS
	failed = attempts >= MAX_ATTEMPTS or kind in NEEDS_A_PERSON
	values = {"attempts": attempts, "last_error": last_error, "status": "failed" if failed else "pending"}
	values.update({k: v for k, v in progress.items() if v})
	_set(row.name, **values)
	if failed and (row.status != "failed" or row.last_error != last_error or given_up):
		frappe.log_error(
			title=ALERT,
			message=f"{row.name} ({row.key}, account {row.account}), attempt {attempts}: {last_error}{trace}",
			reference_doctype=DOCTYPE,
			reference_name=row.name,
		)


def retry_pending() -> None:
	"""Scheduler (hourly): send the rows still to do, oldest first, BATCH a run, and none started after
	BUDGET_SECONDS (the rest wait for the next hour). Each row is its own transaction, committed before the
	next, and the first statement of each is the row's lock (see process). Rows that reached MAX_ATTEMPTS
	are left for a person. Once the switch is on, rows a dry run kept are sent too."""
	current = mode()
	if current == "off":
		return
	started = monotonic()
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
		if monotonic() - started > BUDGET_SECONDS:
			break
		try:
			process(name)
			frappe.db.commit()
		except BaseTimeoutException:
			raise  # the job is being killed: stop here
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			frappe.db.rollback()  # another worker holds the row; it's done there, or next hour
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title=ALERT, message=f"{name}: the hourly retry failed\n{frappe.get_traceback()}"
			)
