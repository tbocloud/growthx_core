"""Core's support-ticket and contact-form emails, in the copy deck's words
(docs/superpowers/plans/2026-12-15-email-copy.md): the team's alerts for a new ticket, a customer's reply and a
Contact or Support form message, and the customer's email when the team replies. One builder per catalogue id
returns the layout.Email; the senders (support.py, api/v1/contact.py) gather the values and send it.

The team alerts (support-new-ticket, support-customer-reply, contact-request) are always the GrowthX wording,
sent in the GrowthX frame (spec 6.4), even when a Team Back Office account's alert goes to the Team Back Office
inbox; their links open the GrowthX admin or Core's desk, which only staff use. The staff reply is the
customer's: in the account's brand, with the ticket on the brand's website.

A builder takes the email's own values, already written as the deck writes them: the ticket subject on one line
(support.one_line), the category and priority labels below. Customer text goes in as typed, plain str: the
layout escapes it. message_text is the message as typed too; the builder escapes it and keeps its line breaks.
"""

from frappe.utils import get_url_to_form
from markupsafe import Markup

from growthx_core import brands
from growthx_core.api.v1._core import web_url
from growthx_core.emails.gallery import sample
from growthx_core.emails.layout import Button, Email

# Shared lines (copy deck section 3)
REPLY_PORTAL = (
	"To reply, open the ticket with the button below and sign in. Replies to this email are not added to your"
	" ticket."
)
TEAM_REPLY = "Reply from the admin portal, so your reply is saved on the ticket and emailed to the customer."
SUBJECT_MAX = 200  # characters of a ticket email's subject, as before

# {category} and {priority} (copy deck 1.5), from the ticket's stored values (support.CATEGORIES, PRIORITIES)
_CATEGORIES = {"billing": "Billing", "technical": "Technical", "site": "Site", "other": "Other"}
_PRIORITIES = {"low": "Low", "normal": "Normal", "high": "High", "urgent": "Urgent"}


def category_label(category: str) -> str:
	"""{category}: Billing, Technical, Site, Other."""
	return _CATEGORIES[category]


def priority_label(priority: str) -> str:
	"""{priority}: Low, Normal, High, Urgent."""
	return _PRIORITIES[priority]


def _message(message_text: str) -> Markup:
	"""{message_text}: the message escaped, its line breaks kept."""
	return Markup("<br>").join(message_text.splitlines())


def _ticket_subject(prefix: str, ticket_id: str, ticket_subject: str) -> str:
	return f"{prefix}[{ticket_id}] {ticket_subject}"[:SUBJECT_MAX]


def _admin_button(ticket_id: str) -> Button:
	"""Open in admin: the ticket on the GrowthX admin, for every account's ticket."""
	return Button("Open in admin", web_url(f"/admin/support/{ticket_id}"))


def support_new_ticket(
	brand: str,
	*,
	ticket_id: str,
	ticket_subject: str,
	account_name: str,
	customer_email: str | None,
	category: str,
	priority: str,
	message_text: str,
	account_closure: bool = False,
) -> Email:
	"""support-new-ticket: the team's alert for a ticket a customer opened. account_closure: Core opened it,
	as the "Close my account" ticket, because the customer asked to close their account and accounts are
	closed by the team; the message is then the text the customer was shown, so it is left out."""
	if account_closure:
		intro = (
			f"{account_name} asked to close their account. Accounts are closed by our team, not by the customer,"
			" so Core opened this ticket for the team. Notes for the team are in the ticket's internal note.",
			"The customer was told that our team will contact them.",
		)
	else:
		intro = (f"{account_name} opened a new support ticket.",)
	return Email(
		subject=_ticket_subject("New ticket ", ticket_id, ticket_subject),
		label="NEW TICKET",
		tone="info",
		title=ticket_subject,
		intro=intro,
		details_heading="Ticket",
		details=(
			("Ticket", ticket_id),
			("Subject", ticket_subject),
			("Customer", f"{account_name} ({customer_email})" if customer_email else account_name),
			("Category", category),
			("Priority", priority),
			("Message", None if account_closure else _message(message_text)),
		),
		button=_admin_button(ticket_id),
		closing=(TEAM_REPLY,),
	)


def support_staff_reply(
	brand: str, *, name: str | None, staff_name: str, ticket_id: str, ticket_subject: str, message_text: str
) -> Email:
	"""support-staff-reply: the team's public reply, to the customer, in the account's brand. Replies by email
	never reach the ticket, so it asks for replies in the portal (its sender passes no reply_to)."""
	return Email(
		subject=_ticket_subject("Re: ", ticket_id, ticket_subject),
		label="NEW REPLY",
		tone="info",
		title="We replied to your ticket",
		greeting_name=name,
		intro=(
			f"{staff_name} from {brands.settings(brand).display_name} support replied to your ticket {ticket_id}.",
		),
		details_heading="Your ticket",
		details=(("Ticket", ticket_id), ("Subject", ticket_subject), ("Reply", _message(message_text))),
		button=Button("Open ticket", web_url(f"/customer/support/{ticket_id}", brand)),
		closing=(REPLY_PORTAL,),
	)


def support_customer_reply(
	brand: str, *, customer_name: str, ticket_id: str, ticket_subject: str, message_text: str
) -> Email:
	"""support-customer-reply: the team's alert for a customer's reply on a ticket."""
	return Email(
		subject=_ticket_subject("Customer reply ", ticket_id, ticket_subject),
		label="CUSTOMER REPLY",
		tone="info",
		title=ticket_subject,
		intro=(f"{customer_name} replied to ticket {ticket_id}.",),
		details_heading="Ticket",
		details=(("Ticket", ticket_id), ("Subject", ticket_subject), ("Message", _message(message_text))),
		button=_admin_button(ticket_id),
		closing=(TEAM_REPLY,),
	)


