"""Support tickets: the rules shared by the customer endpoints (api/v1/support.py) and the admin
ones (api/v1/admin_support.py). Messages are plain text; the email layout escapes them and the web
portal renders them as text.

Status flow: open -> pending_customer (staff replied) -> open (customer replied) -> resolved ->
closed. A customer reply reopens a resolved ticket; a closed ticket takes no more messages.
"""

import functools

import frappe
from frappe.utils import now_datetime

from growthx_core import brands
from growthx_core.api.v1._core import ApiError
from growthx_core.emails import formats, layout
from growthx_core.emails import support as support_emails

SUPPORT_EMAIL = "support@tbogrowthx.com"
CATEGORIES = ("billing", "technical", "site", "other")
PRIORITIES = ("low", "normal", "high", "urgent")
CUSTOMER_PRIORITIES = ("low", "normal", "high")  # urgent is the team's call
STATUSES = ("open", "pending_customer", "resolved", "closed")
SUBJECT_MAX = 140
BODY_MAX = 5000
# The support ticket a customer's request to close their account opens (customer.delete_account, one open per
# account); the team's closing (billing/closing.py) adds a note to it.
DELETION_TICKET_SUBJECT = "Close my account"

# status -> statuses the team may move it to
TRANSITIONS = {
	"open": ("pending_customer", "resolved", "closed"),
	"pending_customer": ("open", "resolved", "closed"),
	"resolved": ("open", "pending_customer", "closed"),
	"closed": ("open",),
}


def support_inbox(brand: str = "growthx") -> str:
	"""Where the brand's support email goes. growthx never reads the brand settings (brands.settings uses
	the same conf/constant for growthx, so neither calls the other)."""
	if brand == "tbo":
		return brands.settings("tbo").support_email
	return frappe.conf.get("growthx_support_email") or SUPPORT_EMAIL


def one_line(value) -> str:
	"""Collapse line breaks and runs of whitespace: text in an email header must not span lines."""
	return " ".join((value or "").split())


def open_closure_ticket(account_name: str) -> str | None:
	"""The account's open "Close my account" ticket (customer.delete_account opens it), if there is one."""
	return frappe.db.get_value(
		"GX Support Ticket",
		{
			"account": account_name,
			"category": "billing",
			"subject": DELETION_TICKET_SUBJECT,
			"status": ("in", ("open", "pending_customer")),
		},
	)


def locked(ticket_id: str):
	"""The ticket, locked for this request's changes."""
	return frappe.get_doc("GX Support Ticket", ticket_id, for_update=True)


def _add_message(ticket, body: str, author: str, *, staff: bool, internal: bool = False):
	now = now_datetime()
	message = frappe.get_doc(
		{
			"doctype": "GX Ticket Message",
			"ticket": ticket.name,
			"author": author,
			"author_name": frappe.db.get_value("User", author, "full_name") or author,
			"is_staff": 1 if staff else 0,
			"is_internal": 1 if internal else 0,
			"body": body,
		}
	).insert(ignore_permissions=True)
	ticket.last_activity_at = now
	return message, now


def create_ticket(
	*, account, user, subject, body, category, priority, tenant=None, ip_address=None, account_closure=False
):
	"""account_closure: Core opens the ticket for the customer when they ask to close their account
	(api/v1/customer.py, accounts are closed by the team); the team's alert then says so."""
	ticket = frappe.get_doc(
		{
			"doctype": "GX Support Ticket",
			"subject": subject,
			"category": category,
			"priority": priority,
			"status": "open",
			"account": account,
			"customer_user": user,
			"tenant": tenant,
			"ip_address": ip_address,
		}
	)
	ticket.insert(ignore_permissions=True)
	message, _ = _add_message(ticket, body, user, staff=False)
	ticket.save(ignore_permissions=True)
	email_new_ticket(ticket, message, account_closure=account_closure)
	return ticket


def customer_reply(ticket, body: str, user: str):
	"""A customer's message. Reopens a resolved ticket and moves a pending one back to open."""
	if ticket.status == "closed":
		raise ApiError(409, "ticket_closed", "This ticket is closed. Please open a new one.")
	message, _ = _add_message(ticket, body, user, staff=False)
	ticket.status = "open"
	ticket.resolved_at = None
	ticket.save(ignore_permissions=True)
	email_customer_reply(ticket, message)
	return message


def staff_reply(ticket, body: str, user: str):
	"""A reply the customer sees. Sets the ticket to pending_customer and records the first response."""
	if ticket.status == "closed":
		raise ApiError(409, "ticket_closed", "This ticket is closed. Reopen it first.")
	message, now = _add_message(ticket, body, user, staff=True)
	if not ticket.first_response_at:
		ticket.first_response_at = now
	if not ticket.assigned_to:
		ticket.assigned_to = user
	ticket.status = "pending_customer"
	ticket.resolved_at = None
	ticket.save(ignore_permissions=True)
	email_staff_reply(ticket, message)
	return message


def internal_note(ticket, body: str, user: str):
	"""A note only the team sees. Changes nothing but the activity time; never emailed."""
	message, _ = _add_message(ticket, body, user, staff=True, internal=True)
	ticket.save(ignore_permissions=True)
	return message


