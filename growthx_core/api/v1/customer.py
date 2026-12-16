from datetime import timedelta

import frappe
from frappe.utils import now_datetime

from growthx_core import accounts, brands, support, tokens
from growthx_core.api.v1 import _serializers as s
from growthx_core.api.v1 import auth
from growthx_core.api.v1._core import (
	ApiError,
	RateLimit,
	audit,
	body,
	current_user,
	endpoint,
	file_response,
	get_choice,
	get_str,
	iso,
	not_found,
	page_meta,
	page_params,
	query,
	validation_error,
)
from growthx_core.billing import billing_details as billing_details_store
from growthx_core.billing import payu, site_usage, tax_invoice
from growthx_core.billing.doctype.gx_subscription.gx_subscription import sync_account_status
from growthx_core.billing.locks import lock_account
from growthx_core.provisioning import apps, custom_domains, runner, site_login

SITE_FIELDS = [
	"name",
	"product",
	"origin",
	"display_name",
	"status",
	"status_message",
	"subscription",
	"creation",
	"ready_at",
	"platform_site",
]
# A clash with a payment being applied or the renewal job, which clears in minutes: a deadlock, a lock wait
# that timed out (QueryTimeoutError: the job holds the account lock through its Press calls), or a document
# the payment saved (TimestampMismatchError) or locked (DocumentLockedError) meanwhile. Those last two are
# ValidationErrors, which otherwise mean ERPNext refused to cancel (needs_support).
CLASHES = (
	frappe.QueryDeadlockError,
	frappe.QueryTimeoutError,
	frappe.TimestampMismatchError,
	frappe.DocumentLockedError,
)
# The support ticket a refused deletion opens (one open per account). The customer sees its message.
DELETION_TICKET_SUBJECT = "Close my account"
DELETION_TICKET_MESSAGE = (
	"We couldn't close your account automatically because a payment or invoice needs our attention."
	" Our team will contact you."
)
# delete_account's reason for a Team Back Office account (the team reads it in the ticket's internal note)
TBO_CLOSE_REASON = (
	"A Team Back Office account is closed by the team: the portal has no self-service closing, and the "
	"imported ERPNext site keeps running after the plan ends."
)


def current_account(fields="name"):
	account = frappe.db.get_value(
		"GX Account", {"user": current_user()}, fields, as_dict=isinstance(fields, list)
	)
	if not account:
		raise ApiError(403, "forbidden", "No customer account is linked to this user.")
	return account


def _own_tenant(tenant_id, for_update=False):
	account = current_account()
	if not tenant_id or not frappe.db.exists("GX Tenant", {"name": tenant_id, "account": account}):
		raise not_found()  # 404, not 403, for other people's sites
	return frappe.get_doc("GX Tenant", tenant_id, for_update=for_update)


@endpoint(methods=("GET",), roles=("customer",))
def sites():
	page, page_size = page_params()
	filters = {"account": current_account()}
	rows = frappe.get_all(
		"GX Tenant",
		filters=filters,
		fields=SITE_FIELDS,
		order_by="creation desc",
		limit_start=(page - 1) * page_size,
		limit_page_length=page_size,
	)
	usages = site_usage.usages_for(rows)
	return page_meta(
		page, page_size, frappe.db.count("GX Tenant", filters), [s.site(r, usages[r.name]) for r in rows]
	)


@endpoint(methods=("GET",), roles=("customer",))
def site():
	tenant = _own_tenant(get_str(query(), "id", required=True))
	return s.site_detail(tenant, site_usage.usages_for([tenant])[tenant.name])


@endpoint(methods=("POST",), roles=("customer",))
def open_site():
	tenant = _own_tenant(get_str(body(), "id", required=True))
	if tenant.status != "ready" or not tenant.site_url:
		raise ApiError(409, "site_not_ready", "Your site isn't ready yet.")
	audit("open_site", "GX Tenant", tenant.name)  # never log a token
	if tenant.origin == "imported" or not apps.theme_required(tenant.product):
		# A site without growthx_theme has no single sign-on, so its own login page is the way in
		# (the customer's user is set up there, with "Login with Email Link"). An imported site
		# (ERPNext Direct) never gets the theme, whatever its plan's product says.
		return {
			"url": f"{custom_domains.public_url(tenant).rstrip('/')}/login",
			"expiresAt": iso(now_datetime() + timedelta(seconds=site_login.TTL_SECONDS)),
		}
	token = site_login.issue(tenant.name, current_user())
	return {
		"url": site_login.login_url(custom_domains.public_url(tenant), token),
		"expiresAt": iso(now_datetime() + timedelta(seconds=site_login.TTL_SECONDS)),
	}


