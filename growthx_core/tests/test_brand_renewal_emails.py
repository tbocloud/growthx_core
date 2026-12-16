"""Brand-aware renewal and trial emails (growthx_core.billing.renewal_emails, built by emails/billing.py).

CASES covers every kind in renewal_emails._CONTENT at the stages the renewal job sends it, and every branch
of its wording: with and without a suspension day, a plan paid before or never paid, online payment on or
off, and the first-due email's password links. The GrowthX golden checks pin the copy deck's email
(docs/superpowers/plans/2026-12-15-email-copy.md) for a growthx account, and for a Direct-only account while
the tbo switch is off, sent as layout.render of it. For a tbo account every one comes from Team Back Office
(sender, reply-to, support inbox, links on the portal or Team Back Office's own footer links only) and names
TBO Cloud, the product, where GrowthX's names its plan, payment or trial. frappe.sendmail is patched: nothing
is ever sent, and TestRenewalEmailsQueued goes through the real one into Email Queue (rolled back).

TestRenewalEmailBuilders checks each renewal builder against the copy deck, in both brands, with the deck's
sample values."""

import email as email_lib
import html as html_lib
import re
from datetime import timedelta
from email import policy
from typing import NamedTuple

import frappe
from frappe.utils import getdate, now_datetime, sha256_hash

from growthx_core import accounts, brands, direct
from growthx_core.api.v1._core import ApiError
from growthx_core.billing import renewal_emails
from growthx_core.emails import billing, layout
from growthx_core.tests import test_brand_emails as brand_mail

GX_PLAN = "test-brand-renewal-app-month"
DIRECT_PLAN = "test-brand-renewal-direct-month"
PAID_UNTIL = "2026-12-26"  # current_period_end of a plan paid before


class Case(NamedTuple):
	kind: str
	stage: int | None
	today: str
	due: str
	suspend: str | None = None
	archive: str | None = None
	paid: bool = True  # paid before (current_period_end set); False: the first payment
	online: bool = False  # GX Billing Settings.online_payments
	password: str = "set"  # set; none (a new set-password key is sent); recent (a key issued just now)


CASES = {
	"paid_reminder -7": Case("paid_reminder", -7, "2026-12-19", "2026-12-26", "2027-01-02"),
	"paid_reminder -1 online": Case("paid_reminder", -1, "2026-12-25", "2026-12-26", online=True),
	"paid_expired 0": Case("paid_expired", 0, "2026-12-26", "2026-12-26", "2027-01-02"),
	"paid_expired 0 no suspend": Case("paid_expired", 0, "2026-12-26", "2026-12-26"),
	"first_due 0": Case("first_due", 0, "2026-12-26", "2026-12-26", "2027-01-02", paid=False),
	"first_due 0 late no suspend": Case("first_due", 0, "2026-12-28", "2026-12-26", paid=False),
	"first_due 0 no password online": Case(
		"first_due", 0, "2026-12-26", "2026-12-26", "2027-01-02", paid=False, online=True, password="none"
	),
	"first_due 0 recent key": Case(
		"first_due", 0, "2026-12-26", "2026-12-26", "2027-01-02", paid=False, password="recent"
	),
	"paid_warning 1": Case("paid_warning", 1, "2026-12-27", "2026-12-26", "2027-01-02"),
	"paid_warning 3 never paid": Case(
		"paid_warning", 3, "2026-12-29", "2026-12-26", "2027-01-02", paid=False
	),
	"paid_final 5": Case("paid_final", 5, "2026-12-31", "2026-12-26", "2027-01-07"),
	"paid_final 5 never paid online": Case(
		"paid_final", 5, "2026-12-31", "2026-12-26", "2027-01-07", paid=False, online=True
	),
	"suspended": Case("suspended", None, "2027-01-07", "2026-12-26"),
	"suspended never paid": Case("suspended", None, "2027-01-07", "2026-12-26", paid=False),
	"canceled 0": Case("canceled", 0, "2026-12-26", "2026-12-26", "2026-12-26"),
	"canceled 0 no suspend": Case("canceled", 0, "2026-12-26", "2026-12-26"),
	"trial_reminder -3": Case("trial_reminder", -3, "2026-12-23", "2026-12-26", "2026-12-27"),
	"trial_reminder -1 no suspend": Case("trial_reminder", -1, "2026-12-25", "2026-12-26"),
	"trial_reminder -1 ends today": Case("trial_reminder", -1, "2026-12-26", "2026-12-26", "2026-12-27"),
	"trial_reminder -1 late": Case("trial_reminder", -1, "2026-12-28", "2026-12-26", "2026-12-29"),
	"trial_ended 0": Case("trial_ended", 0, "2026-12-27", "2026-12-26"),
	"trial_archive_warning": Case(
		"trial_archive_warning", None, "2027-01-20", "2026-12-26", archive="2027-01-25"
	),
	"trial_archived": Case("trial_archived", None, "2027-01-25", "2026-12-26"),
}

# ---------------------------------------------------------------- the copy deck's renewal emails

SITE = brand_mail.SITE
PRICE = "₹ 1,000.00 incl. GST"  # the test plans' price
# The brand's values in the goldens: product, website, inbox, the plan's invoice line, the trial-archived thanks
GX = {
	"product": "GrowthX",
	"web": brand_mail.GROWTHX_WEB,
	"inbox": brand_mail.GX_INBOX,
	"item": f"{brand_mail.APP}, Monthly plan (1 month)",  # a growthx invoice names the GX Product
	"thanks": "trying",
}
GX_DIRECT = {**GX, "item": f"{brand_mail.DIRECT}, Monthly plan (1 month)"}  # a Direct account, switch off
TBO = {
	"product": "TBO Cloud",
	"web": brand_mail.PORTAL,
	"inbox": brand_mail.TBO_INBOX,
	"item": "TBO Cloud, Monthly plan (1 month)",  # a tbo invoice names the brand's product
	"thanks": "using",
}
# frappe.sendmail's arguments from layout.send (tbo adds "sender": Team Back Office)
ARGUMENTS = sorted(
	[
		"add_css",
		"attachments",
		"cc",
		"inline_images",
		"message",
		"now",
		"raw_html",
		"recipients",
		"reference_doctype",
		"reference_name",
		"reply_to",
		"subject",
	]
)