def customer_close(ticket):
	if ticket.status == "closed":
		raise ApiError(409, "invalid_transition", "This ticket is already closed.")
	_set_status(ticket, "closed")
	ticket.save(ignore_permissions=True)


def set_status(ticket, status: str):
	"""Move to `status` if the flow allows it (the same status is a no-op)."""
	if status == ticket.status:
		return
	if status not in TRANSITIONS[ticket.status]:
		raise ApiError(409, "invalid_transition", f"A {ticket.status} ticket can't be moved to {status}.")
	_set_status(ticket, status)


def _set_status(ticket, status: str):
	now = now_datetime()
	ticket.status = status
	if status == "resolved":
		ticket.resolved_at = now
	elif status == "closed":
		ticket.closed_at = now
		ticket.resolved_at = ticket.resolved_at or now
	else:
		ticket.resolved_at = None
		ticket.closed_at = None
	ticket.last_activity_at = now


def staff_users() -> list[dict]:
	"""Enabled users who hold the GrowthX Admin role: who a ticket can be assigned to."""
	names = frappe.get_all(
		"Has Role", filters={"role": "GrowthX Admin", "parenttype": "User"}, pluck="parent"
	)
	if not names:
		return []
	rows = frappe.get_all(
		"User",
		filters={"name": ("in", names), "enabled": 1},
		fields=["name", "full_name"],
		order_by="full_name asc",
	)
	return [{"id": r.name, "name": r.full_name or r.name} for r in rows]


def is_staff_user(user: str) -> bool:
	return any(u["id"] == user for u in staff_users())


# ---------------------------------------------------------------- emails
# The copy deck's emails (the builders in emails/support.py), sent in the layout. Each is best effort: the
# ticket and message are saved either way, and a failure, building or sending, goes to the Error Log. Text
# from people goes in as typed (the layout escapes it); the subject is on one line. Nothing secret is ever
# sent: only the ticket id, subject, message text and a link to the portal or the admin.
# The team's alerts (new ticket, customer reply) are in the GrowthX frame and go to the support inbox of the
# account's brand, replies to the customer; their links stay on the GrowthX admin, which only staff use. The
# customer's email (staff reply) is the brand's: sender, wording and link. It passes no reply_to.


def _best_effort(send):
	"""An email about a ticket, which never stops the ticket's change: a failure goes to the Error Log."""

	@functools.wraps(send)
	def wrapper(ticket, *args, **kwargs):
		try:
			send(ticket, *args, **kwargs)
		except Exception:
			frappe.log_error(title=f"GrowthX: could not email support ticket {ticket.name}")

	return wrapper


def _send(ticket, brand: str, email, recipients: list[str], *, reply_to) -> None:
	layout.send(
		brand,
		email,
		recipients,
		reply_to=reply_to,
		reference_doctype="GX Support Ticket",
		reference_name=ticket.name,
	)


def _brand(ticket) -> str:
	return brands.account_brand(ticket.account)


@_best_effort
def email_new_ticket(ticket, message, *, account_closure: bool = False):
	"""support-new-ticket. account_closure: Core opened the ticket because the customer asked to close the account."""
	email = frappe.db.get_value("User", ticket.customer_user, "email")
	_send(
		ticket,
		"growthx",
		support_emails.support_new_ticket(
			"growthx",
			ticket_id=ticket.name,
			ticket_subject=one_line(ticket.subject),
			account_name=frappe.db.get_value("GX Account", ticket.account, "account_name") or ticket.account,
			customer_email=email,
			category=support_emails.category_label(ticket.category),
			priority=support_emails.priority_label(ticket.priority),
			message_text=message.body,
			account_closure=account_closure,
		),
		[support_inbox(_brand(ticket))],
		reply_to=email,
	)


@_best_effort
def email_staff_reply(ticket, message):
	"""support-staff-reply, to the customer in the account's brand. Replies by email never reach the ticket: it
	asks for replies in the portal and passes no reply_to (Frappe then uses the From address, never the
	support inbox)."""
	email = frappe.db.get_value("User", ticket.customer_user, "email")
	if not email:
		return
	brand = _brand(ticket)
	account_name = frappe.db.get_value("GX Account", ticket.account, "account_name")
	_send(
		ticket,
		brand,
		support_emails.support_staff_reply(
			brand,
			name=formats.greeting_name(email, account_name),
			staff_name=message.author_name,
			ticket_id=ticket.name,
			ticket_subject=one_line(ticket.subject),
			message_text=message.body,
		),
		[email],
		reply_to=None,
	)


@_best_effort
def email_customer_reply(ticket, message):
	"""support-customer-reply, to the assigned admin, else the support inbox of the account's brand."""
	assignee_email = ticket.assigned_to and frappe.db.get_value("User", ticket.assigned_to, "email")
	_send(
		ticket,
		"growthx",
		support_emails.support_customer_reply(
			"growthx",
			customer_name=message.author_name,
			ticket_id=ticket.name,
			ticket_subject=one_line(ticket.subject),
			message_text=message.body,
		),
		[assignee_email or support_inbox(_brand(ticket))],
		reply_to=frappe.db.get_value("User", ticket.customer_user, "email"),
	)
