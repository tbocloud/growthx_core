"""ERPNext Direct: an ERPNext site that already runs on our Press, added by the team in the admin panel
(admin.add_direct_site) so the customer can pay for it through GrowthX.

Nothing is installed on or pulled from such a site. Its GX Tenant has `origin = imported` and no
`press_site_id` on purpose: every Press action Core takes on a tenant (archive, suspend, resume, domains)
goes through `press_site_id`, so without it Core can't touch the customer's site.
"""

import re
from urllib.parse import urlsplit

import frappe
from frappe.utils import getdate, nowdate, sha256_hash

from growthx_core import accounts, brands
from growthx_core.api.v1._core import ApiError, validation_error, web_url
from growthx_core.billing import renewal_emails, renewals
from growthx_core.billing.site_sync import core_sites
from growthx_core.emails import billing as billing_emails
from growthx_core.emails import formats, layout
from growthx_core.provisioning import press, runner

PRODUCT_PREFIX = "erpnext-direct"
HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def is_direct_product(product: str | None) -> bool:
	"""`erpnext-direct`, or a product named `erpnext-direct-...` for another kind of direct deal."""
	return bool(product) and (product == PRODUCT_PREFIX or product.startswith(PRODUCT_PREFIX + "-"))


def normalize_site(value) -> str:
	"""A typed site address as a bare lowercase host name: `https://Acme.Example.com/app#x` -> acme.example.com."""
	text = (value or "").strip().lower() if isinstance(value, str) else ""
	if "://" not in text:
		text = "//" + text
	try:
		host = urlsplit(text).hostname or ""
	except ValueError:
		host = ""
	host = host.rstrip(".")
	if not HOST_RE.match(host) or host.endswith((".local", ".localhost", ".internal")):
		raise validation_error({"site": "Enter the site's domain, like acme.example.com."})
	if host in core_sites():
		raise validation_error({"site": "That is a GrowthX address, not a customer's site."})
	return host


def site_taken(host: str) -> str | None:
	"""The live GX Tenant that already has this address (site address, Press site or custom domain)."""
	url = f"https://{host}"
	for filters in ({"site_url": url}, {"press_site_id": host}, {"custom_domain": host}):
		name = frappe.db.get_value("GX Tenant", {**filters, "status": ("!=", "archived")}, "name")
		if name:
			return name
	return None


def check_on_press(host: str) -> str:
	"""One exact-name lookup (never a listing): `confirmed`, `not_found`, `unreachable` (Press didn't answer)
	or `skipped` (this Core has no real Press to ask)."""
	client = runner.get_client()
	try:
		return "confirmed" if client.site_exists(host) else "not_found"
	except NotImplementedError:
		return "skipped"
	except press.PressError:
		frappe.log_error(title=f"GrowthX: Press couldn't confirm {host}", defer_insert=True)
		return "unreachable"


def require_assigned_plan(account_name: str, plan):
	"""A direct customer pays the plan the team assigned, never another one of the product (a cheaper
	plan, a test plan) and not after their billing was terminated. Plan changes are admin.assign_plan."""
	if not is_direct_product(plan.product):
		return
	sub = frappe.db.get_value(
		"GX Subscription",
		{"account": account_name, "product": plan.product},
		["plan", "status"],
		as_dict=True,
		order_by="creation desc",
	)
	if not sub:
		raise validation_error({"planId": "You have no subscription for this plan."})
	if sub.status == "canceled":
		name = _WORDS[brands.account_brand(account_name)]["name"]  # a tbo customer is told Team Back Office
		raise ApiError(409, "invalid_transition", f"Your billing has ended. Please contact {name}.")
	if sub.plan != plan.name:
		name = _WORDS[brands.account_brand(account_name)]["name"]
		raise ApiError(
			422,
			"invalid_plan",
			f"Your plan is set by {name}. Please contact us to change it.",
			fields={"planId": "Not your plan."},
		)


# ---------------------------------------------------------------- emails


def issue_password_link(user: str, brand: str = "growthx") -> str:
	"""A set-password link on the brand's website, through the same single-use key `auth.forgot_password`
	makes (stored hashed; `auth.reset_password` consumes it within the System Settings lifetime,
	formats.link_lifetime)."""
	key = frappe.generate_hash()
	frappe.db.set_value(
		"User",
		user,
		{
			"reset_password_key": sha256_hash(key),
			"last_reset_password_key_generated_on": frappe.utils.now_datetime(),
		},
	)
	return web_url(f"/reset-password?key={key}", brand)


SEND_FAILED = "GrowthX: could not send a billing email"  # the Error Log title of a billing email not sent