def golden(case: str, b: dict) -> dict:
	"""CASES[case] as the copy deck writes it (brand_mail.deck), for the test customer and the brand's values
	`b` (GX, GX_DIRECT or TBO)."""
	c = CASES[case]
	product = b["product"]
	billing_url = f"{b['web']}/customer/billing"
	pay_off = f"Online payment isn't open yet. If you have any questions, write to {b['inbox']}."

	def button(label: str) -> tuple:
		"""The pay button while online payment is on; else Open billing page (spec 6.2)."""
		return (label, billing_url, True) if c.online else ("Open billing page", billing_url, False)

	def money(subject, label, title, intro, pay, *rows, tone="attention", password=()):
		return {
			"subject": subject,
			"label": label,
			"tone": tone,
			"title": title,
			"greeting": brand_mail.CONTACT,
			"intro": intro,
			"details_heading": "Payment details",
			"details": [
				f"Site: {SITE}",
				"Plan: Monthly, billed monthly",
				f"Amount: {PRICE}",
				"Due date: 26 Dec 2026",
				*rows,
			],
			"items": [(b["item"], 1, PRICE, PRICE)],
			"total": ("Total due", PRICE),
			"button": button(pay),
			"closing": [*password, brand_mail.PAY_ON if c.online else pay_off],
		}

	def trial(subject, label, title, intro, heading, *rows, tone="attention"):
		return {
			"subject": subject,
			"label": label,
			"tone": tone,
			"title": title,
			"greeting": brand_mail.CONTACT,
			"intro": intro,
			"details_heading": heading,
			"details": [
				f"Site: {SITE}",
				"Trial plan: Monthly, billed monthly",
				f"Price: {PRICE}",
				"Last trial day: 26 Dec 2026",
				*rows,
			],
			"items": [],
			"total": None,
			"button": button("Choose a plan"),
			"closing": [brand_mail.PAY_ON_PLAN if c.online else pay_off],
		}

	expired = f"Your {product} plan for {SITE} expired on 26 Dec 2026."
	first = f"Your first payment for your {product} plan for {SITE} was due on 26 Dec 2026."
	warning = "Your site will be suspended on 2 Jan 2027 unless you pay before then. Your data stays safe."
	final = (
		"This is our final notice. Unless you pay before 7 Jan 2027, your site will be suspended on that day."
		" Your data stays safe, and your site comes back when you pay."
	)
	due_today = (
		f"Your first payment for your {product} plan for {SITE} is due today. Please pay before 2 Jan 2027 to keep"
		" your site running. If it's still unpaid then, your site will be suspended. Your data stays safe."
	)

	def paused(day: str) -> str:
		return (
			f"Choose a plan and pay to keep your site running. If you don't, your site is paused from {day} until"
			" you do. Your data is kept while it's paused."
		)

	cancelled = {
		"subject": f"Your {product} plan for {SITE} is cancelled",
		"label": "CANCELLED",
		"tone": "neutral",
		"title": "Your plan is cancelled",
		"greeting": brand_mail.CONTACT,
		"intro": [
			f"As you asked, your {product} plan for {SITE} ended on 26 Dec 2026 and is now cancelled.",
			"Your site is suspended from 26 Dec 2026. Your data stays safe.",
		],
		"details_heading": "Plan details",
		"details": [
			f"Site: {SITE}",
			"Plan: Monthly, billed monthly",
			"Ended on: 26 Dec 2026",
			"Suspended from: 26 Dec 2026",
		],
		"items": [],
		"total": None,
		"button": ("Open dashboard", f"{b['web']}/customer", False),
		"closing": [f"If you change your mind, write to {b['inbox']} and we'll help you start again."],
	}
	emails = {
		"paid_reminder -7": money(
			f"Your {product} plan for {SITE} ends in 7 days",
			"RENEWAL DUE",
			"Your plan ends on 26 Dec 2026",
			[
				f"Your {product} plan for {SITE} ends on 26 Dec 2026, in 7 days. Renew it before then to keep your"
				" site running."
			],
			"Renew now",
		),
		"paid_reminder -1 online": money(
			f"Your {product} plan for {SITE} ends in 1 day",
			"RENEWAL DUE",
			"Your plan ends on 26 Dec 2026",
			[
				f"Your {product} plan for {SITE} ends on 26 Dec 2026, in 1 day. Renew it before then to keep your"
				" site running."
			],
			"Renew now",
		),
		"paid_expired 0": money(
			f"Your {product} plan for {SITE} has expired",
			"EXPIRED",
			"Your plan has expired",
			[
				f"Your {product} plan for {SITE} expired on 26 Dec 2026. Renew it before 2 Jan 2027 to keep your"
				" site. If it's still unpaid then, your site will be suspended. Your data stays safe."
			],
			"Pay now",
			"Suspension date: 2 Jan 2027",
		),
		"paid_expired 0 no suspend": money(
			f"Your {product} plan for {SITE} has expired",
			"EXPIRED",
			"Your plan has expired",
			[
				f"Your {product} plan for {SITE} expired on 26 Dec 2026. Please renew it to keep your site"
				" running."
			],
			"Pay now",
		),
		"first_due 0": money(
			f"Your {product} payment for {SITE} is due",
			"PENDING PAYMENT",
			"Your first payment is due",
			[due_today],
			"Pay now",
			"Suspension date: 2 Jan 2027",
		),
		"first_due 0 late no suspend": money(
			f"Your {product} payment for {SITE} is due",
			"PENDING PAYMENT",
			"Your first payment is due",
			[
				f"Your first payment for your {product} plan for {SITE} is due on 26 Dec 2026. Please pay to keep"
				" your site running."
			],
			"Pay now",
		),
		"first_due 0 no password online": money(
			f"Your {product} payment for {SITE} is due",
			"PENDING PAYMENT",
			"Your first payment is due",
			[due_today],
			"Pay now",
			"Suspension date: 2 Jan 2027",
			password=[brand_mail.pw_new(f"{b['web']}/reset-password?key=KEY", "24 hours")],
		),
		"first_due 0 recent key": money(
			f"Your {product} payment for {SITE} is due",
			"PENDING PAYMENT",
			"Your first payment is due",
			[due_today],
			"Pay now",
			"Suspension date: 2 Jan 2027",
			password=[
				"You haven't set a password yet. Use the link in our earlier email, or if it has expired, get a"
				f" new one with [Forgot password]({b['web']}/forgot-password)."
			],
		),
		"paid_warning 1": money(
			f"Reminder: pay before 2 Jan 2027 to keep {SITE} running",
			"OVERDUE",
			"Your payment is overdue",
			[expired, warning],
			"Pay overdue balance",
			"Suspension date: 2 Jan 2027",
		),
		"paid_warning 3 never paid": money(
			f"Reminder: pay before 2 Jan 2027 to keep {SITE} running",
			"OVERDUE",
			"Your payment is overdue",
			[first, warning],
			"Pay overdue balance",
			"Suspension date: 2 Jan 2027",
		),
		"paid_final 5": money(
			f"Final notice: {SITE} will be suspended on 7 Jan 2027",
			"FINAL NOTICE",
			f"{SITE} will be suspended on 7 Jan 2027",
			[expired, final],
			"Pay now",
			"Suspension date: 7 Jan 2027",
			tone="danger",
		),
		"paid_final 5 never paid online": money(
			f"Final notice: {SITE} will be suspended on 7 Jan 2027",
			"FINAL NOTICE",
			f"{SITE} will be suspended on 7 Jan 2027",
			[first, final],
			"Pay now",
			"Suspension date: 7 Jan 2027",
			tone="danger",
		),
		"suspended": money(
			f"Your site {SITE} is suspended",
			"SERVICE SUSPENDED",
			"Your site has been suspended",
			[
				f"Your {product} plan for {SITE} expired on 26 Dec 2026 and hasn't been paid, so your site is now"
				" suspended.",
				"Your data is safe. Pay and your site comes back.",
			],
			"Pay now to restore site",
			"Suspended on: 7 Jan 2027",
			tone="danger",
		),
		"suspended never paid": money(
			f"Your site {SITE} is suspended",
			"SERVICE SUSPENDED",
			"Your site has been suspended",
			[
				f"Your first payment for your {product} plan for {SITE} was due on 26 Dec 2026 and hasn't been"
				" paid, so your site is now suspended.",
				"Your data is safe. Pay and your site comes back.",
			],
			"Pay now to restore site",
			"Suspended on: 7 Jan 2027",
			tone="danger",
		),
		"canceled 0": cancelled,
		"canceled 0 no suspend": {
			**cancelled,
			"intro": cancelled["intro"][:1],
			"details": cancelled["details"][:3],
		},
		"trial_reminder -3": trial(
			f"Your {product} trial ends in 3 days",
			"TRIAL ENDING",
			"Your trial ends in 3 days",
			[f"The free trial for your site {SITE} ends on 26 Dec 2026, in 3 days.", paused("27 Dec 2026")],
			"Trial details",
			"Paused from: 27 Dec 2026",
		),
		"trial_reminder -1 no suspend": trial(
			f"Your {product} trial ends in 1 day",
			"TRIAL ENDING",
			"Your trial ends in 1 day",
			[
				f"The free trial for your site {SITE} ends on 26 Dec 2026, in 1 day.",
				"Choose a plan and pay to keep your site running.",
			],
			"Trial details",
		),
		"trial_reminder -1 ends today": trial(
			f"Your {product} trial ends today",
			"TRIAL ENDING",
			"Your trial ends today",
			[f"The free trial for your site {SITE} ends today.", paused("27 Dec 2026")],
			"Trial details",
			"Paused from: 27 Dec 2026",
		),
		"trial_reminder -1 late": trial(
			f"Your {product} trial has ended",
			"TRIAL ENDED",
			"Your trial has ended",
			[f"The free trial for your site {SITE} ended on 26 Dec 2026.", paused("29 Dec 2026")],
			"Trial details",
			"Paused from: 29 Dec 2026",
		),
		"trial_ended 0": trial(
			f"Your {product} trial has ended and {SITE} is paused",
			"TRIAL ENDED",
			f"Your trial has ended and {SITE} is paused",
			[
				f"The free trial for your site {SITE} ended on 26 Dec 2026, so your site is now paused.",
				"Your data is kept while it's paused. Choose a plan and pay to carry on where you left off.",
			],
			"Trial details",
			"Paused on: 27 Dec 2026",
		),
		"trial_archive_warning": trial(
			f"Your site {SITE} will be deleted on 25 Jan 2027",
			"DELETION SCHEDULED",
			f"{SITE} will be deleted on 25 Jan 2027",
			[
				f"Your site {SITE} is paused: its free trial ended on 26 Dec 2026 without payment.",
				"Unless you pay before 25 Jan 2027, the site and its data will be deleted on that day.",
			],
			"Site details",
			"Deletion date: 25 Jan 2027",
			tone="danger",
		),
		"trial_archived": {
			"subject": f"Your site {SITE} has been deleted",
			"label": "SITE DELETED",
			"tone": "neutral",
			"title": f"{SITE} has been deleted",
			"greeting": brand_mail.CONTACT,
			"intro": [
				f"Your site {SITE} was paused when its free trial ended on 26 Dec 2026 without payment. As we told"
				" you before, it was deleted on 25 Jan 2027, with its data."
			],
			"details_heading": "Site details",
			"details": [f"Site: {SITE}", "Last trial day: 26 Dec 2026", "Deleted on: 25 Jan 2027"],
			"items": [],
			"total": None,
			"button": None,
			"closing": [f"Thank you for {b['thanks']} {product}. You're welcome back any time."],
		},
	}
	return emails[case]