@endpoint(methods=("POST",), roles=("customer",), idempotent=True, rate_limit=RateLimit(10, 60, by_user=True))
def add_site():
	"""Add another GrowthX app to this account: a new site on a trial of that app's plan."""
	data = body()
	account = current_account()
	# Same choices and checks as a sign-up (auth._signup_plan/_signup_site): the app must be on sale,
	# and the site gets the country's chart of accounts and the customer's subdomain.
	plan = auth._signup_plan(data)
	if not plan:
		raise validation_error({"productSlug": "Choose an app to add."})
	if frappe.db.exists(
		"GX Tenant", {"account": account, "product": plan.product, "status": ("!=", "archived")}
	):
		message = "You already have this app."
		raise ApiError(409, "already_added", message, fields={"productSlug": message})
	site = auth._signup_site(data)
	# Last, because it calls Press (10 name checks a minute for the whole team).
	if site["subdomain"] and runner.press_name_taken(site["subdomain"]):
		raise auth._subdomain_taken()
	tenant = accounts.start_site(account=account, plan=plan, **site)
	audit("add_site", "GX Tenant", tenant)
	return 201, {"site": s.site(frappe.get_doc("GX Tenant", tenant))}


@endpoint(
	methods=("POST",), roles=("customer",), idempotent=True, rate_limit=RateLimit(5, 3600, by_user=True)
)
def delete_account():
	"""Close the customer's account: cancel its open checkouts, its subscriptions, archive its sites (Press
	backs each one up first) and block signing in. Paid tax invoices are kept: GST needs them, and they
	carry the name. An open checkout's unpaid invoice is cancelled with it, so no payment can land on a
	closed account.
	- A PayU attempt that may still go through in minutes (Queued), or a clash with a payment being
	  applied or the renewal job (a deadlock, a lock wait timeout, a document changed or locked meanwhile):
	  409 payment_in_progress, try again.
	- A checkout someone must look at (part-paid invoice, a payment PayU authorized) or one ERPNext refuses
	  to cancel (closed period, frozen accounts): 409 needs_support. The team gets a support ticket (one
	  open per account; support@ is emailed; the reason in an internal note), with an Error Log and an audit
	  line on the account; nothing of the deletion is kept.
	- Each clash (payment_in_progress) is logged too (a deferred Error Log), so one that keeps coming back
	  shows.
	- A Team Back Office account: 409 needs_support, always. The portal has no self-service closing; closed
	  here, billing would end while the imported ERPNext site keeps running."""
	account = current_account(["name", "contact_email", "user"])
	confirm = get_str(body(), "confirm", required=True, max_length=140)
	if confirm.strip().lower() != (account.contact_email or "").lower():
		message = "Type your email address to confirm."
		raise validation_error({"confirm": message})

	try:
		# Before any write: a payment being applied, or the renewal job, finishes first, and what is read
		# after the lock is current.
		lock_account(account.name)
		if brands.account_brand(account.name) == "tbo":
			raise _deletion_needs_support(account, TBO_CLOSE_REASON)
		open_checkouts = frappe.get_all(
			"GX Checkout",
			{"account": account.name, "status": "pending"},
			["name", "product", "sales_invoice", "payment_request"],
		)
		for row in open_checkouts:
			if why := payu.needs_support(row):
				raise _deletion_needs_support(account, why)
		for product in sorted({row.product for row in open_checkouts}):
			try:
				payu.cancel_open_checkouts(account.name, product)
			except CLASHES:
				raise
			except frappe.ValidationError as e:
				raise _deletion_needs_support(
					account,
					f"ERPNext refused to cancel the open checkout for {product}: {e}\n\n{frappe.get_traceback()}",
				) from e
	except CLASHES as e:
		# Cancelled in a clash with a payment being applied (it locks the invoice and Payment Request before
		# the account, and saves them), or the lock waited too long (the renewal job holds it through its Press
		# calls): that work goes on; the customer tries again. Logged, deferred so it survives the rollback: a
		# clash that keeps coming back ("try again" for ever) shows in the Error Log.
		frappe.db.rollback()
		frappe.log_error(
			title=f"GrowthX: account {account.name} not closed: {type(e).__name__}",
			message=frappe.get_traceback(),
			reference_doctype="GX Account",
			reference_name=account.name,
			defer_insert=True,
		)
		raise payu._payment_in_progress()

	for name in frappe.get_all(
		"GX Subscription",
		filters={"account": account.name, "status": ("in", ("trialing", "active", "past_due", "suspended"))},
		pluck="name",
	):
		frappe.db.set_value("GX Subscription", name, "status", "canceled")
	sync_account_status(account.name)
	for name in frappe.get_all(
		"GX Tenant", filters={"account": account.name, "status": ("!=", "archived")}, pluck="name"
	):
		runner.archive(name)

	tokens.revoke_all(account.user)
	frappe.db.set_value("User", account.user, "enabled", 0)
	audit("delete_account", "GX Account", account.name)
	return {"ok": True}