def contact_request(
	brand: str,
	*,
	request_id: str,
	sender_name: str,
	sender_email: str,
	sender_company: str | None,
	account_id: str | None,
	message_text: str,
	source: str = "contact",
) -> Email:
	"""contact-request: the team's alert for a GX Contact Request. source: "contact", the website's Contact
	form, or "support", the customer Support form. sender_name and sender_company on one line, as typed;
	sender_company None when none was given; account_id: the signed-in customer's GX Account, else None."""
	support_form = source == "support"
	company = f" ({sender_company})" if sender_company else ""
	form = "the customer Support form" if support_form else "the website's Contact form"
	return Email(
		subject=f"{'Support' if support_form else 'Contact'} request from {sender_name}{company}",
		label="SUPPORT REQUEST" if support_form else "CONTACT REQUEST",
		tone="info",
		title=f"Message from {sender_name}",
		intro=(f"{sender_name} sent a message through {form}.",),
		details_heading="Message",
		details=(
			("Request", request_id),
			("Name", sender_name),
			("Email", sender_email),
			("Company", sender_company),
			("Customer account", account_id),
			("Message", _message(message_text)),
		),
		button=Button("Open in Core", get_url_to_form("GX Contact Request", request_id)),
		closing=(
			f"Reply to this email to answer {sender_name}: your reply goes to {sender_email}.",
			"Opening the request in Core needs a Core login.",
		),
	)


# ---------------------------------------------------------------- gallery samples (the copy deck's values)

_TICKET = "TKT-00042"
_SUBJECT = "Invoice shows the wrong GST number"
_ACCOUNT = "Nair Textiles Pvt Ltd"
_EMAIL = "priya@nairtextiles.in"
# 60 characters, the account name when there is no person's name
_WORST_NAME = "Sree Lakshmi Narasimha Agro Exports & Cold Storage Pvt. Ltd."


def _new_ticket(**changes) -> Email:
	values = {
		"ticket_id": _TICKET,
		"ticket_subject": _SUBJECT,
		"account_name": _ACCOUNT,
		"customer_email": _EMAIL,
		"category": category_label("billing"),
		"priority": priority_label("normal"),
		"message_text": "Hello team,\nInvoice GX/26-27/0012 shows the GST number 32AAAAA0000A1Z5, which isn't ours."
		"\nCould you send us a corrected invoice?",
		**changes,
	}
	return support_new_ticket("growthx", **values)


@sample("support-new-ticket", growthx_only=True)
def _support_new_ticket(brand: str) -> Email:
	return _new_ticket()


@sample("support-new-ticket-account-closure", growthx_only=True)
def _support_new_ticket_account_closure(brand: str) -> Email:
	from growthx_core.api.v1.customer import DELETION_TICKET_MESSAGE, DELETION_TICKET_SUBJECT

	return _new_ticket(
		ticket_subject=DELETION_TICKET_SUBJECT,
		priority=priority_label("high"),
		message_text=DELETION_TICKET_MESSAGE,
		account_closure=True,
	)


@sample("support-staff-reply")
def _support_staff_reply(brand: str) -> Email:
	return support_staff_reply(
		brand,
		name="Priya Nair",
		staff_name="Rahul Varma",
		ticket_id=_TICKET,
		ticket_subject=_SUBJECT,
		message_text="Thanks, Priya. We've corrected the GST number on your account and issued a new invoice."
		"\n\nYou'll find it on your invoices page. Let us know if anything else looks wrong.",
	)


@sample("support-staff-reply-worst-case")
def _support_staff_reply_worst_case(brand: str) -> Email:
	"""No person's name (the account's), customer text with HTML and template code, and a reply close to the
	most a message can hold (support.BODY_MAX, 5,000 characters), nearly all of it one long paragraph."""
	start = "Thanks for the details. <script>alert(1)</script> {% if 1 %}x{% endif %}\n\n"
	sentence = "We checked every line of the invoice against the GST details on your account. "
	paragraph = sentence * ((5000 - len(start)) // len(sentence))
	return support_staff_reply(
		brand,
		name=_WORST_NAME,
		staff_name="Rahul Varma",
		ticket_id=_TICKET,
		ticket_subject="Invoice <b>bold</b> {{ 7*7 }} shows the wrong GST amount",
		message_text=start + paragraph.rstrip(),
	)


@sample("support-customer-reply", growthx_only=True)
def _support_customer_reply(brand: str) -> Email:
	return support_customer_reply(
		"growthx",
		customer_name="Priya Nair",
		ticket_id=_TICKET,
		ticket_subject=_SUBJECT,
		message_text="Thanks, the corrected invoice looks right now.",
	)


@sample("contact-request", growthx_only=True)
def _contact_request(brand: str) -> Email:
	return contact_request(
		"growthx",
		request_id="GXC-00017",
		sender_name="Arvind Shah",
		sender_email="arvind@shahfoods.in",
		sender_company="Shah Foods",
		account_id=None,
		message_text="We run three restaurants in Kochi and want to move our billing to ERPNext. Could someone"
		" call us this week?",
	)


@sample("contact-request-worst-case", growthx_only=True)
def _contact_request_worst_case(brand: str) -> Email:
	"""The form has no subject field, so the hostile text goes in the fields that make up the subject; the
	customer Support form, from a signed-in customer."""
	return contact_request(
		"growthx",
		request_id="GXC-00017",
		sender_name="Arvind <b>bold</b> {{ 7*7 }}",
		sender_email="arvind@shahfoods.in",
		sender_company=_WORST_NAME,
		account_id="GXA-00012",
		message_text="Testing your form: <b>bold</b> {{ 7*7 }} and {% raw %}\nSecond line of the message.",
		source="support",
	)
