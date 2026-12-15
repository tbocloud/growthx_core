"""Brand-aware renewal and trial emails (growthx_core.billing.renewal_emails).

CASES covers every kind in renewal_emails._CONTENT at the stages the renewal job sends it, and every branch
of its wording: with and without a suspension day, a plan paid before or never paid, online payment on or
off, and the first-due email's password links. The GrowthX golden checks pin today's exact subject and
message for a growthx account, and for a Direct-only account while the tbo switch is off. For a tbo account
every one comes from Team Back Office (sender, reply-to, support inbox and portal links only) and names
TBO Cloud, the product, where GrowthX's names its plan, payment or trial.
frappe.sendmail is patched: nothing is ever sent."""

import re
from typing import NamedTuple

import frappe
from frappe.utils import getdate, now_datetime, sha256_hash

from growthx_core import accounts, brands, direct
from growthx_core.api.v1._core import ApiError
from growthx_core.billing import renewal_emails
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
	password: str = "set"  # set; none (a new set-password key is sent); recent (a key from the last 24 hours)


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

# ---------------------------------------------------------------- today's GrowthX emails

# frappe.sendmail's arguments today: no sender (the default outgoing Email Account) and no reply-to.
GX_ARGUMENTS = ["message", "now", "recipients", "reference_doctype", "reference_name", "subject"]
WHAT = "<b>acme-erp.example.com</b> (Monthly, ₹ 1,000.00 incl. GST)"
HELLO = "<p>Hello Acme Traders,</p>"
OFFLINE = (
	"<p>Online payment isn't open yet. We'll email you when it is. Questions:"
	' <a href="mailto:support@tbogrowthx.com">support@tbogrowthx.com</a></p>'
)
ONLINE = (
	'<p><a href="https://tbogrowthx.com/customer/billing">Open your billing page</a>, sign in and press'
	" <b>Pay now</b>. You pay securely on PayU with a card, UPI or net banking.</p>"
)
BILLING_PAGE = (
	'<p>Your billing page: <a href="https://tbogrowthx.com/customer/billing">'
	"https://tbogrowthx.com/customer/billing</a></p>"
)
SUSPENDED_ON = "<p>Your site will be suspended on <b>2 Jan 2027</b> unless you pay before then. Your data stays safe.</p>"
FINAL_NOTICE = (
	"<p>This is the final notice: unless you pay, your site is suspended on <b>7 Jan 2027</b>, from 00:00"
	" India time. Your data stays safe, and the site comes back as soon as you pay.</p>"
)
NOW_SUSPENDED = (
	"<p>Because it has not been paid, your site is now suspended. Your data is safe: pay and the site comes"
	" back.</p>"
)
EXPIRED = f"<p>Your plan for {WHAT} expired on <b>26 Dec 2026</b>.</p>"
WAS_DUE = f"<p>Your payment for {WHAT} was due on <b>26 Dec 2026</b>.</p>"
DUE_TODAY = (
	f"<p>Your payment for {WHAT} is due today. Please pay before <b>2 Jan 2027</b> to keep your site running:"
	" if it is still unpaid then, the site is suspended. Your data stays safe.</p>"
)
CANCELLED = f"<p>As you asked, your plan for {WHAT} ended on <b>26 Dec 2026</b> and is now cancelled.</p>"
START_AGAIN = (
	'<p>If you change your mind, write to <a href="mailto:support@tbogrowthx.com">support@tbogrowthx.com</a>'
	" and we will help you start again.</p>"
)
PAUSED_FROM = (
	"<p>Choose a plan and pay to keep your site running: from <b>{}</b> it is paused until you do. Your data"
	" stays safe.</p>"
)