class RenewalEmailCase(brand_mail.BrandEmailCase):
	"""BrandEmailCase (products, the tbo switch on, growthx_web_url, frappe.sendmail patched, layout.send
	watched) with one monthly plan on each product: the same name and price, so both render the same email."""

	def setUp(self):
		super().setUp()
		for plan_id, product in ((GX_PLAN, brand_mail.APP), (DIRECT_PLAN, brand_mail.DIRECT)):
			frappe.get_doc(
				{
					"doctype": "GX Plan",
					"plan_id": plan_id,
					"product": product,
					"plan_name": "Monthly",
					"billing_interval": "month",
					"price": 1000,
					"gst_rate": 18,
					"gst_included": 1,
					"is_active": 1,
				}
			).insert()

	def _renewal_customer(self, slug: str, product: str, plan: str):
		"""(account, subscription, tenant) of a new customer with one site, at brand_mail.SITE, on `product`."""
		_, account = self._customer(slug, product, site=brand_mail.SITE)
		tenant = frappe.get_doc("GX Tenant", {"account": account.name})
		sub = frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": account.name,
				"plan": plan,
				"product": product,
				"tenant": tenant.name,
				"status": "active",
				"billing_interval": "month",
				"price": 1000,
				"gst_rate": 18,
				"current_period_end": PAID_UNTIL,
			}
		).insert(ignore_permissions=True)
		return account, sub, tenant

	def _prepare(self, case: str, account, sub) -> dict:
		"""The settings, password state and paid state of CASES[case]; its dates."""
		c = CASES[case]
		frappe.db.set_single_value("GX Billing Settings", "online_payments", int(c.online))
		user = account.user
		if c.password == "set":
			accounts.mark_has_password(user)
		else:
			accounts.mark_no_password(user)
			issued = now_datetime() if c.password == "recent" else None
			key = frappe.generate_hash() if issued else None
			frappe.db.set_value(
				"User",
				user,
				{"reset_password_key": key, "last_reset_password_key_generated_on": issued},
			)
		sub.current_period_end = PAID_UNTIL if c.paid else None
		return {
			name: getdate(value)
			for name, value in (
				("today", c.today),
				("due", c.due),
				("suspend", c.suspend),
				("archive", c.archive),
			)
			if value
		}

	def _send(self, case: str, account, sub, tenant) -> dict:
		"""renewal_emails.send for CASES[case]; the frappe.sendmail arguments."""
		c = CASES[case]
		dates = self._prepare(case, account, sub)
		self.sendmail.reset_mock()
		self.assertTrue(renewal_emails.send(sub, tenant, account, c.kind, c.stage, dates), case)
		kwargs = self._sent()
		self.assertEqual(kwargs["recipients"], [account.contact_email], case)
		self.assertIs(kwargs["now"], False, case)  # queued: Email Queue sends it
		self.assertEqual(
			(kwargs["reference_doctype"], kwargs["reference_name"]), ("GX Subscription", sub.name), case
		)
		return kwargs

	def assertGoldenRenewal(self, case: str, kwargs: dict, b: dict = GX):
		"""Exactly the copy deck's email for CASES[case], sent in the growthx layout with frappe.sendmail's
		layout arguments (no sender: the default outgoing Email Account; replies to GrowthX support)."""
		self.assertLayoutEmail(kwargs, "growthx", golden(case, b))
		self.assertEqual(sorted(kwargs), ARGUMENTS, case)


deck = brand_mail.deck


class TestGrowthXRenewalEmails(RenewalEmailCase):
	def test_growthx_renewal_emails_golden(self):
		"""A growthx account (a GrowthX app site) with the tbo switch on: every email is the copy deck's."""
		self.assertEqual({c.kind for c in CASES.values()}, set(renewal_emails._CONTENT))
		account, sub, tenant = self._renewal_customer("renewal-growthx", brand_mail.APP, GX_PLAN)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		for case in CASES:
			self.assertGoldenRenewal(case, self._send(case, account, sub, tenant))


class TestSwitchOffRenewal(RenewalEmailCase):
	def test_tbo_switch_off_renewal_is_growthx(self):
		"""Review Focus 5: with the switch off, a Direct-only account gets the GrowthX emails."""
		account, sub, tenant = self._renewal_customer("renewal-off", brand_mail.DIRECT, DIRECT_PLAN)
		self._switch(0)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		for case in CASES:
			self.assertGoldenRenewal(case, self._send(case, account, sub, tenant), GX_DIRECT)


# ---------------------------------------------------------------- Team Back Office


