"""Renewal emails: one per stage of the renewal timeline. growthx_core.billing.renewals decides which one is
due and when; this module gathers the values and sends it, in the copy deck's words (emails/billing.py builds
each one: renewal-paid-reminder through renewal-trial-archived) and the brand's layout (emails.layout).

Every email names the site, the plan, its price and invoice line, and the date that matters. Emails are
queued (Email Queue sends them and retries delivery), so "sent" means queued without an error. Paying is
offered only while online payment is on (GX Billing Settings.online_payments, which mirrors the website's
switch) and for a plan whose price includes GST (online invoices need it); otherwise the email says online
payment isn't open yet and has an Open billing page button (bank transfer is paused: customers pay online
only). Without a `suspend` date (suspend_sites off) no email names a suspension or pause day.

A tbo account's email (brands.account_brand) comes from Team Back Office: its sender, support inbox, portal
links and product name, TBO Cloud. Replies go to the brand's support inbox.
"""

from datetime import timedelta

import frappe
from frappe.utils import cint, flt, get_datetime, now_datetime, sha256_hash

from growthx_core import accounts, brands
from growthx_core.api.v1._core import audit, web_url
from growthx_core.billing import billing_details, payments
from growthx_core.emails import billing as billing_emails
from growthx_core.emails import formats, layout

KINDS = (
	"paid_reminder",
	"paid_expired",
	"paid_warning",
	"paid_final",
	"first_due",
	"suspended",
	"canceled",
	"trial_reminder",
	"trial_ended",
	"trial_archive_warning",
	"trial_archived",
)


def send(sub, tenant, account, kind: str, stage: int | None, dates: dict) -> bool:
	"""Email the account about its subscription `sub` (site `tenant`). `dates` has `today` and, as the kind
	needs them, `due` (day 0: the end date, the first due date or the trial's last day), `suspend` (the day
	the site is suspended or paused) and `archive` (the day a paused trial site is deleted). True if sent;
	the email is then audited."""
	if kind not in KINDS:
		raise ValueError(f"unknown renewal email: {kind}")
	brand = brands.account_brand(account.name)
	plan = frappe.get_doc("GX Plan", sub.plan)
	c = frappe._dict(
		brand=brand,
		sub=sub,
		dates=dates,
		name=formats.greeting_name(account.user, account.account_name),
		site=_site(tenant),
		due_date=formats.day(dates["due"]),
		online=online_payment(plan),
		**plan_values(brand, plan, account),
	)
	key = None
	if kind == "first_due" and not accounts.has_password(account.user):
		if _recent_password_key(account.user):
			# A new key would kill a link that still works (the invite's, say): point to that one.
			c.password_recent = True
		else:
			key = frappe.generate_hash()
			c.password_link = web_url(f"/reset-password?key={key}", brand)
			c.link_lifetime = formats.link_lifetime()
	if not _queue(account.contact_email, _CONTENT[kind](c), sub.name, brand):
		return False
	if key:
		_store_password_key(account.user, key)  # only now: an email that failed leaves the old link working
	where = "" if stage is None else f" (day {stage:+d})"
	audit("renewal.email", "GX Subscription", sub.name, f"{kind}{where} to {account.contact_email}")
	return True


def _queue(email: str, message: layout.Email, sub_name: str, brand: str = "growthx") -> bool:
	"""Queue the email (not sent inline, so no commit happens mid-job). False if it could not be queued."""
	try:
		layout.send(
			brand,
			message,
			[email],
			now=False,
			reference_doctype="GX Subscription",
			reference_name=sub_name,
		)
		return True
	except Exception:
		frappe.log_error(title="GrowthX: could not queue a renewal email")
		return False


def plan_values(brand: str, plan, account) -> dict:
	"""The plan's words in a billing email (copy deck 1.3): plan_name, billing (billed monthly), price (as
	payments.plan_price writes it; a client billed outside India pays it with no GST, an export of services)
	and item (the line an invoice issued under the brand has, with the period)."""
	from growthx_core.billing.payu import invoice_line  # payu imports payments, which imports renewals

	return {
		"plan_name": plan.plan_name,
		"billing": billing_emails.billing_label(plan.billing_interval),
		"price": payments.plan_price(plan, billing_details.is_export(account.customer)),
		"item": billing_emails.item_label(
			invoice_line(brand, plan).row["description"], plan.billing_interval
		),
	}


def online_payment(plan) -> bool:
	"""Copy deck F-ONLINE: online payment is on (GX Billing Settings) and the plan can be paid online."""
	online = cint(frappe.db.get_single_value("GX Billing Settings", "online_payments", cache=False))
	return bool(online) and payable_online(plan)