def _deletion_needs_support(account, why: str) -> ApiError:
	"""The account can't be closed without someone: nothing of the deletion is kept. The team gets a support
	ticket (_deletion_ticket), and the reason goes to the Error Log and the account's audit history. All are
	committed, so the error response's rollback keeps them (tests patch frappe.db.commit)."""
	frappe.db.rollback()
	lock_account(account.name)  # again (the rollback released it): two attempts at once open one ticket
	reason = why.split("\n", 1)[0][:500]
	title = f"GrowthX: account {account.name} can't be closed without support"
	frappe.log_error(title=title, message=why, reference_doctype="GX Account", reference_name=account.name)
	ticket = _deletion_ticket(account, reason, title)
	audit("customer.delete_needs_support", "GX Account", account.name, f"{reason} (ticket {ticket})")
	frappe.db.commit()
	return ApiError(
		409,
		"needs_support",
		"Your account can't be closed automatically right now. Our team has been told and will contact you.",
	)


def _deletion_ticket(account, reason: str, error_title: str) -> str:
	"""The account's open support ticket for closing it: a high-priority billing ticket, opened (support@ is
	emailed) unless one is still open, however often the customer tries. The customer sees the ticket, so its
	message is generic; the reason goes in an internal note only the team sees (the Error Log has the
	traceback, the audit line the reason). Each later attempt adds a note to the same ticket."""
	open_ticket = frappe.db.get_value(
		"GX Support Ticket",
		{
			"account": account.name,
			"category": "billing",
			"subject": DELETION_TICKET_SUBJECT,
			"status": ("in", ("open", "pending_customer")),
		},
	)
	if open_ticket:
		ticket = support.locked(open_ticket)
		note = f"The customer tried again to close the account. Refused: {reason}"
	else:
		ticket = support.create_ticket(
			account=account.name,
			user=account.user,
			subject=DELETION_TICKET_SUBJECT,
			body=DELETION_TICKET_MESSAGE,
			category="billing",
			priority="high",
			account_closure=True,  # the team's alert says why Core opened it
		)
		note = f"The customer asked to close the account. Refused: {reason}"
	support.internal_note(ticket, f"{note}\n\nError Log: {error_title}", "Administrator")
	return ticket.name


@endpoint(methods=("GET",), roles=("customer",))
def custom_domain():
	tenant = _own_tenant(get_str(query(), "id", required=True))
	return {"customDomain": custom_domains.serialize(tenant)}


@endpoint(methods=("POST",), roles=("customer",), idempotent=True)
def add_custom_domain():
	data = body()
	tenant = _own_tenant(get_str(data, "id", required=True), for_update=True)
	custom_domains.add(tenant, get_str(data, "domain", required=True, max_length=253))
	audit("add_custom_domain", "GX Tenant", tenant.name, tenant.custom_domain)
	return 201, custom_domains.serialize(tenant)


@endpoint(methods=("POST",), roles=("customer",), rate_limit=RateLimit(6, 60, by_field="id"))
def check_custom_domain():
	tenant = _own_tenant(get_str(body(), "id", required=True), for_update=True)
	if not tenant.custom_domain:
		raise not_found()
	custom_domains.check(tenant)
	return custom_domains.serialize(tenant)


@endpoint(methods=("POST",), roles=("customer",), idempotent=True)
def remove_custom_domain():
	tenant = _own_tenant(get_str(body(), "id", required=True), for_update=True)
	domain = tenant.custom_domain
	if not custom_domains.remove(tenant):
		raise not_found()
	audit("remove_custom_domain", "GX Tenant", tenant.name, domain)
	return {"ok": True}