# The subjects a tbo account gets, verbatim (seven kinds' subjects name no product and are the same as GrowthX's).
TBO_SUBJECTS = {
	"paid_reminder -7": "Your TBO Cloud plan for acme-erp.example.com ends in 7 days",
	"paid_reminder -1 online": "Your TBO Cloud plan for acme-erp.example.com ends in 1 day",
	"paid_expired 0": "Your TBO Cloud plan for acme-erp.example.com has expired",
	"paid_expired 0 no suspend": "Your TBO Cloud plan for acme-erp.example.com has expired",
	"first_due 0": "Your TBO Cloud payment for acme-erp.example.com is due",
	"first_due 0 late no suspend": "Your TBO Cloud payment for acme-erp.example.com is due",
	"first_due 0 no password online": "Your TBO Cloud payment for acme-erp.example.com is due",
	"first_due 0 recent key": "Your TBO Cloud payment for acme-erp.example.com is due",
	"paid_warning 1": "Reminder: pay before 2 Jan 2027 to keep acme-erp.example.com running",
	"paid_warning 3 never paid": "Reminder: pay before 2 Jan 2027 to keep acme-erp.example.com running",
	"paid_final 5": "Final notice: acme-erp.example.com will be suspended on 7 Jan 2027",
	"paid_final 5 never paid online": "Final notice: acme-erp.example.com will be suspended on 7 Jan 2027",
	"suspended": "Your site acme-erp.example.com is suspended",
	"suspended never paid": "Your site acme-erp.example.com is suspended",
	"canceled 0": "Your TBO Cloud plan for acme-erp.example.com is cancelled",
	"canceled 0 no suspend": "Your TBO Cloud plan for acme-erp.example.com is cancelled",
	"trial_reminder -3": "Your TBO Cloud trial ends in 3 days",
	"trial_reminder -1 no suspend": "Your TBO Cloud trial ends in 1 day",
	"trial_reminder -1 ends today": "Your TBO Cloud trial ends today",
	"trial_reminder -1 late": "Your TBO Cloud trial has ended",
	"trial_ended 0": "Your TBO Cloud trial has ended and acme-erp.example.com is paused",
	"trial_archive_warning": "Your site acme-erp.example.com will be deleted on 25 Jan 2027",
	"trial_archived": "Your site acme-erp.example.com has been deleted",
}


class TestTboRenewalEmails(RenewalEmailCase):
	"""A Direct-only account with the switch on is `tbo`."""

	def setUp(self):
		super().setUp()
		self.account, self.sub, self.tenant = self._renewal_customer(
			"renewal-tbo", brand_mail.DIRECT, DIRECT_PLAN
		)
		self.assertEqual(brands.account_brand(self.account.name), "tbo")

	def assertTboRenewal(self, case: str, kwargs: dict):
		"""The leak rule for a renewal email to a tbo customer: no GrowthX anywhere; sent by Team Back Office
		with replies to its inbox; every link on the portal, or one of the layout's Team Back Office footer
		links (company, privacy policy, Contact us: a mailto: to the TBO inbox)."""
		for field in ("subject", "message"):
			text = kwargs[field].lower()
			self.assertNotIn("growthx", text, f"{case}: {field}")
			self.assertNotIn("tbogrowthx", text, f"{case}: {field}")
		self.assertEqual(kwargs["sender"], brand_mail.TBO_SENDER, case)
		self.assertEqual(kwargs["reply_to"], brand_mail.TBO_INBOX, case)
		self.assertEqual(sorted(kwargs), sorted([*ARGUMENTS, "sender"]), case)
		hrefs = re.findall(r'href="([^"]*)"', kwargs["message"])
		kind = CASES[case].kind
		if kind == "canceled":
			self.assertIn(f"{brand_mail.PORTAL}/customer", hrefs, case)
		elif kind != "trial_archived":
			self.assertIn(f"{brand_mail.PORTAL}/customer/billing", hrefs, case)
		for href in hrefs:
			self.assertTrue(
				href == brand_mail.PORTAL
				or href.startswith(brand_mail.PORTAL + "/")
				or href in brand_mail.TBO_FOOTER_LINKS,
				f"{case}: {href}",
			)

	def test_tbo_renewal_emails_no_growthx(self):
		self.assertEqual(set(TBO_SUBJECTS), set(CASES))
		for case in CASES:
			kwargs = self._send(case, self.account, self.sub, self.tenant)
			self.assertTboRenewal(case, kwargs)
			self.assertEqual(kwargs["subject"], TBO_SUBJECTS[case], case)
			# the same email as GrowthX's, but for the product name, inbox, links and the invoice line
			self.assertEqual(deck(self._email()), golden(case, TBO), case)
			self.assertLayoutEmail(kwargs, "tbo", golden(case, TBO))

	def test_tbo_renewal_wording(self):
		"""The sentences that name the product or the brand's inbox, and the set-password link that works on the
		portal."""
		self._send("trial_archived", self.account, self.sub, self.tenant)
		self.assertEqual(
			deck(self._email())["closing"], ["Thank you for using TBO Cloud. You're welcome back any time."]
		)
		self._send("paid_expired 0", self.account, self.sub, self.tenant)
		self.assertEqual(deck(self._email())["closing"], [brand_mail.pay_off("tbo")])
		self._send("canceled 0", self.account, self.sub, self.tenant)
		self.assertEqual(
			deck(self._email())["closing"],
			[f"If you change your mind, write to {brand_mail.TBO_INBOX} and we'll help you start again."],
		)
		message = self._send("first_due 0 recent key", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f'href="{brand_mail.PORTAL}/forgot-password"', message)
		message = self._send("first_due 0 no password online", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f'href="{brand_mail.PORTAL}/customer/billing"', message)
		key = re.search(rf'href="{brand_mail.PORTAL}/reset-password\?key=([0-9a-f]+)"', message).group(1)
		self.assertEqual(
			frappe.db.get_value("User", self.account.user, "reset_password_key"), sha256_hash(key)
		)

	def test_tbo_renewal_product_name_setting(self):
		"""Review Focus 5: the product name comes from the tbo brand's setting (GX Brand → Product name), in the
		subject, the text and the invoice line, with no code change."""
		frappe.db.set_value("GX Brand", "tbo", "product_name", "Acme Cloud")
		self._send("trial_archived", self.account, self.sub, self.tenant)
		self.assertEqual(
			deck(self._email())["closing"], ["Thank you for using Acme Cloud. You're welcome back any time."]
		)
		kwargs = self._send("paid_expired 0", self.account, self.sub, self.tenant)
		self.assertEqual(kwargs["subject"], "Your Acme Cloud plan for acme-erp.example.com has expired")
		expired = deck(self._email())
		self.assertTrue(
			expired["intro"][0].startswith("Your Acme Cloud plan for acme-erp.example.com expired")
		)
		self.assertEqual(expired["items"][0][0], "Acme Cloud, Monthly plan (1 month)")