# CASES -> (subject, message), set-password keys as KEY
GOLDEN = {
	"paid_reminder -7": (
		"Your GrowthX plan for acme-erp.example.com renews in 7 days",
		HELLO
		+ f"<p>Your plan for {WHAT} renews on <b>26 Dec 2026</b>, in 7 days. Renew now to keep your site"
		" running.</p>" + OFFLINE + BILLING_PAGE,
	),
	"paid_reminder -1 online": (
		"Your GrowthX plan for acme-erp.example.com renews in 1 day",
		HELLO + f"<p>Your plan for {WHAT} renews on <b>26 Dec 2026</b>, in 1 day. Renew now to keep your site"
		" running.</p>" + ONLINE + BILLING_PAGE,
	),
	"paid_expired 0": (
		"Your GrowthX plan for acme-erp.example.com has expired",
		HELLO
		+ f"<p>Your plan for {WHAT} expired on <b>26 Dec 2026</b>. Renew before <b>2 Jan 2027</b> to keep your"
		" site: if it is still unpaid then, the site is suspended. Your data stays safe.</p>"
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"paid_expired 0 no suspend": (
		"Your GrowthX plan for acme-erp.example.com has expired",
		HELLO + f"<p>Your plan for {WHAT} expired on <b>26 Dec 2026</b>. Please renew it to keep your site"
		" running.</p>" + OFFLINE + BILLING_PAGE,
	),
	"first_due 0": (
		"Your GrowthX payment for acme-erp.example.com is due",
		HELLO + DUE_TODAY + OFFLINE + BILLING_PAGE,
	),
	"first_due 0 late no suspend": (
		"Your GrowthX payment for acme-erp.example.com is due",
		HELLO
		+ f"<p>Your payment for {WHAT} is due on <b>26 Dec 2026</b>. Please pay to keep your site running.</p>"
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"first_due 0 no password online": (
		"Your GrowthX payment for acme-erp.example.com is due",
		HELLO
		+ DUE_TODAY
		+ ONLINE
		+ '<p>You have not set a password yet: <a href="https://tbogrowthx.com/reset-password?key=KEY">set it'
		" here</a> to sign in (the link works once and expires in 24 hours).</p>" + BILLING_PAGE,
	),
	"first_due 0 recent key": (
		"Your GrowthX payment for acme-erp.example.com is due",
		HELLO
		+ DUE_TODAY
		+ OFFLINE
		+ "<p>You have not set a password yet: use the link in our earlier email, or"
		' <a href="https://tbogrowthx.com/forgot-password">Forgot password</a> to get a new one.</p>'
		+ BILLING_PAGE,
	),
	"paid_warning 1": (
		"Reminder: pay before 2 Jan 2027 to keep acme-erp.example.com running",
		HELLO + EXPIRED + SUSPENDED_ON + OFFLINE + BILLING_PAGE,
	),
	"paid_warning 3 never paid": (
		"Reminder: pay before 2 Jan 2027 to keep acme-erp.example.com running",
		HELLO + WAS_DUE + SUSPENDED_ON + OFFLINE + BILLING_PAGE,
	),
	"paid_final 5": (
		"Final notice: acme-erp.example.com will be suspended on 7 Jan 2027",
		HELLO + EXPIRED + FINAL_NOTICE + OFFLINE + BILLING_PAGE,
	),
	"paid_final 5 never paid online": (
		"Final notice: acme-erp.example.com will be suspended on 7 Jan 2027",
		HELLO + WAS_DUE + FINAL_NOTICE + ONLINE + BILLING_PAGE,
	),
	"suspended": (
		"Your site acme-erp.example.com is suspended",
		HELLO + EXPIRED + NOW_SUSPENDED + OFFLINE + BILLING_PAGE,
	),
	"suspended never paid": (
		"Your site acme-erp.example.com is suspended",
		HELLO + WAS_DUE + NOW_SUSPENDED + OFFLINE + BILLING_PAGE,
	),
	"canceled 0": (
		"Your GrowthX plan for acme-erp.example.com is cancelled",
		HELLO
		+ CANCELLED
		+ "<p>Your site is suspended from <b>26 Dec 2026</b>. Your data stays safe.</p>"
		+ START_AGAIN
		+ BILLING_PAGE,
	),
	"canceled 0 no suspend": (
		"Your GrowthX plan for acme-erp.example.com is cancelled",
		HELLO + CANCELLED + START_AGAIN + BILLING_PAGE,
	),
	"trial_reminder -3": (
		"Your GrowthX trial ends in 3 days",
		HELLO
		+ f"<p>Your free trial of {WHAT} ends on <b>26 Dec 2026</b>, in 3 days.</p>"
		+ PAUSED_FROM.format("27 Dec 2026")
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"trial_reminder -1 no suspend": (
		"Your GrowthX trial ends in 1 day",
		HELLO
		+ f"<p>Your free trial of {WHAT} ends on <b>26 Dec 2026</b>, in 1 day.</p>"
		+ "<p>Choose a plan and pay to keep your site running.</p>"
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"trial_reminder -1 ends today": (
		"Your GrowthX trial has ended",
		HELLO
		+ f"<p>Your free trial of {WHAT} ends today.</p>"
		+ PAUSED_FROM.format("27 Dec 2026")
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"trial_reminder -1 late": (
		"Your GrowthX trial has ended",
		HELLO
		+ f"<p>Your free trial of {WHAT} ended on <b>26 Dec 2026</b>.</p>"
		+ PAUSED_FROM.format("29 Dec 2026")
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"trial_ended 0": (
		"Your GrowthX trial has ended and acme-erp.example.com is paused",
		HELLO
		+ f"<p>Your free trial of {WHAT} ended on <b>26 Dec 2026</b>, and your site is now paused.</p>"
		+ "<p>Your data is safe: pay to continue where you left off.</p>"
		+ OFFLINE
		+ BILLING_PAGE,
	),
	"trial_archive_warning": (
		"Your site acme-erp.example.com will be deleted on 25 Jan 2027",
		HELLO + f"<p>Your site {WHAT} is paused: it was not paid for when its trial or plan ended on"
		" <b>26 Dec 2026</b>.</p>"
		+ "<p>Unless you pay before then, it will be deleted on <b>25 Jan 2027</b>, and its data can't be"
		" recovered.</p>" + OFFLINE + BILLING_PAGE,
	),
	"trial_archived": (
		"Your site acme-erp.example.com has been deleted",
		HELLO
		+ f"<p>Your site {WHAT} was paused when its trial or plan ended on <b>26 Dec 2026</b> without payment,"
		" and was deleted on <b>25 Jan 2027</b>, as we wrote before. Its data can't be recovered.</p>"
		+ "<p>Thank you for trying GrowthX. You are welcome back any time.</p>"
		+ BILLING_PAGE,
	),
}


class RenewalEmailCase(brand_mail.BrandEmailCase):
	"""BrandEmailCase (products, the tbo switch on, growthx_web_url, frappe.sendmail patched) with one
	monthly plan on each product: the same name and price, so both render the same email."""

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

	def _send(self, case: str, account, sub, tenant) -> dict:
		"""renewal_emails.send for CASES[case]; the frappe.sendmail arguments."""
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
		dates = {
			name: getdate(value)
			for name, value in (
				("today", c.today),
				("due", c.due),
				("suspend", c.suspend),
				("archive", c.archive),
			)
			if value
		}
		self.sendmail.reset_mock()
		self.assertTrue(renewal_emails.send(sub, tenant, account, c.kind, c.stage, dates), case)
		kwargs = self._sent()
		self.assertEqual(kwargs["recipients"], [account.contact_email], case)
		self.assertIs(kwargs["now"], False, case)  # queued: Email Queue sends it
		self.assertEqual(
			(kwargs["reference_doctype"], kwargs["reference_name"]), ("GX Subscription", sub.name), case
		)
		return kwargs

	def assertGoldenRenewal(self, case: str, kwargs: dict):
		"""Exactly today's email for CASES[case]: subject, message and frappe.sendmail's arguments."""
		subject, message = GOLDEN[case]
		self.assertEqual(kwargs["subject"], subject, case)
		self.assertEqual(brand_mail._key(kwargs["message"]), message, case)
		self.assertEqual(sorted(kwargs), GX_ARGUMENTS, case)


class TestGrowthXRenewalEmailsUnchanged(RenewalEmailCase):
	def test_growthx_renewal_emails_unchanged(self):
		"""A growthx account (a GrowthX app site) with the tbo switch on: every email is exactly today's."""
		self.assertEqual(set(GOLDEN), set(CASES))
		self.assertEqual({c.kind for c in CASES.values()}, set(renewal_emails._CONTENT))
		account, sub, tenant = self._renewal_customer("renewal-growthx", brand_mail.APP, GX_PLAN)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		for case in CASES:
			self.assertGoldenRenewal(case, self._send(case, account, sub, tenant))


class TestSwitchOffRenewal(RenewalEmailCase):
	def test_tbo_switch_off_renewal_is_growthx(self):
		"""Review Focus 5: with the switch off, a Direct-only account gets exactly today's GrowthX emails."""
		account, sub, tenant = self._renewal_customer("renewal-off", brand_mail.DIRECT, DIRECT_PLAN)
		self._switch(0)
		self.assertEqual(brands.account_brand(account.name), "growthx")
		for case in CASES:
			self.assertGoldenRenewal(case, self._send(case, account, sub, tenant))


# ---------------------------------------------------------------- Team Back Office


def _tbo(text: str) -> str:
	"""A GrowthX golden as a tbo account gets it: portal links, the TBO inbox, and the product, TBO Cloud,
	where GrowthX's names its plan, payment or trial (the trial-archived thanks also reads "using", not
	"trying")."""
	return (
		text.replace(brand_mail.GROWTHX_WEB, brand_mail.PORTAL)
		.replace(brand_mail.GX_INBOX, brand_mail.TBO_INBOX)
		.replace("Thank you for trying GrowthX.", "Thank you for using TBO Cloud.")
		.replace("GrowthX", "TBO Cloud")
	)


# The subjects a tbo account gets, verbatim (five kinds' subjects name no brand and are unchanged).
TBO_SUBJECTS = {
	"paid_reminder -7": "Your TBO Cloud plan for acme-erp.example.com renews in 7 days",
	"paid_reminder -1 online": "Your TBO Cloud plan for acme-erp.example.com renews in 1 day",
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
	"trial_reminder -1 ends today": "Your TBO Cloud trial has ended",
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
		with replies to its inbox; every link on the portal, or a mailto: to the TBO inbox."""
		for field in ("subject", "message"):
			text = kwargs[field].lower()
			self.assertNotIn("growthx", text, f"{case}: {field}")
			self.assertNotIn("tbogrowthx", text, f"{case}: {field}")
		self.assertEqual(kwargs["sender"], brand_mail.TBO_SENDER, case)
		self.assertEqual(kwargs["reply_to"], brand_mail.TBO_INBOX, case)
		self.assertEqual(sorted(kwargs), sorted([*GX_ARGUMENTS, "sender", "reply_to"]), case)
		hrefs = re.findall(r'href="([^"]*)"', kwargs["message"])
		self.assertIn(f"{brand_mail.PORTAL}/customer/billing", hrefs, case)
		for href in hrefs:
			self.assertTrue(
				href.startswith(brand_mail.PORTAL + "/") or href == f"mailto:{brand_mail.TBO_INBOX}",
				f"{case}: {href}",
			)

	def test_tbo_renewal_emails_no_growthx(self):
		self.assertEqual(set(TBO_SUBJECTS), set(CASES))
		for case in CASES:
			kwargs = self._send(case, self.account, self.sub, self.tenant)
			self.assertTboRenewal(case, kwargs)
			self.assertEqual(kwargs["subject"], TBO_SUBJECTS[case], case)
			self.assertEqual(kwargs["subject"], _tbo(GOLDEN[case][0]), case)
			# the same email as GrowthX's, but for the brand's name, inbox and links
			self.assertEqual(brand_mail._key(kwargs["message"]), _tbo(GOLDEN[case][1]), case)

	def test_tbo_renewal_wording(self):
		"""The sentences that name the product or the brand's inbox, and the set-password link that works on the
		portal."""
		message = self._send("trial_archived", self.account, self.sub, self.tenant)["message"]
		self.assertIn("<p>Thank you for using TBO Cloud. You are welcome back any time.</p>", message)
		inbox = f'<a href="mailto:{brand_mail.TBO_INBOX}">{brand_mail.TBO_INBOX}</a>'
		message = self._send("paid_expired 0", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f"{renewal_emails.NOT_OPEN_YET} Questions: {inbox}", message)
		message = self._send("canceled 0", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f"If you change your mind, write to {inbox} and we will help you start again.", message)
		message = self._send("first_due 0 recent key", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f'<a href="{brand_mail.PORTAL}/forgot-password">Forgot password</a>', message)
		message = self._send("first_due 0 no password online", self.account, self.sub, self.tenant)["message"]
		self.assertIn(f'<a href="{brand_mail.PORTAL}/customer/billing">Open your billing page</a>', message)
		key = re.search(rf'href="{brand_mail.PORTAL}/reset-password\?key=([0-9a-f]+)"', message).group(1)
		self.assertEqual(
			frappe.db.get_value("User", self.account.user, "reset_password_key"), sha256_hash(key)
		)

	def test_tbo_renewal_product_name_setting(self):
		"""The product name comes from the tbo brand's setting (GX Brand → Product name)."""
		frappe.db.set_value("GX Brand", "tbo", "product_name", "TBO Cloud ERP")
		kwargs = self._send("trial_archived", self.account, self.sub, self.tenant)
		self.assertIn(
			"<p>Thank you for using TBO Cloud ERP. You are welcome back any time.</p>", kwargs["message"]
		)
		kwargs = self._send("paid_expired 0", self.account, self.sub, self.tenant)
		self.assertEqual(kwargs["subject"], "Your TBO Cloud ERP plan for acme-erp.example.com has expired")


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
