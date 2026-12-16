import frappe

from growthx_core import brands, support
from growthx_core.api.v1._core import (
	RateLimit,
	body,
	client_ip,
	endpoint,
	get_choice,
	get_email,
	get_str,
	ok,
)
from growthx_core.emails import layout
from growthx_core.emails import support as support_emails

SOURCES = ("contact", "support")


@endpoint(methods=("POST",), auth=False, rate_limit=RateLimit(5, 60 * 60))
def submit():
	"""The website's Contact form (source "contact") and the customer Support form (source "support",
	sent with the customer's token). Saved as a GX Contact Request and emailed to support: the support
	inbox of the customer's brand (support.support_inbox; site_config `growthx_support_email` overrides
	GrowthX's). The customer comes only from a signed-in caller's token, never from the body."""
	data = body()
	source = get_choice(data, "source", SOURCES, default="contact")
	doc = frappe.get_doc(
		{
			"doctype": "GX Contact Request",
			"full_name": get_str(data, "name", required=True, label="Name"),
			"email": get_email(data),
			"company": get_str(data, "company", label="Company"),
			"source": source,
			"customer": _signed_in_customer(),
			"message": get_str(data, "message", required=True, max_length=5000, label="Message"),
			"ip_address": client_ip(),
		}
	).insert(ignore_permissions=True)
	_email_support(doc)
	return ok(202)


def _signed_in_customer():
	"""The caller's GX Account when they send a GrowthX bearer token, else None."""
	if not getattr(frappe.local, "gx_token", None):
		return None
	return frappe.db.get_value("GX Account", {"user": frappe.session.user}) or None


def _one_line(value):
	"""Collapse line breaks and runs of whitespace: submitted text must not span lines in a header."""
	return " ".join((value or "").split())


def _email_support(doc):
	"""contact-request: the team's alert, in the GrowthX frame (copy deck), replies to the sender."""
	try:
		company = _one_line(doc.company)
		layout.send(
			"growthx",
			support_emails.contact_request(
				"growthx",
				request_id=doc.name,
				sender_name=_one_line(doc.full_name),
				sender_email=doc.email,
				sender_company=company or None,
				account_id=doc.customer,
				message_text=doc.message,
				source=doc.source,
			),
			[support.support_inbox(brands.account_brand(doc.customer))],
			reply_to=doc.email,
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	except Exception:
		# The request is saved either way; admins see the failure in the Error Log.
		frappe.log_error(title=f"GrowthX: could not email contact request {doc.name}")