class TestRecentPasswordWindow(RenewalEmailCase):
	"""renewal-first-due without a password (copy deck S-PW-RECENT, controller ruling 15 Dec): a stored key is
	recent, so no new key is issued, only within the link lifetime the email states (F-LINK-LIFE: System
	Settings reset_password_link_expiry_duration seconds, or 24 hours when that is 0). An older key has
	expired: a new key is stored and S-PW-NEW carries its link."""

	def test_a_stored_key_is_recent_only_within_the_link_lifetime(self):
		account, sub, tenant = self._renewal_customer("renewal-window", brand_mail.APP, GX_PLAN)
		accounts.mark_no_password(account.user)
		sub.current_period_end = None  # the first payment
		dates = {
			"today": getdate("2026-12-26"),
			"due": getdate("2026-12-26"),
			"suspend": getdate("2027-01-02"),
		}
		for seconds, issued_ago, recent in (
			(1200, 1100, True),
			(1200, 1300, False),
			(0, 23 * 3600, True),  # 0: 24 hours
			(0, 25 * 3600, False),
		):
			with self.subTest(seconds=seconds, issued_ago=issued_ago):
				self.link_seconds = seconds
				old = sha256_hash(frappe.generate_hash())
				frappe.db.set_value(
					"User",
					account.user,
					{
						"reset_password_key": old,
						"last_reset_password_key_generated_on": now_datetime()
						- timedelta(seconds=issued_ago),
					},
				)
				self.assertTrue(renewal_emails.send(sub, tenant, account, "first_due", 0, dates))
				email = self._email()
				stored = frappe.db.get_value("User", account.user, "reset_password_key")
				if recent:
					self.assertEqual(deck(email)["closing"][0], brand_mail.pw_recent("growthx"))
					self.assertEqual(stored, old)  # the earlier link still works
					self.assertNotIn("reset-password?key=", self._sent()["message"])
				else:
					lifetime = "20 minutes" if seconds else "24 hours"
					self.assertEqual(
						deck(email)["closing"][0],
						brand_mail.pw_new(f"{brand_mail.WEB['growthx']}/reset-password?key=KEY", lifetime),
					)
					key = re.search(r"reset-password\?key=([0-9a-f]+)", str(email.closing[0])).group(1)
					self.assertNotEqual(stored, old)
					self.assertEqual(stored, sha256_hash(key))  # the new link is the stored key


class TestRenewalEmailsQueued(RenewalEmailCase):
	"""Through the real frappe.sendmail, from a test outgoing Email Account (rolled back): each kind queues one
	Email Queue row with the copy deck's subject, the brand's layout (its images inline), the brand's sender and
	Reply-To its support inbox. Nothing is ever sent."""

	def setUp(self):
		super().setUp()
		self.mail.stop()  # the real frappe.sendmail
		frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": "Renewal Email Test",
				"email_id": "noreply@renewal-test.example.com",
				"enable_outgoing": 1,
				"default_outgoing": 1,
				"smtp_server": "smtp.renewal-test.example.com",
				"awaiting_password": 1,
			}
		).insert(ignore_permissions=True)
		self._forget_email_accounts()

	def tearDown(self):
		super().tearDown()
		self._forget_email_accounts()

	def _forget_email_accounts(self):
		"""Frappe caches the outgoing account per request; the rollback doesn't reset it."""
		if hasattr(frappe.local, "outgoing_email_account"):
			del frappe.local.outgoing_email_account

	def _queued(self, case: str, account, sub, tenant):
		"""renewal_emails.send for CASES[case] through the real sendmail: the one Email Queue row's MIME
		message."""
		c = CASES[case]
		dates = self._prepare(case, account, sub)
		before = set(frappe.get_all("Email Queue", pluck="name"))
		self.assertTrue(renewal_emails.send(sub, tenant, account, c.kind, c.stage, dates), case)
		new = sorted(set(frappe.get_all("Email Queue", pluck="name")) - before)
		self.assertEqual(len(new), 1, case)
		row = frappe.db.get_value(
			"Email Queue", new[0], ["message", "reference_doctype", "reference_name"], as_dict=True
		)
		self.assertEqual((row.reference_doctype, row.reference_name), ("GX Subscription", sub.name), case)
		return email_lib.message_from_string(row.message, policy=policy.default)

	def _parts(self, message) -> tuple[str, str, int]:
		"""(html, plain text, number of inline images) of a queued message."""
		html = text = None
		images = 0
		for part in message.walk():
			kind = part.get_content_type()
			if kind == "text/html":
				html = part.get_content()
			elif kind == "text/plain":
				text = part.get_content()
			elif part["Content-ID"]:
				images += 1
		return html, text, images

	def test_each_kind_queues_one_email_in_the_brand_layout(self):
		one_per_kind = {}
		for case, c in CASES.items():
			one_per_kind.setdefault(c.kind, case)
		self.assertEqual(set(one_per_kind), set(renewal_emails.KINDS))
		for brand, (slug, product, plan), b in (
			("growthx", ("queued-gx", brand_mail.APP, GX_PLAN), GX),
			("tbo", ("queued-tbo", brand_mail.DIRECT, DIRECT_PLAN), TBO),
		):
			account, sub, tenant = self._renewal_customer(slug, product, plan)
			self.assertEqual(brands.account_brand(account.name), brand)
			values = brands.settings(brand)
			for case in one_per_kind.values():
				expected = golden(case, b)
				message = self._queued(case, account, sub, tenant)
				html, text, images = self._parts(message)
				self.assertEqual(str(message["Subject"]), expected["subject"], case)
				self.assertEqual(str(message["Reply-To"]), values.support_email, case)
				if brand == "tbo":
					self.assertEqual(str(message["From"]), brand_mail.TBO_SENDER, case)
				else:
					self.assertEqual(
						message["From"].addresses[0].addr_spec, "noreply@renewal-test.example.com", case
					)
				# the layout: its label, title and footer line, with the brand's images inline
				seen = " ".join(text.split())
				for part in (expected["label"], expected["title"], values.email_footer):
					self.assertIn(part, html_lib.unescape(html), f"{case}: {part}")
					self.assertIn(part, seen, f"{case}: {part}")
				self.assertEqual(images, len(layout.images(brand)), case)  # tbo's social icons too
				if brand == "tbo":
					for content in (str(message["Subject"]), html, text):
						self.assertNotIn("growthx", content.lower(), case)

	def test_desk_edit_of_the_tbo_product_name(self):
		"""Review Focus 5: a desk edit of the tbo GX Brand's Product name shows in the next renewal email, with
		no code change."""
		account, sub, tenant = self._renewal_customer("queued-acme", brand_mail.DIRECT, DIRECT_PLAN)
		frappe.db.set_value("GX Brand", "tbo", "product_name", "Acme Cloud")
		message = self._queued("paid_expired 0", account, sub, tenant)
		_, text, _ = self._parts(message)
		self.assertEqual(str(message["Subject"]), f"Your Acme Cloud plan for {SITE} has expired")
		seen = " ".join(text.split())
		self.assertIn(f"Your Acme Cloud plan for {SITE} expired on 26 Dec 2026.", seen)
		self.assertIn("Acme Cloud, Monthly plan (1 month)", seen)
		self.assertNotIn("TBO Cloud", seen)


# ---------------------------------------------------------------- the renewal email builders


def _money(brand: str, **values) -> dict:
	"""A money email's keyword arguments: the deck's realistic sample for the brand."""
	return {"name": brand_mail.NAME, **brand_mail.SAMPLE[brand], "due_date": "26 Dec 2026", **values}


def _trial(brand: str, **values) -> dict:
	"""A trial email's keyword arguments: the deck's sample (last trial day 18 Dec 2026)."""
	sample = {k: v for k, v in brand_mail.SAMPLE[brand].items() if k != "item"}
	return {"name": brand_mail.NAME, **sample, "due_date": "18 Dec 2026", **values}