def _recent_password_key(user: str) -> bool:
	"""True if the user has a set-password key that still works: issued within the link lifetime
	(formats.link_seconds, copy deck S-PW-RECENT and F-LINK-LIFE)."""
	row = frappe.db.get_value(
		"User", user, ["reset_password_key", "last_reset_password_key_generated_on"], as_dict=True
	)
	issued = row and row.reset_password_key and row.last_reset_password_key_generated_on
	return bool(issued) and now_datetime() - get_datetime(issued) < timedelta(seconds=formats.link_seconds())


def _store_password_key(user: str, key: str):
	"""The same single-use key growthx_core.direct.issue_password_link stores (hashed; it works for
	formats.link_seconds)."""
	frappe.db.set_value(
		"User",
		user,
		{"reset_password_key": sha256_hash(key), "last_reset_password_key_generated_on": now_datetime()},
	)


def _site(tenant) -> str:
	return (
		(tenant.site_url or tenant.display_name or tenant.name)
		.removeprefix("https://")
		.removeprefix("http://")
	)


def payable_online(plan) -> bool:
	"""PayU needs a GST-inclusive price (billing.tax_invoice.apply refuses a "+ GST" one)."""
	return not (flt(plan.gst_rate) and not cint(plan.gst_included))


def _day(value) -> str | None:
	"""26 Dec 2026, or None when there is no such day (the email then leaves it out)."""
	return formats.day(value) if value else None


def _money(c) -> dict:
	"""What every email that asks for a plan's payment takes."""
	return {
		"name": c.name,
		"site": c.site,
		"plan_name": c.plan_name,
		"billing": c.billing,
		"price": c.price,
		"item": c.item,
		"due_date": c.due_date,
		"online": c.online,
	}


def _trial(c) -> dict:
	"""What every trial email that asks to choose a plan takes."""
	return {
		"name": c.name,
		"site": c.site,
		"plan_name": c.plan_name,
		"billing": c.billing,
		"price": c.price,
		"due_date": c.due_date,
		"online": c.online,
	}


def _first_payment(c) -> bool:
	"""Never paid: no current_period_end, so the first payment is due rather than the plan ending."""
	return not c.sub.current_period_end


def _paid_reminder(c):
	n = (c.dates["due"] - c.dates["today"]).days
	return billing_emails.renewal_paid_reminder(c.brand, **_money(c), n=n, first_payment=_first_payment(c))


def _paid_expired(c):
	return billing_emails.renewal_paid_expired(
		c.brand, **_money(c), suspend_date=_day(c.dates.get("suspend"))
	)


def _first_due(c):
	due = c.dates["due"]
	return billing_emails.renewal_first_due(
		c.brand,
		**_money(c),
		when_due="today" if due >= c.dates["today"] else f"on {formats.day(due)}",
		suspend_date=_day(c.dates.get("suspend")),
		password_link=c.password_link,
		link_lifetime=c.link_lifetime,
		password_recent=bool(c.password_recent),
	)


def _paid_warning(c):
	return billing_emails.renewal_paid_warning(
		c.brand, **_money(c), suspend_date=formats.day(c.dates["suspend"]), first_payment=_first_payment(c)
	)


def _paid_final(c):
	return billing_emails.renewal_paid_final(
		c.brand, **_money(c), suspend_date=formats.day(c.dates["suspend"]), first_payment=_first_payment(c)
	)


def _suspended(c):
	return billing_emails.renewal_suspended(
		c.brand, **_money(c), today=formats.day(c.dates["today"]), first_payment=_first_payment(c)
	)


def _canceled(c):
	return billing_emails.renewal_canceled(
		c.brand,
		name=c.name,
		site=c.site,
		plan_name=c.plan_name,
		billing=c.billing,
		due_date=c.due_date,
		suspend_date=_day(c.dates.get("suspend")),
	)


def _trial_reminder(c):
	n = (c.dates["due"] - c.dates["today"]).days
	return billing_emails.renewal_trial_reminder(
		c.brand, **_trial(c), n=n, pause_date=_day(c.dates.get("suspend"))
	)


def _trial_ended(c):
	return billing_emails.renewal_trial_ended(c.brand, **_trial(c), today=formats.day(c.dates["today"]))


def _trial_archive_warning(c):
	return billing_emails.renewal_trial_archive_warning(
		c.brand, **_trial(c), archive_date=formats.day(c.dates["archive"])
	)


def _trial_archived(c):
	return billing_emails.renewal_trial_archived(
		c.brand, name=c.name, site=c.site, due_date=c.due_date, today=formats.day(c.dates["today"])
	)


_CONTENT = {
	"paid_reminder": _paid_reminder,
	"paid_expired": _paid_expired,
	"paid_warning": _paid_warning,
	"paid_final": _paid_final,
	"first_due": _first_due,
	"suspended": _suspended,
	"canceled": _canceled,
	"trial_reminder": _trial_reminder,
	"trial_ended": _trial_ended,
	"trial_archive_warning": _trial_archive_warning,
	"trial_archived": _trial_archived,
}