def send_email(email: str, message: layout.Email, brand: str = "growthx") -> bool:
	"""Send a billing email now, in the brand's layout. False if it could not be sent (the Error Log has the
	cause). A tbo email comes from Team Back Office; replies go to the brand's support inbox."""
	try:
		layout.send(brand, message, [email], now=True)
		return True
	except Exception:
		# e.g. no outgoing email account: the admin sees `emailSent: false`, the renewal job retries next run.
		frappe.log_error(title=SEND_FAILED)
		return False


_send = send_email  # the earlier name


# The words of the plan errors above that differ by the account's brand (growthx's are today's): for tbo
# they name the company, Team Back Office. The emails' words are emails/billing.py's.
_WORDS = {
	"growthx": {"name": "GrowthX"},
	"tbo": {"name": "Team Back Office"},
}


def send_invite(account, site: str, plan, user: str, tenant) -> bool:
	"""core-direct-invite for the Direct site `tenant` just added at `site`: due now, billing later, or
	already paid offline, as its subscription says. False if it could not be built or sent (the Error Log has
	the cause): the site is added all the same."""
	try:
		brand = brands.account_brand(account.name)
		sub = frappe.get_doc("GX Subscription", tenant.subscription)
		paid = sub.status == "active"  # the admin's offline payment was applied before the invite
		today = getdate(nowdate())
		day0 = renewals.day0(sub, tenant)
		due = day0 if day0 and not paid else today
		message = billing_emails.core_direct_invite(
			brand,
			name=formats.greeting_name(user, account.account_name),
			site=site,
			**renewal_emails.plan_values(brand, plan, account),
			due_date=formats.day(due),
			email=account.contact_email,
			password_link=issue_password_link(user, brand),
			link_lifetime=formats.link_lifetime(),
			starts_later=due > today,
			paid_offline=paid,
			period_end=formats.day(sub.current_period_end) if paid and sub.current_period_end else None,
			online=renewal_emails.online_payment(plan),
		)
	except Exception:
		frappe.log_error(title=SEND_FAILED)
		return False
	return send_email(account.contact_email, message, brand)


def send_payment_link(account, site: str, plan, user: str, with_password: bool, tenant) -> bool:
	"""core-payment-link for the site `tenant`: its billing page, its due date (day 0 of the renewal
	timeline) and, `with_password`, a new set-password link. False if it could not be built or sent (the Error
	Log has the cause)."""
	try:
		brand = brands.account_brand(account.name)
		due = renewals.day0(frappe.get_doc("GX Subscription", tenant.subscription), tenant)
		message = billing_emails.core_payment_link(
			brand,
			name=formats.greeting_name(user, account.account_name),
			site=site,
			**renewal_emails.plan_values(brand, plan, account),
			due_date=formats.day(due) if due else None,
			password_link=issue_password_link(user, brand) if with_password else None,
			link_lifetime=formats.link_lifetime() if with_password else None,
			online=renewal_emails.online_payment(plan),
		)
	except Exception:
		frappe.log_error(title=SEND_FAILED)
		return False
	return send_email(account.contact_email, message, brand)


def random_password() -> str:
	return frappe.generate_hash(length=40) + "aA1!"


def new_customer(*, email: str, contact_name: str, company: str, phone: str | None) -> tuple[str, str]:
	"""A customer who has no password yet: (user, GX Account). They set one from the invite email."""
	user, _ = accounts.create_customer_account(
		email=email, full_name=contact_name, company=company, password=random_password(), phone=phone
	)
	accounts.mark_no_password(user)
	return user, frappe.db.get_value("GX Account", {"user": user}, "name")


def existing_customer(email: str) -> str | None:
	"""The GX Account of an existing customer user with this email, or None if there is no such user.
	Anything else with that email (a partner, an admin, a disabled or closed account, or an address that is
	only a look-alike of it) is refused: a direct customer must never be attached to someone else's login."""
	user = frappe.db.get_value(
		"User", accounts.user_by_email(email) or {"email": email}, ["name", "email", "enabled"], as_dict=True
	)
	if not user or accounts.reusable_user(email):
		return None  # new, or a closed account's email: new_customer makes or revives it
	account = frappe.db.get_value("GX Account", {"user": user.name}, ["name", "status"], as_dict=True)
	if (
		not accounts.same_email(user.email, email)
		or not user.enabled
		or not account
		or account.status == "churned"
		or accounts.CUSTOMER_ROLE not in frappe.get_roles(user.name)
	):
		raise ApiError(
			409,
			"email_in_use",
			"That email already belongs to another kind of GrowthX user or a closed account.",
			fields={"email": "Use a different email."},
		)
	return account.name