class TestRenewalEmailBuilders(brand_mail.BuilderCase):
	"""Each renewal builder against the copy deck, in both brands, with the deck's sample values; every
	variant (online payment off, never paid, no suspension day, trial n > 0, n = 0 and n < 0)."""

	def money(
		self, brand, subject, label, title, intro, pay, *rows, tone="attention", online=True, password=()
	):
		sample, url = brand_mail.SAMPLE[brand], f"{brand_mail.WEB[brand]}/customer/billing"
		return {
			"subject": subject,
			"label": label,
			"tone": tone,
			"title": title,
			"greeting": brand_mail.NAME,
			"intro": intro,
			"details_heading": "Payment details",
			"details": [*brand_mail.money_rows(sample, "26 Dec 2026"), *rows],
			**brand_mail.money_items(sample),
			"button": (pay, url, True) if online else ("Open billing page", url, False),
			"closing": [*password, brand_mail.PAY_ON if online else brand_mail.pay_off(brand)],
		}

	def trial(self, brand, subject, label, title, intro, heading, *rows, tone="attention", online=True):
		sample, url = brand_mail.SAMPLE[brand], f"{brand_mail.WEB[brand]}/customer/billing"
		return {
			"subject": subject,
			"label": label,
			"tone": tone,
			"title": title,
			"greeting": brand_mail.NAME,
			"intro": intro,
			"details_heading": heading,
			"details": [
				f"Site: {sample['site']}",
				f"Trial plan: {sample['plan_name']}, {sample['billing']}",
				f"Price: {sample['price']}",
				"Last trial day: 18 Dec 2026",
				*rows,
			],
			"items": [],
			"total": None,
			"button": ("Choose a plan", url, True) if online else ("Open billing page", url, False),
			"closing": [brand_mail.PAY_ON_PLAN if online else brand_mail.pay_off(brand)],
		}

	def assertOffline(self, email, brand):
		"""Rendered with online payment off (spec 6.2): a teal button, S-PAY-OFF, no promise of a later
		email."""
		html = layout.render(brand, email)
		self.assertIn(f'align="center" bgcolor="{layout.DARK_TEAL}"', html)
		self.assertNotIn(f'align="center" bgcolor="{layout.ORANGE}"', html)
		text = brand_mail.lines(email, brand)
		self.assertIn(brand_mail.pay_off(brand), text)
		self.assertIn("Open billing page", text)
		self.assertNotIn("email you", " ".join(text))

	def test_renewal_paid_reminder(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]

			def reminder(n, online=True, brand=brand, site=site, product=product):
				return self.money(
					brand,
					f"Your {product} plan for {site} ends in {n}",
					"RENEWAL DUE",
					"Your plan ends on 26 Dec 2026",
					[
						f"Your {product} plan for {site} ends on 26 Dec 2026, in {n}. Renew it before then to keep"
						" your site running."
					],
					"Renew now",
					online=online,
				)

			self.assertDeck(
				billing.renewal_paid_reminder(brand, **_money(brand, n=3), online=True),
				reminder("3 days"),
				brand,
			)
			off = billing.renewal_paid_reminder(brand, **_money(brand, n=3), online=False)
			self.assertDeck(off, reminder("3 days", online=False), brand)
			self.assertOffline(off, brand)
			self.assertDeck(
				billing.renewal_paid_reminder(brand, **_money(brand, n=1), online=True),
				reminder("1 day"),
				brand,
			)
			# never paid (no current_period_end): the first payment, which nothing "renews"
			first = billing.renewal_paid_reminder(
				brand, **_money(brand, n=7), first_payment=True, online=True
			)
			self.assertDeck(
				first,
				self.money(
					brand,
					f"Your {product} payment for {site} is due in 7 days",
					"PENDING PAYMENT",
					"Your first payment is due on 26 Dec 2026",
					[
						f"Your first payment for your {product} plan for {site} is due on 26 Dec 2026, in 7 days."
						" Please pay before then to keep your site running."
					],
					"Pay now",
				),
				brand,
			)
			for email in (first, off):  # nothing renews by itself (6.6 item 7)
				self.assertNotIn("renews", " ".join(brand_mail.lines(email, brand)).lower())

	def test_renewal_paid_expired(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			expected = self.money(
				brand,
				f"Your {product} plan for {site} has expired",
				"EXPIRED",
				"Your plan has expired",
				[
					f"Your {product} plan for {site} expired on 26 Dec 2026. Renew it before 2 Jan 2027 to keep your"
					" site. If it's still unpaid then, your site will be suspended. Your data stays safe."
				],
				"Pay now",
				"Suspension date: 2 Jan 2027",
			)
			values = _money(brand, suspend_date="2 Jan 2027")
			self.assertDeck(billing.renewal_paid_expired(brand, **values, online=True), expected, brand)
			off = billing.renewal_paid_expired(brand, **values, online=False)
			self.assertDeck(
				off,
				{
					**expected,
					"button": ("Open billing page", expected["button"][1], False),
					"closing": [brand_mail.pay_off(brand)],
				},
				brand,
			)
			self.assertOffline(off, brand)
			# suspend_sites off: no suspension day named
			self.assertDeck(
				billing.renewal_paid_expired(brand, **_money(brand, suspend_date=None), online=True),
				{
					**expected,
					"intro": [
						f"Your {product} plan for {site} expired on 26 Dec 2026. Please renew it to keep your site"
						" running."
					],
					"details": expected["details"][:4],
				},
				brand,
			)

	def test_renewal_first_due(self):
		for brand in brands.BRANDS:
			site, product, web = (
				brand_mail.SAMPLE[brand]["site"],
				brand_mail.PRODUCT[brand],
				brand_mail.WEB[brand],
			)
			due_today = (
				f"Your first payment for your {product} plan for {site} is due today. Please pay before 2 Jan 2027"
				" to keep your site running. If it's still unpaid then, your site will be suspended. Your data"
				" stays safe."
			)

			def first_due(
				intro=due_today, *rows, online=True, password=(), brand=brand, product=product, site=site
			):
				return self.money(
					brand,
					f"Your {product} payment for {site} is due",
					"PENDING PAYMENT",
					"Your first payment is due",
					[intro],
					"Pay now",
					*rows,
					online=online,
					password=password,
				)

			suspends = "Suspension date: 2 Jan 2027"
			values = _money(brand, when_due="today", suspend_date="2 Jan 2027")
			self.assertDeck(
				billing.renewal_first_due(brand, **values, online=True), first_due(due_today, suspends), brand
			)
			off = billing.renewal_first_due(brand, **values, online=False)
			self.assertDeck(off, first_due(due_today, suspends, online=False), brand)
			self.assertOffline(off, brand)
			# late, suspend_sites off
			self.assertDeck(
				billing.renewal_first_due(
					brand, **_money(brand, when_due="on 26 Dec 2026", suspend_date=None), online=True
				),
				first_due(
					f"Your first payment for your {product} plan for {site} is due on 26 Dec 2026. Please pay to"
					" keep your site running."
				),
				brand,
			)
			# no password: a new key (S-PW-NEW), or one issued within the link lifetime (S-PW-RECENT)
			link = f"{web}/reset-password?key=KEY"
			new_key = billing.renewal_first_due(
				brand, **values, password_link=link, link_lifetime="24 hours", online=True
			)
			self.assertDeck(
				new_key, first_due(due_today, suspends, password=[brand_mail.pw_new(link, "24 hours")]), brand
			)
			self.assertIn(f'href="{link}"', layout.render(brand, new_key))
			recent = billing.renewal_first_due(brand, **values, password_recent=True, online=False)
			self.assertDeck(
				recent,
				first_due(due_today, suspends, online=False, password=[brand_mail.pw_recent(brand)]),
				brand,
			)
			self.assertIn(f'href="{web}/forgot-password"', layout.render(brand, recent))

	def test_renewal_paid_warning_and_final(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			expired = f"Your {product} plan for {site} expired on 26 Dec 2026."
			first = f"Your first payment for your {product} plan for {site} was due on 26 Dec 2026."
			values = _money(brand, suspend_date="2 Jan 2027")
			warning = (
				"Your site will be suspended on 2 Jan 2027 unless you pay before then. Your data stays safe."
			)
			final = (
				"This is our final notice. Unless you pay before 2 Jan 2027, your site will be suspended on that"
				" day. Your data stays safe, and your site comes back when you pay."
			)
			for builder, subject, label, tone, title, second, pay in (
				(
					billing.renewal_paid_warning,
					f"Reminder: pay before 2 Jan 2027 to keep {site} running",
					"OVERDUE",
					"attention",
					"Your payment is overdue",
					warning,
					"Pay overdue balance",
				),
				(
					billing.renewal_paid_final,
					f"Final notice: {site} will be suspended on 2 Jan 2027",
					"FINAL NOTICE",
					"danger",
					f"{site} will be suspended on 2 Jan 2027",
					final,
					"Pay now",
				),
			):
				for first_payment, online in ((False, True), (True, True), (False, False)):
					email = builder(brand, **values, first_payment=first_payment, online=online)
					self.assertDeck(
						email,
						self.money(
							brand,
							subject,
							label,
							title,
							[first if first_payment else expired, second],
							pay,
							"Suspension date: 2 Jan 2027",
							tone=tone,
							online=online,
						),
						f"{brand} {builder.__name__} {first_payment} {online}",
					)
					if not online:
						self.assertOffline(email, brand)

	def test_renewal_suspended(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			back = "Your data is safe. Pay and your site comes back."
			for first_payment, online in ((False, True), (True, False)):
				first = (
					f"Your first payment for your {product} plan for {site} was due on 26 Dec 2026 and hasn't been"
					" paid, so your site is now suspended."
				)
				expired = (
					f"Your {product} plan for {site} expired on 26 Dec 2026 and hasn't been paid, so your site is"
					" now suspended."
				)
				email = billing.renewal_suspended(
					brand, **_money(brand, today="2 Jan 2027"), first_payment=first_payment, online=online
				)
				self.assertDeck(
					email,
					self.money(
						brand,
						f"Your site {site} is suspended",
						"SERVICE SUSPENDED",
						"Your site has been suspended",
						[first if first_payment else expired, back],
						"Pay now to restore site",
						"Suspended on: 2 Jan 2027",
						tone="danger",
						online=online,
					),
					brand,
				)
		# the worst case: the account's name, the longest site, a long yearly plan; never paid, online off
		worst = billing.renewal_suspended(
			"tbo",
			name=brand_mail.WORST_NAME,
			site="sree-lakshmi-narasimha-agro-exports-cold-storage.tbo365.io",
			plan_name="Annual Enterprise with Priority Support",
			billing="billed yearly",
			price="₹ 59,999.00 incl. GST",
			item="TBO Cloud, Annual Enterprise with Priority Support plan (1 year)",
			due_date="26 Dec 2026",
			today="2 Jan 2027",
			first_payment=True,
			online=False,
		)
		self.assertIn(f"Hello {brand_mail.WORST_NAME},", brand_mail.lines(worst, "tbo"))
		self.assertOffline(worst, "tbo")

	def test_renewal_canceled(self):
		for brand in brands.BRANDS:
			sample, product = brand_mail.SAMPLE[brand], brand_mail.PRODUCT[brand]
			site = sample["site"]
			values = {
				"name": brand_mail.NAME,
				"site": site,
				"plan_name": sample["plan_name"],
				"billing": sample["billing"],
				"due_date": "26 Dec 2026",
			}
			expected = {
				"subject": f"Your {product} plan for {site} is cancelled",
				"label": "CANCELLED",
				"tone": "neutral",
				"title": "Your plan is cancelled",
				"greeting": brand_mail.NAME,
				"intro": [
					f"As you asked, your {product} plan for {site} ended on 26 Dec 2026 and is now cancelled.",
					"Your site is suspended from 26 Dec 2026. Your data stays safe.",
				],
				"details_heading": "Plan details",
				"details": [
					f"Site: {site}",
					f"Plan: {sample['plan_name']}, {sample['billing']}",
					"Ended on: 26 Dec 2026",
					"Suspended from: 26 Dec 2026",
				],
				"items": [],
				"total": None,
				"button": ("Open dashboard", f"{brand_mail.WEB[brand]}/customer", False),
				"closing": [
					f"If you change your mind, write to {brand_mail.INBOX[brand]} and we'll help you start again."
				],
			}
			email = billing.renewal_canceled(brand, **values, suspend_date="26 Dec 2026")
			self.assertDeck(email, expected, brand)
			self.assertNotIn("/customer/billing", layout.render(brand, email))  # nothing to pay (6.6 item 10)
			self.assertDeck(
				billing.renewal_canceled(brand, **values, suspend_date=None),
				{**expected, "intro": expected["intro"][:1], "details": expected["details"][:3]},
				brand,
			)

	def test_renewal_trial_reminder(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			paused = (
				"Choose a plan and pay to keep your site running. If you don't, your site is paused from 19 Dec 2026"
				" until you do. Your data is kept while it's paused."
			)
			values = _trial(brand, pause_date="19 Dec 2026")
			pause_row = "Paused from: 19 Dec 2026"
			for n, subject, label, title, first in (
				(
					3,
					f"Your {product} trial ends in 3 days",
					"TRIAL ENDING",
					"Your trial ends in 3 days",
					f"The free trial for your site {site} ends on 18 Dec 2026, in 3 days.",
				),
				(
					1,
					f"Your {product} trial ends in 1 day",
					"TRIAL ENDING",
					"Your trial ends in 1 day",
					f"The free trial for your site {site} ends on 18 Dec 2026, in 1 day.",
				),
				(  # the last day: "ends today" in the subject and the body (6.6 item 8)
					0,
					f"Your {product} trial ends today",
					"TRIAL ENDING",
					"Your trial ends today",
					f"The free trial for your site {site} ends today.",
				),
				(  # the job ran late
					-1,
					f"Your {product} trial has ended",
					"TRIAL ENDED",
					"Your trial has ended",
					f"The free trial for your site {site} ended on 18 Dec 2026.",
				),
			):
				expected = self.trial(
					brand, subject, label, title, [first, paused], "Trial details", pause_row
				)
				self.assertDeck(
					billing.renewal_trial_reminder(brand, **values, n=n, online=True),
					expected,
					f"{brand} {n}",
				)
			off = billing.renewal_trial_reminder(brand, **values, n=3, online=False)
			self.assertDeck(
				off,
				self.trial(
					brand,
					f"Your {product} trial ends in 3 days",
					"TRIAL ENDING",
					"Your trial ends in 3 days",
					[f"The free trial for your site {site} ends on 18 Dec 2026, in 3 days.", paused],
					"Trial details",
					pause_row,
					online=False,
				),
				brand,
			)
			self.assertOffline(off, brand)
			# no pause day (suspend_sites off)
			self.assertDeck(
				billing.renewal_trial_reminder(brand, **_trial(brand, pause_date=None), n=3, online=True),
				self.trial(
					brand,
					f"Your {product} trial ends in 3 days",
					"TRIAL ENDING",
					"Your trial ends in 3 days",
					[
						f"The free trial for your site {site} ends on 18 Dec 2026, in 3 days.",
						"Choose a plan and pay to keep your site running.",
					],
					"Trial details",
				),
				brand,
			)

	def test_renewal_trial_ended(self):
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			for online in (True, False):
				email = billing.renewal_trial_ended(
					brand, **_trial(brand, today="19 Dec 2026"), online=online
				)
				self.assertDeck(
					email,
					self.trial(
						brand,
						f"Your {product} trial has ended and {site} is paused",
						"TRIAL ENDED",
						f"Your trial has ended and {site} is paused",
						[
							f"The free trial for your site {site} ended on 18 Dec 2026, so your site is now paused.",
							"Your data is kept while it's paused. Choose a plan and pay to carry on where you left off.",
						],
						"Trial details",
						"Paused on: 19 Dec 2026",
						online=online,
					),
					brand,
				)

	def test_renewal_trial_archive_warning(self):
		for brand in brands.BRANDS:
			site = brand_mail.SAMPLE[brand]["site"]
			for online in (True, False):
				email = billing.renewal_trial_archive_warning(
					brand, **_trial(brand, archive_date="18 Jan 2027"), online=online
				)
				self.assertDeck(
					email,
					self.trial(
						brand,
						f"Your site {site} will be deleted on 18 Jan 2027",
						"DELETION SCHEDULED",
						f"{site} will be deleted on 18 Jan 2027",
						[
							f"Your site {site} is paused: its free trial ended on 18 Dec 2026 without payment.",
							"Unless you pay before 18 Jan 2027, the site and its data will be deleted on that day.",
						],
						"Site details",
						"Deletion date: 18 Jan 2027",
						tone="danger",
						online=online,
					),
					brand,
				)
				# "trial", never "trial or plan"; nothing claims the data can't be recovered
				text = " ".join(brand_mail.lines(email, brand))
				self.assertNotIn("trial or plan", text)
				self.assertNotIn("recovered", text)

	def test_renewal_trial_archived(self):
		for brand, thanks in (
			("growthx", "Thank you for trying GrowthX."),
			("tbo", "Thank you for using TBO Cloud."),
		):
			site = brand_mail.SAMPLE[brand]["site"]
			email = billing.renewal_trial_archived(
				brand, name=brand_mail.NAME, site=site, due_date="18 Dec 2026", today="18 Jan 2027"
			)
			self.assertDeck(
				email,
				{
					"subject": f"Your site {site} has been deleted",
					"label": "SITE DELETED",
					"tone": "neutral",
					"title": f"{site} has been deleted",
					"greeting": brand_mail.NAME,
					"intro": [
						f"Your site {site} was paused when its free trial ended on 18 Dec 2026 without payment. As we"
						" told you before, it was deleted on 18 Jan 2027, with its data."
					],
					"details_heading": "Site details",
					"details": [f"Site: {site}", "Last trial day: 18 Dec 2026", "Deleted on: 18 Jan 2027"],
					"items": [],
					"total": None,
					"button": None,
					"closing": [f"{thanks} You're welcome back any time."],
				},
				brand,
			)
			self.assertNotIn(
				"/customer/billing", layout.render(brand, email)
			)  # no billing link (6.6 item 10)

	def test_renewal_reactivated(self):
		"""Added 16 Dec, wording approved by Arun: the site is running again, in both brands; the trial variant;
		no date row when there is no date; nothing to pay, so no billing link."""
		for brand in brands.BRANDS:
			site, product = brand_mail.SAMPLE[brand]["site"], brand_mail.PRODUCT[brand]
			values = {
				"name": brand_mail.NAME,
				"site": site,
				"site_url": f"https://{site}",
				"plan_name": brand_mail.SAMPLE[brand]["plan_name"],
			}
			expected = {
				"subject": f"Your site {site} is running again",
				"label": "ACTIVE",
				"tone": "success",  # the payment receipt's
				"title": "Your site is back",
				"greeting": brand_mail.NAME,
				"intro": [
					f"Your {product} plan for {site} is active again, and your site is running. Your data is just as"
					" you left it."
				],
				"details_heading": None,
				"details": [
					f"Site: {site}",
					f"Plan: {brand_mail.SAMPLE[brand]['plan_name']}",
					"Active until: 4 Feb 2027",
				],
				"items": [],
				"total": None,
				"button": ("Open my site", f"https://{site}", False),
				"closing": [f"If anything here looks wrong, write to {brand_mail.INBOX[brand]}."],  # S-HELP
			}
			email = billing.renewal_reactivated(brand, **values, until="4 Feb 2027")
			self.assertDeck(email, expected, brand)
			html = layout.render(brand, email)
			self.assertNotIn("/customer/billing", html)
			self.assertIn('bgcolor="#e3f4ec"', html)  # the receipt's green label
			self.assertIn("Hello Priya Nair,", brand_mail.lines(email, brand))
			if brand == "tbo":
				self.assertNotIn("growthx", html.lower())

			trial = billing.renewal_reactivated(brand, **values, until="18 Dec 2026", trial=True)
			self.assertDeck(
				trial,
				{
					**expected,
					"intro": [
						f"Your {product} trial for {site} is active again, and your site is running. Your data is just"
						" as you left it."
					],
					"details": [*expected["details"][:2], "Trial ends: 18 Dec 2026"],
				},
				brand,
			)
			# no period end (a lifetime plan, a day already past): the row is left out; no address: no button
			bare = billing.renewal_reactivated(brand, **{**values, "site_url": None}, until=None)
			self.assertDeck(bare, {**expected, "details": expected["details"][:2], "button": None}, brand)


# ---------------------------------------------------------------- R6: a Direct customer's plan errors


class TestDirectPlanErrorsBrand(RenewalEmailCase):
	"""direct.require_assigned_plan's two messages, which only Direct customers get, name their brand."""

	def _error(self, account, plan: str) -> ApiError:
		with self.assertRaises(ApiError) as caught:
			direct.require_assigned_plan(account.name, frappe.get_doc("GX Plan", plan))
		return caught.exception

	def _assert_errors(self, account, sub, name: str):
		"""Paying another plan of the product, then paying after billing ended: status, code, message."""
		error = self._error(account, brand_mail.PLAN)  # another plan of the Direct product
		self.assertEqual(
			(error.status, error.code, error.message, error.fields),
			(
				422,
				"invalid_plan",
				f"Your plan is set by {name}. Please contact us to change it.",
				{"planId": "Not your plan."},
			),
		)
		frappe.db.set_value("GX Subscription", sub.name, "status", "canceled")
		error = self._error(account, DIRECT_PLAN)
		self.assertEqual(
			(error.status, error.code, error.message),
			(409, "invalid_transition", f"Your billing has ended. Please contact {name}."),
		)

	def test_tbo_direct_plan_errors_name_team_back_office(self):
		account, sub, _ = self._renewal_customer("plan-tbo", brand_mail.DIRECT, DIRECT_PLAN)
		self.assertEqual(brands.account_brand(account.name), "tbo")
		self.assertIsNone(direct.require_assigned_plan(account.name, frappe.get_doc("GX Plan", DIRECT_PLAN)))
		self._assert_errors(account, sub, "Team Back Office")

	def test_growthx_direct_plan_errors_unchanged(self):
		"""Exactly today's messages: a Direct-only account with the switch off, and an account that also has a
		GrowthX app site with the switch on."""
		account, sub, _ = self._renewal_customer("plan-off", brand_mail.DIRECT, DIRECT_PLAN)
		self._switch(0)
		self._assert_errors(account, sub, "GrowthX")
		self._switch(1)
		account, sub, _ = self._renewal_customer("plan-mixed", brand_mail.DIRECT, DIRECT_PLAN)
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": account.name,
				"product": brand_mail.APP,
				"origin": "provisioned",
				"subdomain": "brand-renewal-" + frappe.generate_hash(length=10),
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		self._assert_errors(account, sub, "GrowthX")