@endpoint(methods=("GET",), roles=("customer",))
def subscriptions():
	page, page_size = page_params()
	filters = {"account": current_account()}
	rows = frappe.get_all(
		"GX Subscription",
		filters=filters,
		fields=["*"],
		order_by="creation desc",
		limit_start=(page - 1) * page_size,
		limit_page_length=page_size,
	)
	products = dict(frappe.get_all("GX Product", fields=["name", "product_name"], as_list=True))
	plans = dict(frappe.get_all("GX Plan", fields=["name", "plan_name"], as_list=True))
	items = [s.subscription(r, products.get(r.product), plans.get(r.plan)) for r in rows]
	return page_meta(page, page_size, frappe.db.count("GX Subscription", filters), items)


INVOICE_FILTER = {
	"draft": ["Draft"],
	"open": ["Unpaid", "Partly Paid", "Unpaid and Discounted", "Partly Paid and Discounted", "Submitted"],
	"overdue": ["Overdue", "Overdue and Discounted"],
	"paid": ["Paid"],
	"void": ["Cancelled", "Credit Note Issued"],
}


@endpoint(methods=("GET",), roles=("customer",))
def invoices():
	data = query()
	page, page_size = page_params(data)
	status = get_choice(data, "status", tuple(INVOICE_FILTER))
	customer = current_account(["customer"]).customer
	if not customer:
		return page_meta(page, page_size, 0, [])

	filters = {"customer": customer, "docstatus": ("in", [1, 2]), "is_return": 0}
	if status:
		filters["status"] = ("in", INVOICE_FILTER[status])
	rows = frappe.get_all(
		"Sales Invoice",
		filters=filters,
		fields=[
			"name",
			"status",
			"net_total",
			"total_taxes_and_charges",
			"grand_total",
			"posting_date",
			"due_date",
		],
		order_by="posting_date desc, creation desc",
		limit_start=(page - 1) * page_size,
		limit_page_length=page_size,
	)
	return page_meta(page, page_size, frappe.db.count("Sales Invoice", filters), [s.invoice(r) for r in rows])


# Only issued invoices have a PDF: not drafts, and not cancelled ones.
PDF_STATUSES = INVOICE_FILTER["open"] + INVOICE_FILTER["overdue"] + INVOICE_FILTER["paid"]


@endpoint(methods=("GET",), roles=("customer",), rate_limit=RateLimit(60, 3600, by_user=True))
def invoice_pdf():
	invoice = get_str(query(), "id", required=True)
	customer = current_account(["customer"]).customer
	name = customer and frappe.db.get_value(
		"Sales Invoice",
		{
			"name": invoice,
			"customer": customer,
			"docstatus": 1,
			"is_return": 0,
			"status": ("in", PDF_STATUSES),
		},
		"name",
	)
	if not name:
		raise not_found()
	return file_response(tax_invoice.pdf(name), tax_invoice.filename(name), "application/pdf")


# ---------------------------------------------------------------- billing details (GST invoices)

BILLING_ACCOUNT_FIELDS = ["name", "account_name", "contact_email", "phone", "customer"]


@endpoint(methods=("GET",), roles=("customer",))
def billing_details():
	return billing_details_store.get(current_account(BILLING_ACCOUNT_FIELDS))


@endpoint(methods=("POST",), roles=("customer",), rate_limit=RateLimit(30, 3600, by_user=True))
def update_billing_details():
	data = body()
	account = current_account(BILLING_ACCOUNT_FIELDS)
	if not billing_details_store.available():
		raise billing_details_store.unavailable()
	before = billing_details_store.get(account)
	payu.ensure_customer(account)
	after = billing_details_store.save(account, data)
	if after != before:
		audit(
			"customer.billing_details_updated",
			"GX Account",
			account.name,
			_billing_summary(after) + (f" (was: {_billing_summary(before)})" if before["complete"] else ""),
		)
	return after


def _billing_summary(details: dict) -> str:
	a = details["address"]
	name = details["billingName"] or "company name"
	if a["country"] != billing_details_store.COUNTRY:
		return f"{name}, {a['city']}, {a['country']}, tax ID {details['taxId'] or 'none'}"
	return f"{name}, {a['city']}, {a['state']} {a['pincode']}, GSTIN {details['gstin'] or 'none'}"
