"""Brand-aware emails: the password reset, the Direct invite and payment link, the support-ticket emails and
the contact form; /pay_for_site's redirect; the footer patch (System Settings → the default Email Account).

The GrowthX golden checks pin the exact email for a growthx account, and for a Direct-only account while the
tbo switch is off: the copy deck's text (docs/superpowers/plans/2026-12-15-email-copy.md), as `deck` writes an
Email, sent as layout.render of it. For a tbo account, the customer's emails come from Team Back Office
(sender, wording, links on the portal or Team Back Office's own footer links only) and the team's alerts go to
the TBO inbox in the GrowthX frame; those alerts keep their links to the GrowthX admin, which only staff use
(spec 6.3). frappe.sendmail is patched: nothing is ever sent.

The billing and support email builders (emails/billing.py, emails/support.py) are checked against the copy
deck with the deck's sample values, every variant included."""

import html
import io
import json
import re
from contextlib import redirect_stdout
from unittest.mock import patch

import frappe
from frappe.cache_manager import clear_defaults_cache
from frappe.core.utils import html_to_plain_text
from frappe.email.email_body import get_footer
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, cint, now_datetime, nowdate, sha256_hash
from markupsafe import Markup

from growthx_core import accounts, brands, direct
from growthx_core import support as rules
from growthx_core.api.v1 import _core, auth, contact
from growthx_core.api.v1 import customer as customer_api
from growthx_core.billing import pay_for_site, site_sync
from growthx_core.emails import account as account_emails
from growthx_core.emails import billing, formats, gallery, layout
from growthx_core.emails import support as support_emails
from growthx_core.emails.layout import Email
from growthx_core.setup import install

DIRECT = "erpnext-direct-test"  # a Direct product: an account with only these sites is `tbo`
APP = "test-brand-emails-app"  # a GrowthX app
PLAN = "test-brand-emails-direct-month"
PASSWORD = "Long-Enough-Pass-91"
GROWTHX_WEB = "https://tbogrowthx.com"
GX_INBOX = "support@tbogrowthx.com"
PORTAL = "https://portal.teambackoffice.com"
TBO_SENDER = "Team Back Office <noreply@teambackoffice.com>"
TBO_INBOX = "support@teambackoffice.com"
BILLING = "/login?next=/customer/billing"
COMPANY = "Acme Traders"
CONTACT = "Asha Nair"
SITE = "acme-erp.example.com"
STAFF = "gx-brand-mail-staff@example.com"
VISITOR = "asha@sun.example.com"
# The tbo layout's own links besides the portal (its logo links to PORTAL): the footer's company, its social
# pages (16 Dec), privacy policy and Contact us (the global constraints' footer).
TBO_FOOTER_LINKS = {
	"https://teambackoffice.com",
	"https://www.facebook.com/teambackofficeinternational",
	"https://www.instagram.com/team.backoffice/",
	"https://www.linkedin.com/company/81356413/",
	"https://teambackoffice.com/privacy-policy",
	f"mailto:{TBO_INBOX}",
}
LINK_SECONDS = 86400  # System Settings reset_password_link_expiry_duration in these tests, unless a test says
PRICE = "₹ 1,000.00 incl. GST"  # PLAN's price (GST included: payable online once online payment is on)
GX_ITEM = f"{DIRECT}, Direct Monthly plan (1 month)"  # PLAN's line on a growthx invoice (its product's name)

# The copy deck's brand values (section 1.1) and shared lines (section 3)
WEB = {"growthx": GROWTHX_WEB, "tbo": PORTAL}
INBOX = {"growthx": GX_INBOX, "tbo": TBO_INBOX}
PRODUCT = {"growthx": "GrowthX", "tbo": "TBO Cloud"}
PAY_ON = "Open your billing page with the button below, sign in and pay securely on PayU by card, UPI or net banking."
PAY_ON_PLAN = (
	"Open your billing page with the button below, sign in, choose a plan and pay securely on PayU by card, UPI"
	" or net banking."
)
REPLY_PORTAL = (  # S-REPLY-PORTAL
	"To reply, open the ticket with the button below and sign in. Replies to this email are not added to your"
	" ticket."
)
TEAM_REPLY = "Reply from the admin portal, so your reply is saved on the ticket and emailed to the customer."


def pay_off(brand: str) -> str:
	"""S-PAY-OFF"""
	return f"Online payment isn't open yet. If you have any questions, write to {INBOX[brand]}."


def pw_new(link: str, lifetime: str) -> str:
	"""S-PW-NEW"""
	return (
		f"You haven't set a password yet: [set your password]({link}) first, so you can sign in. The link works"
		f" once and expires in {lifetime}."
	)


def pw_recent(brand: str) -> str:
	"""S-PW-RECENT"""
	return (
		"You haven't set a password yet. Use the link in our earlier email, or if it has expired, get a new one"
		f" with [Forgot password]({WEB[brand]}/forgot-password)."
	)


def _key(text: str) -> str:
	"""The text with each set-password key replaced by KEY (a key is random)."""
	return re.sub(r"key=[0-9a-f]+", "key=KEY", text)


_LINK = re.compile(r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>(.*?)</a>')


def _paragraph(value) -> str:
	"""A paragraph as the copy deck writes it: plain text, with a link as [text](url)."""
	if isinstance(value, Markup):
		return html.unescape(_LINK.sub(lambda m: f"[{m.group(2)}]({m.group(1)})", str(value)))
	return value


def deck(email: Email) -> dict:
	"""An Email as the copy deck writes it: every part, links as [text](url), details rows as "Label: value"
	(a row without a value is left out, as the layout leaves it out), set-password keys as KEY."""
	button = email.button
	return {
		"subject": email.subject,
		"label": email.label,
		"tone": email.tone,
		"title": email.title,
		"greeting": email.greeting_name,
		"intro": [_paragraph(line) for line in email.intro],
		"details_heading": email.details_heading,
		"details": [f"{label}: {value}" for label, value in email.details if value is not None],
		"items": [(item.name, item.qty, item.price, item.total) for item in email.items],
		"total": email.total,
		"button": (button.label, _key(button.url), button.pay) if button else None,
		"closing": [_key(_paragraph(line)) for line in email.closing],
	}


def lines(email: Email, brand: str) -> list[str]:
	"""The plain-text part Frappe makes from the rendered email, one entry per line, whitespace collapsed."""
	return [" ".join(line.split()) for line in html_to_plain_text(layout.render(brand, email)).splitlines()]


# ---------------------------------------------------------------- the copy deck's Direct emails


def gx_invite(email):
	"""core-direct-invite for the test customer: due today, online payment off."""
	return {
		"subject": "Pay for your ERPNext site on GrowthX",
		"label": "PENDING PAYMENT",
		"tone": "attention",
		"title": "Your ERPNext site is awaiting payment",
		"greeting": CONTACT,
		"intro": [
			"Your ERPNext site acme-erp.example.com is now billed through GrowthX.",
			f"Your first payment of {PRICE} is due today.",
		],
		"details_heading": "Payment details",
		"details": [
			"Site: acme-erp.example.com",
			"Plan: Direct Monthly, billed monthly",
			f"Amount: {PRICE}",
			f"Due date: {formats.day(nowdate())}",
			f"Sign-in email: {email}",
		],
		"items": [(GX_ITEM, 1, PRICE, PRICE)],
		"total": ("Total due", PRICE),
		"button": ("Set password", "https://tbogrowthx.com/reset-password?key=KEY", False),
		"closing": [
			f"First set your password with the button below, so you can sign in with {email}. Online payment"
			" isn't open yet. If you have any questions, write to support@tbogrowthx.com.",
			"The link works once and expires in 24 hours. After that, use"
			" [Forgot password](https://tbogrowthx.com/forgot-password) to get a new one.",
		],
	}


def gx_payment_link():
	"""core-payment-link for the test customer, who has no password yet: due today, online payment off."""
	return {
		"subject": "Your GrowthX payment for acme-erp.example.com",
		"label": "PENDING PAYMENT",
		"tone": "attention",
		"title": "Your plan is awaiting payment",
		"greeting": CONTACT,
		"intro": ["Here are the payment details for your GrowthX plan for acme-erp.example.com."],
		"details_heading": "Payment details",
		"details": [
			"Site: acme-erp.example.com",
			"Plan: Direct Monthly, billed monthly",
			f"Amount: {PRICE}",
			f"Due date: {formats.day(nowdate())}",
		],
		"items": [(GX_ITEM, 1, PRICE, PRICE)],
		"total": ("Total due", PRICE),
		"button": ("Open billing page", "https://tbogrowthx.com/customer/billing", False),
		"closing": [
			"You haven't set a password yet: [set your password](https://tbogrowthx.com/reset-password?key=KEY)"
			" first, so you can sign in. The link works once and expires in 24 hours.",
			"Online payment isn't open yet. If you have any questions, write to support@tbogrowthx.com.",
		],
	}


def gx_reset(email):
	"""core-password-reset for the test customer (copy deck), the link working for 24 hours."""
	return {
		"subject": "Reset your GrowthX password",
		"label": "PASSWORD RESET",
		"tone": "info",
		"title": "Reset your password",
		"greeting": CONTACT,
		"intro": ["We received a request to reset your GrowthX password."],
		"details_heading": "Your account",
		"details": [f"Email: {email}"],
		"items": [],
		"total": None,
		"button": ("Reset password", "https://tbogrowthx.com/reset-password?key=KEY", False),
		"closing": [
			"The link works once and expires in 24 hours. If you didn't ask for this, you can ignore this email:"
			" your password stays as it is."
		],
	}


# ---------------------------------------------------------------- the copy deck's support emails
# The test ticket: "Invoice wrong", billing, normal, opened by CONTACT of COMPANY with the message "Hello\nteam".


def gx_new_ticket(tid, email):
	"""support-new-ticket for the test ticket (always the GrowthX wording and frame)."""
	return {
		"subject": f"New ticket [{tid}] Invoice wrong",
		"label": "NEW TICKET",
		"tone": "info",
		"title": "Invoice wrong",
		"greeting": None,
		"intro": [f"{COMPANY} opened a new support ticket."],
		"details_heading": "Ticket",
		"details": [
			f"Ticket: {tid}",
			"Subject: Invoice wrong",
			f"Customer: {COMPANY} ({email})",
			"Category: Billing",
			"Priority: Normal",
			"Message: Hello<br>team",
		],
		"items": [],
		"total": None,
		"button": ("Open in admin", f"{GROWTHX_WEB}/admin/support/{tid}", False),
		"closing": [TEAM_REPLY],
	}


def staff_reply(tid, brand):
	"""support-staff-reply to the test customer, STAFF (Priya) having replied "We fixed it.", in the brand."""
	return {
		"subject": f"Re: [{tid}] Invoice wrong",
		"label": "NEW REPLY",
		"tone": "info",
		"title": "We replied to your ticket",
		"greeting": CONTACT,
		"intro": [
			f"Priya from {'Team Back Office' if brand == 'tbo' else 'GrowthX'} support replied to your ticket {tid}."
		],
		"details_heading": "Your ticket",
		"details": [f"Ticket: {tid}", "Subject: Invoice wrong", "Reply: We fixed it."],
		"items": [],
		"total": None,
		"button": ("Open ticket", f"{WEB[brand]}/customer/support/{tid}", False),
		"closing": [REPLY_PORTAL],
	}


def gx_customer_reply(tid):
	"""support-customer-reply: the test customer replied "Thanks\nagain" (always the GrowthX wording and frame)."""
	return {
		"subject": f"Customer reply [{tid}] Invoice wrong",
		"label": "CUSTOMER REPLY",
		"tone": "info",
		"title": "Invoice wrong",
		"greeting": None,
		"intro": [f"{CONTACT} replied to ticket {tid}."],
		"details_heading": "Ticket",
		"details": [f"Ticket: {tid}", "Subject: Invoice wrong", "Message: Thanks<br>again"],
		"items": [],
		"total": None,
		"button": ("Open in admin", f"{GROWTHX_WEB}/admin/support/{tid}", False),
		"closing": [TEAM_REPLY],
	}


def gx_contact(name, account):
	"""contact-request: the customer Support form, sent by a signed-in customer (`account`)."""
	return {
		"subject": "Support request from Asha Rao (Sun Co)",
		"label": "SUPPORT REQUEST",
		"tone": "info",
		"title": "Message from Asha Rao",
		"greeting": None,
		"intro": ["Asha Rao sent a message through the customer Support form."],
		"details_heading": "Message",
		"details": [
			f"Request: {name}",
			"Name: Asha Rao",
			f"Email: {VISITOR}",
			"Company: Sun Co",
			f"Customer account: {account}",
			"Message: Line one<br>Line two",
		],
		"items": [],
		"total": None,
		"button": ("Open in Core", f"{frappe.utils.get_url()}/desk/gx-contact-request/{name}", False),
		"closing": [
			f"Reply to this email to answer Asha Rao: your reply goes to {VISITOR}.",
			"Opening the request in Core needs a Core login.",
		],
	}


class BrandEmailCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for slug, availability in ((DIRECT, "hidden"), (APP, "available")):
			frappe.get_doc(
				{"doctype": "GX Product", "slug": slug, "product_name": slug, "availability": availability}
			).insert()
		frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": PLAN,
				"product": DIRECT,
				"plan_name": "Direct Monthly",
				"billing_interval": "month",
				"price": 1000,
				"gst_rate": 18,
				"is_active": 1,
			}
		).insert()
		frappe.get_doc(
			{"doctype": "User", "email": STAFF, "first_name": "Priya", "send_welcome_email": 0}
		).insert(ignore_permissions=True).add_roles("GrowthX Admin")
		brands.ensure_brands()
		self._switch(1)
		self.conf = patch.dict(frappe.local.conf, {"growthx_web_url": GROWTHX_WEB})
		self.conf.start()
		frappe.db.set_single_value("GX Billing Settings", "online_payments", 0)
		self.mail = patch.object(frappe, "sendmail")
		self.sendmail = self.mail.start()
		# What layout.send was given (brand, Email): the senders' Email, sent through the real layout.send.
		self.layout_patch = patch.object(layout, "send", wraps=layout.send)
		self.layout_send = self.layout_patch.start()
		# The reset-link lifetime the emails state (copy deck F-LINK-LIFE), whatever this site has.
		self.link_seconds = LINK_SECONDS
		real = frappe.get_system_settings
		self.settings_patch = patch.object(
			frappe,
			"get_system_settings",
			side_effect=lambda key: (
				self.link_seconds if key == "reset_password_link_expiry_duration" else real(key)
			),
		)
		self.settings_patch.start()

	def tearDown(self):
		self.settings_patch.stop()
		self.layout_patch.stop()
		self.mail.stop()
		self.conf.stop()
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.db.rollback()

	def _switch(self, enabled: int):
		frappe.db.set_value("GX Brand", "tbo", "enabled", enabled)

	def _customer(self, slug: str, product: str, site: str | None = None):
		"""(user, GX Account doc) of a new customer with one site on `product`, at `site` if given."""
		user, _ = accounts.create_customer_account(
			email=f"gx-brand-mail-{slug}@example.com", full_name=CONTACT, company=COMPANY, password=PASSWORD
		)
		account = frappe.get_doc("GX Account", {"user": user})
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": account.name,
				"product": product,
				"origin": "imported" if product == DIRECT else "provisioned",
				"subdomain": "brand-mail-" + frappe.generate_hash(length=10),
				"site_url": f"https://{site}" if site else None,
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		return user, account

	# ------------------------------------------------------------ sending each email

	def _sent(self) -> dict:
		self.assertTrue(self.sendmail.called)
		return self.sendmail.call_args.kwargs

	def _forgot_password(self, email: str) -> dict:
		self.sendmail.reset_mock()
		frappe.local.form_dict = frappe._dict({"email": email})
		frappe.local.request = None
		frappe.local.request_ip = "127.0.0.1"
		with (
			patch.object(_core, "_idempotency_key", return_value=None),
			patch.object(_core, "_check_rate_limit"),
		):
			response = auth.forgot_password()
		self.assertEqual(response.status_code, 202)
		return self._sent()

	def _reset_password(self, key: str, new_password: str) -> tuple[int, dict]:
		frappe.local.form_dict = frappe._dict({"key": key, "newPassword": new_password})
		frappe.local.request = None
		frappe.local.request_ip = "127.0.0.1"
		with (
			patch.object(_core, "_idempotency_key", return_value=None),
			patch.object(_core, "_check_rate_limit"),
			patch.object(frappe.db, "rollback"),  # an error response would roll back this test's data
		):
			response = auth.reset_password()
		return response.status_code, json.loads(response.get_data())

	def _billed(self, account, **fields):
		"""The account's tenant, billed on PLAN by a new GX Subscription: "due now" (past_due, due today)
		unless `fields` say otherwise."""
		tenant = frappe.get_doc("GX Tenant", {"account": account.name})
		sub = frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": account.name,
				"plan": PLAN,
				"tenant": tenant.name,
				"status": "past_due",
				"due_date": nowdate(),
				**fields,
			}
		).insert(ignore_permissions=True)
		tenant.db_set("subscription", sub.name)
		return tenant

	def _invite(self, user, account, **fields) -> dict:
		tenant = self._billed(account, **fields)
		self.sendmail.reset_mock()
		self.assertTrue(direct.send_invite(account, SITE, frappe.get_doc("GX Plan", PLAN), user, tenant))
		return self._sent()

	def _payment_link(self, user, account, with_password: bool = True, **fields) -> dict:
		tenant = self._billed(account, **fields)
		self.sendmail.reset_mock()
		plan = frappe.get_doc("GX Plan", PLAN)
		self.assertTrue(direct.send_payment_link(account, SITE, plan, user, with_password, tenant))
		return self._sent()

	def _email(self) -> Email:
		"""The Email the last layout.send sent."""
		return self.layout_send.call_args.args[1]

	def _new_ticket(self, user, account):
		"""(ticket, the new-ticket alert)."""
		self.sendmail.reset_mock()
		ticket = rules.create_ticket(
			account=account.name,
			user=user,
			subject="Invoice wrong",
			body="Hello\nteam",
			category="billing",
			priority="normal",
		)
		return ticket, self._sent()

	def _staff_reply(self, user, account):
		ticket, _ = self._new_ticket(user, account)
		self.sendmail.reset_mock()
		rules.staff_reply(ticket, "We fixed it.", STAFF)
		return ticket, self._sent()

	def _customer_reply(self, user, account):
		"""On a ticket nobody is assigned to: the alert goes to the support inbox."""
		ticket, _ = self._new_ticket(user, account)
		self.sendmail.reset_mock()
		rules.customer_reply(ticket, "Thanks\nagain", user)
		return ticket, self._sent()

	def _contact(self, user) -> dict:
		"""The support form, sent by a signed-in customer."""
		self.sendmail.reset_mock()
		frappe.set_user(user)
		frappe.local.gx_token = "test-token"
		frappe.local.form_dict = frappe._dict(
			{
				"source": "support",
				"name": "Asha Rao",
				"email": VISITOR,
				"company": "Sun Co",
				"message": "Line one\nLine two",
			}
		)
		frappe.local.request = None
		frappe.local.request_ip = "203.0.113.30"
		try:
			response = contact.submit()
		finally:
			frappe.set_user("Administrator")
			frappe.local.gx_token = None
		self.assertEqual(response.status_code, 202)
		return self._sent()

	def _account_closure_ticket(self, user, account):
		"""(ticket, the new-ticket alert) of the ticket Core opens when it can't close the account."""
		self.sendmail.reset_mock()
		ticket = customer_api._deletion_ticket(
			frappe.get_doc("GX Account", account.name),
			"PayU has authorized a payment",
			f"GrowthX: account {account.name} can't be closed without support",
		)
		return frappe.get_doc("GX Support Ticket", ticket), self._sent()

	# ------------------------------------------------------------ assertions

	def assertLayoutEmail(self, kwargs: dict, brand: str, expected: dict, *, reply_to=layout.SUPPORT):
		"""The copy deck's email (`expected`, as `deck` writes it), sent in the brand's layout: frappe.sendmail
		got layout.render of it as the whole message, with the brand's images and sender. reply_to, as for
		layout.send: SUPPORT (the default) is the brand's support inbox; None, frappe.sendmail got none (Frappe
		then uses the From address); else that address."""
		sent_brand, email, recipients = self.layout_send.call_args.args[:3]
		self.assertEqual(sent_brand, brand)
		self.assertEqual(deck(email), expected)
		self.assertEqual(kwargs["recipients"], recipients)
		self.assertEqual(kwargs["subject"], email.subject)
		self.assertEqual(kwargs["message"], layout.render(brand, email))
		self.assertEqual((kwargs["raw_html"], kwargs["add_css"]), (True, False))
		self.assertEqual(kwargs["inline_images"], layout.images(brand))
		if reply_to is None:
			self.assertNotIn("reply_to", kwargs)
		else:
			self.assertEqual(kwargs["reply_to"], INBOX[brand] if reply_to is layout.SUPPORT else reply_to)
		if brand == "growthx":
			self.assertIsNone(kwargs.get("sender"))  # the default outgoing Email Account, as before

	def assertTeamAlert(self, kwargs: dict, expected: dict, inbox: str, reply_to: str):
		"""A team alert: the copy deck's GrowthX email in the GrowthX frame whatever the account's brand (spec
		6.4), to `inbox`, from the default outgoing Email Account as today, and replies to `reply_to` as today."""
		self.assertEqual(kwargs["recipients"], [inbox])
		self.assertLayoutEmail(kwargs, "growthx", expected, reply_to=reply_to)


class TestGrowthXEmailsUnchanged(BrandEmailCase):
	"""A growthx account (a GrowthX app site) with the tbo switch on: every email is exactly the copy deck's."""

	def setUp(self):
		super().setUp()
		self.user, self.account = self._customer("growthx", APP)
		self.email = self.account.contact_email

	def test_growthx_forgot_password_golden(self):
		kwargs = self._forgot_password(self.email)
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertIs(kwargs["now"], True)  # at once: the user is waiting for it
		self.assertLayoutEmail(kwargs, "growthx", gx_reset(self.email))
		key = re.search(rf'href="{GROWTHX_WEB}/reset-password\?key=([0-9a-f]+)"', kwargs["message"]).group(1)
		self.assertEqual(frappe.db.get_value("User", self.user, "reset_password_key"), sha256_hash(key))

	def test_reset_link_lifetime_is_the_one_reset_password_checks(self):
		"""F-LINK-LIFE: the reset email states the lifetime auth.reset_password enforces, from System
		Settings' reset_password_link_expiry_duration (24 hours when it is 0): a key works until then, and
		not after."""
		for seconds, lifetime, works_for in (
			(0, "24 hours", 86400),
			(1200, "20 minutes", 1200),
			(86400, "24 hours", 86400),
		):
			self.link_seconds = seconds
			for age, status in ((works_for - 60, 200), (works_for + 60, 400)):
				with self.subTest(seconds=seconds, age=age):
					kwargs = self._forgot_password(self.email)
					self.assertIn(
						f"The link works once and expires in {lifetime}.", deck(self._email())["closing"][0]
					)
					key = re.search(r"reset-password\?key=([0-9a-f]+)", kwargs["message"]).group(1)
					frappe.db.set_value(
						"User",
						self.user,
						"last_reset_password_key_generated_on",
						add_to_date(now_datetime(), seconds=-age),
					)
					response, body = self._reset_password(key, f"{PASSWORD}-{seconds}-{age}")
					self.assertEqual(response, status, body)
					if status == 400:
						self.assertEqual(body["error"]["code"], "invalid_reset_key")

	def test_growthx_send_invite_golden(self):
		kwargs = self._invite(self.user, self.account)
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertIs(kwargs["now"], True)  # at once: the admin sees whether it went
		self.assertLayoutEmail(kwargs, "growthx", gx_invite(self.email))

	def test_growthx_send_payment_link_golden(self):
		kwargs = self._payment_link(self.user, self.account)
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertIs(kwargs["now"], True)
		self.assertLayoutEmail(kwargs, "growthx", gx_payment_link())

	def test_growthx_direct_emails_with_online_payment(self):
		"""F-ONLINE: online payment on (GX Billing Settings) and a plan payable online (GST included) offer
		paying; either one missing doesn't."""
		frappe.db.set_single_value("GX Billing Settings", "online_payments", 1)
		self._payment_link(self.user, self.account)
		paying = deck(self._email())
		self.assertEqual(
			(paying["title"], paying["button"], paying["closing"][-1]),
			("Your plan is ready for payment", ("Pay now", f"{GROWTHX_WEB}/customer/billing", True), PAY_ON),
		)
		# an old row still priced "+ GST" (no save can make one now): PayU can't take it
		frappe.db.set_value("GX Plan", PLAN, "gst_included", 0)
		self._payment_link(self.user, self.account)
		plus_gst = deck(self._email())
		self.assertEqual(plus_gst["button"][0], "Open billing page")
		self.assertIn("Amount: ₹ 1,000.00 + 18% GST", plus_gst["details"])
		frappe.db.set_value("GX Plan", PLAN, "gst_included", 1)
		self._invite(self.user, self.account)
		invite = deck(self._email())
		self.assertEqual(
			(invite["title"], invite["button"]),
			(
				"Your ERPNext site is ready for payment",
				("Set password and pay", "https://tbogrowthx.com/reset-password?key=KEY", True),
			),
		)
		self.assertEqual(
			invite["closing"][0],
			f"First set your password with the button below. Then sign in with {self.email} and pay on your"
			" billing page, securely on PayU by card, UPI or net banking.",
		)
		frappe.db.set_single_value("GX Billing Settings", "online_payments", 0)
		self._invite(self.user, self.account)
		self.assertEqual(deck(self._email())["button"][0], "Set password")

	def test_direct_email_variants_from_the_subscription(self):
		"""The invite says what the subscription says: billing later (trialing, due later), already paid offline
		(active, until its period end, or for life); the payment link has a due date only when the renewal
		timeline has one, and the password line only without a password."""
		later = frappe.utils.add_days(nowdate(), 20)
		self._invite(self.user, self.account, status="trialing", due_date=later, trial_ends_at=later)
		invite = deck(self._email())
		# online payment is off (setUp): the due date only (copy deck, controller ruling 15 Dec)
		self.assertEqual(invite["intro"][1], f"Your first payment of {PRICE} is due on {formats.day(later)}.")
		self.assertIn(f"Due date: {formats.day(later)}", invite["details"])

		self._invite(self.user, self.account, status="active", due_date=None, current_period_end=later)
		paid = deck(self._email())
		self.assertEqual(
			(paid["subject"], paid["label"], paid["tone"], paid["title"], paid["items"], paid["total"]),
			(
				"Set your GrowthX password for your ERPNext site",
				"PAID",
				"success",
				"Your payment is recorded",
				[],
				None,
			),
		)
		self.assertEqual(
			paid["intro"][1],
			"We've recorded your payment, so there's nothing to pay now. Your plan runs until"
			f" {formats.day(later)}.",
		)
		self.assertIn(f"Paid until: {formats.day(later)}", paid["details"])

		# the payment link: the due date is day 0 of the renewal timeline; a password: no password line
		self._payment_link(self.user, self.account, with_password=False, due_date=later)
		link = deck(self._email())
		self.assertIn(f"Due date: {formats.day(later)}", link["details"])
		self.assertEqual(link["closing"], [pay_off("growthx")])
		self.assertNotIn("reset-password", self.sendmail.call_args.kwargs["message"])

		frappe.db.set_value("GX Plan", PLAN, "billing_interval", "one_time")
		self._invite(self.user, self.account, status="active", due_date=None)
		lifetime = deck(self._email())
		self.assertEqual(
			lifetime["intro"][1],
			"We've recorded your payment, so there's nothing to pay now. Your plan is paid for life.",
		)
		self.assertEqual(
			lifetime["details"],
			[
				"Site: acme-erp.example.com",
				"Plan: Direct Monthly, one-time payment",
				f"Sign-in email: {self.email}",
			],
		)
		# a paid lifetime plan has no day 0 (renewals.day0): no due date row
		self._payment_link(self.user, self.account, with_password=False, status="active", due_date=None)
		self.assertNotIn("Due date", " ".join(deck(self._email())["details"]))

	def test_link_lifetime_comes_from_system_settings(self):
		"""F-LINK-LIFE: the lifetime the reset-password link really has, from System Settings (24 hours when
		it is 0)."""
		for seconds, lifetime in (
			(1200, "20 minutes"),
			(3600, "1 hour"),
			(0, "24 hours"),
			(172800, "48 hours"),
		):
			self.link_seconds = seconds
			self.assertEqual(formats.link_lifetime(), lifetime, seconds)
			# the same rule in seconds: the window renewal-first-due treats a stored key as recent in
			self.assertEqual(formats.link_seconds(), seconds or 24 * 3600, seconds)
			self._payment_link(self.user, self.account)
			self.assertIn(
				f"The link works once and expires in {lifetime}.", deck(self._email())["closing"][0]
			)
			self._invite(self.user, self.account)
			self.assertIn(
				f"The link works once and expires in {lifetime}.", deck(self._email())["closing"][1]
			)
		for seconds, lifetime in (
			(60, "1 minute"),
			(90, "1 minute"),
			(5400, "90 minutes"),
			(7200, "2 hours"),
		):
			self.link_seconds = seconds
			self.assertEqual(formats.link_lifetime(), lifetime, seconds)

	def test_growthx_email_new_ticket_golden(self):
		ticket, kwargs = self._new_ticket(self.user, self.account)
		self.assertTeamAlert(kwargs, gx_new_ticket(ticket.name, self.email), GX_INBOX, self.email)
		self.assertEqual(kwargs["reference_name"], ticket.name)

	def test_growthx_email_account_closure_ticket_golden(self):
		"""The ticket Core opens when it can't close an account: the deck's team-facing text, no Message row
		(the message is the customer-facing text)."""
		ticket, kwargs = self._account_closure_ticket(self.user, self.account)
		self.assertEqual(ticket.subject, customer_api.DELETION_TICKET_SUBJECT)
		expected = gx_new_ticket(ticket.name, self.email)
		expected.update(
			subject=f"New ticket [{ticket.name}] Close my account",
			title="Close my account",
			intro=[
				f"{COMPANY} asked to close their account, and Core couldn't do it automatically because a payment"
				" or invoice needs attention. Core opened this ticket for the team. The reason is in the ticket's"
				" internal note and in the Error Log.",
				"The customer was told that our team will contact them.",
			],
			details=[
				f"Ticket: {ticket.name}",
				"Subject: Close my account",
				f"Customer: {COMPANY} ({self.email})",
				"Category: Billing",
				"Priority: High",
			],
		)
		self.assertTeamAlert(kwargs, expected, GX_INBOX, self.email)
		self.assertNotIn(customer_api.DELETION_TICKET_MESSAGE, html_to_plain_text(kwargs["message"]))

		# A customer's own ticket with the same subject and message is an ordinary one.
		rules.create_ticket(
			account=self.account.name,
			user=self.user,
			subject=customer_api.DELETION_TICKET_SUBJECT,
			body=customer_api.DELETION_TICKET_MESSAGE,
			category="billing",
			priority="high",
		)
		self.assertEqual(deck(self._email())["intro"], [f"{COMPANY} opened a new support ticket."])

	def test_growthx_email_staff_reply_golden(self):
		"""The customer's email asks for replies in the portal and passes no reply_to: Frappe then gives the
		From address, never the support inbox (replies by email never reach the ticket)."""
		ticket, kwargs = self._staff_reply(self.user, self.account)
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertLayoutEmail(kwargs, "growthx", staff_reply(ticket.name, "growthx"), reply_to=None)
		self.assertEqual(kwargs["reference_name"], ticket.name)

	def test_growthx_email_customer_reply_golden(self):
		ticket, kwargs = self._customer_reply(self.user, self.account)
		self.assertTeamAlert(kwargs, gx_customer_reply(ticket.name), GX_INBOX, self.email)

	def test_growthx_email_support_golden(self):
		kwargs = self._contact(self.user)
		expected = gx_contact(kwargs["reference_name"], self.account.name)
		self.assertTeamAlert(kwargs, expected, GX_INBOX, VISITOR)
		self.assertEqual(kwargs["reference_doctype"], "GX Contact Request")


class TestSwitchOff(BrandEmailCase):
	"""Review Focus 5: with the switch off, a Direct-only account gets exactly the GrowthX emails."""

	def test_switch_off_direct_account_gets_growthx_emails(self):
		user, account = self._customer("direct-off", DIRECT)
		email = account.contact_email
		self._switch(0)
		self.assertLayoutEmail(self._forgot_password(email), "growthx", gx_reset(email))
		self.assertLayoutEmail(self._invite(user, account), "growthx", gx_invite(email))
		self.assertLayoutEmail(self._payment_link(user, account), "growthx", gx_payment_link())
		ticket, kwargs = self._new_ticket(user, account)
		self.assertTeamAlert(kwargs, gx_new_ticket(ticket.name, email), GX_INBOX, email)
		ticket, kwargs = self._staff_reply(user, account)
		self.assertLayoutEmail(kwargs, "growthx", staff_reply(ticket.name, "growthx"), reply_to=None)
		ticket, kwargs = self._customer_reply(user, account)
		self.assertTeamAlert(kwargs, gx_customer_reply(ticket.name), GX_INBOX, email)
		kwargs = self._contact(user)
		self.assertTeamAlert(kwargs, gx_contact(kwargs["reference_name"], account.name), GX_INBOX, VISITOR)


class TestTboEmails(BrandEmailCase):
	"""A Direct-only account with the switch on is `tbo`."""

	def setUp(self):
		super().setUp()
		self.user, self.account = self._customer("tbo", DIRECT)
		self.email = self.account.contact_email
		self.assertEqual(brands.account_brand(self.account.name), "tbo")

	def assertTboCustomerEmail(self, kwargs: dict, subject: str, *, reply_to: str | None = TBO_INBOX):
		"""The leak rule for an email to a tbo customer: no GrowthX anywhere, sent by Team Back Office with
		replies to its inbox (reply_to=None: the staff reply, which passes none, so Frappe uses the Team Back
		Office From address), and every link on the portal, or one of the layout's Team Back Office footer
		links (company, privacy policy, Contact us)."""
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertEqual(kwargs["subject"], subject)
		for field in ("subject", "message"):
			text = kwargs[field].lower()
			self.assertNotIn("growthx", text, field)
			self.assertNotIn("tbogrowthx", text, field)
		self.assertEqual(kwargs["sender"], TBO_SENDER)
		if reply_to is None:
			self.assertNotIn("reply_to", kwargs)
		else:
			self.assertEqual(kwargs["reply_to"], reply_to)
		hrefs = re.findall(r'href="([^"]*)"', kwargs["message"])
		self.assertTrue(hrefs)
		for href in hrefs:
			self.assertTrue(href == PORTAL or href.startswith(PORTAL + "/") or href in TBO_FOOTER_LINKS, href)

	def assertTboTeamAlert(self, kwargs: dict, admin_link: str):
		"""Spec 6.3: the team's alert goes to the TBO inbox; today's sender, and its link stays on the
		GrowthX admin, which only staff use."""
		self.assertEqual(kwargs["recipients"], [TBO_INBOX])
		self.assertIsNone(kwargs.get("sender"))
		self.assertIn(f'href="{admin_link}"', kwargs["message"])

	def test_tbo_forgot_password_no_growthx(self):
		kwargs = self._forgot_password(self.email)
		# their Team Back Office portal password: their ERPNext site has its own, separate login
		self.assertTboCustomerEmail(kwargs, "Reset your Team Back Office portal password")
		reset = deck(self._email())
		self.assertEqual(
			reset["intro"], ["We received a request to reset your Team Back Office portal password."]
		)
		self.assertEqual(
			reset["closing"],
			[
				"The link works once and expires in 24 hours. This password is only for the Team Back Office"
				" portal: your ERPNext site has its own sign-in. If you didn't ask for this, you can ignore this"
				" email: your password stays as it is."
			],
		)
		self.assertEqual(reset["button"], ("Reset password", f"{PORTAL}/reset-password?key=KEY", False))
		self.assertLayoutEmail(kwargs, "tbo", reset)
		key = re.search(rf'href="{PORTAL}/reset-password\?key=([0-9a-f]+)"', kwargs["message"]).group(1)
		self.assertEqual(frappe.db.get_value("User", self.user, "reset_password_key"), sha256_hash(key))

	def test_tbo_send_invite_no_growthx(self):
		kwargs = self._invite(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, "Pay for your ERPNext site")
		self.assertRegex(kwargs["message"], rf'href="{PORTAL}/reset-password\?key=[0-9a-f]+"')
		self.assertIn(f'href="{PORTAL}/forgot-password"', kwargs["message"])
		invite = deck(self._email())
		# billed through the company; the password is their Team Back Office portal password (R10)
		self.assertEqual(
			invite["intro"][0],
			"Your ERPNext site acme-erp.example.com is now billed through Team Back Office.",
		)
		self.assertEqual(invite["items"], [("TBO Cloud, Direct Monthly plan (1 month)", 1, PRICE, PRICE)])
		self.assertEqual(
			invite["closing"],
			[
				"First set your Team Back Office portal password with the button below, so you can sign in"
				f" with {self.email}. Online payment isn't open yet. If you have any questions, write to"
				f" {TBO_INBOX}.",
				"The link works once and expires in 24 hours. After that, use"
				f" [Forgot password]({PORTAL}/forgot-password) to get a new one. This password is only for the"
				" Team Back Office portal: your ERPNext site keeps its own sign-in.",
			],
		)
		self.assertLayoutEmail(kwargs, "tbo", invite)

	def test_tbo_send_payment_link_no_growthx(self):
		kwargs = self._payment_link(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, "Your TBO Cloud payment for acme-erp.example.com")  # the product
		self.assertIn(f'href="{PORTAL}/customer/billing"', kwargs["message"])
		self.assertRegex(kwargs["message"], rf'href="{PORTAL}/reset-password\?key=[0-9a-f]+"')
		link = deck(self._email())
		self.assertEqual(
			link["intro"], ["Here are the payment details for your TBO Cloud plan for acme-erp.example.com."]
		)
		self.assertEqual(
			link["closing"], [pw_new(f"{PORTAL}/reset-password?key=KEY", "24 hours"), pay_off("tbo")]
		)
		self.assertLayoutEmail(kwargs, "tbo", link)
		frappe.db.set_value("GX Brand", "tbo", "product_name", "TBO Cloud ERP")  # the brand's setting
		self.assertEqual(
			self._payment_link(self.user, self.account)["subject"],
			"Your TBO Cloud ERP payment for acme-erp.example.com",
		)

	def test_tbo_email_staff_reply_no_growthx(self):
		ticket, kwargs = self._staff_reply(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, f"Re: [{ticket.name}] Invoice wrong", reply_to=None)
		self.assertIn(
			f"Priya from Team Back Office support replied to your ticket {ticket.name}.", kwargs["message"]
		)
		self.assertIn(f'href="{PORTAL}/customer/support/{ticket.name}"', kwargs["message"])
		self.assertLayoutEmail(kwargs, "tbo", staff_reply(ticket.name, "tbo"), reply_to=None)
		frappe.db.set_value("GX Brand", "tbo", "display_name", "TBO Group")  # the brand's setting
		ticket, _ = self._staff_reply(self.user, self.account)
		self.assertEqual(
			deck(self._email())["intro"],
			[f"Priya from TBO Group support replied to your ticket {ticket.name}."],
		)

	def test_tbo_email_new_ticket_to_tbo_inbox(self):
		ticket, kwargs = self._new_ticket(self.user, self.account)
		self.assertTboTeamAlert(kwargs, f"{GROWTHX_WEB}/admin/support/{ticket.name}")
		self.assertTeamAlert(kwargs, gx_new_ticket(ticket.name, self.email), TBO_INBOX, self.email)

	def test_tbo_email_account_closure_ticket_to_tbo_inbox(self):
		ticket, kwargs = self._account_closure_ticket(self.user, self.account)
		self.assertTboTeamAlert(kwargs, f"{GROWTHX_WEB}/admin/support/{ticket.name}")
		self.assertEqual(self.layout_send.call_args.args[0], "growthx")
		self.assertEqual(kwargs["reply_to"], self.email)
		self.assertIn("asked to close their account", deck(self._email())["intro"][0])

	def test_tbo_email_customer_reply_to_tbo_inbox(self):
		ticket, kwargs = self._customer_reply(self.user, self.account)
		self.assertTboTeamAlert(kwargs, f"{GROWTHX_WEB}/admin/support/{ticket.name}")
		self.assertTeamAlert(kwargs, gx_customer_reply(ticket.name), TBO_INBOX, self.email)

	def test_tbo_contact_request_to_tbo_inbox(self):
		kwargs = self._contact(self.user)
		self.assertEqual(kwargs["recipients"], [TBO_INBOX])
		self.assertIsNone(kwargs.get("sender"))
		self.assertEqual(kwargs["reply_to"], VISITOR)
		expected = gx_contact(kwargs["reference_name"], self.account.name)
		self.assertTeamAlert(kwargs, expected, TBO_INBOX, VISITOR)

	def test_sender_and_inbox_by_brand(self):
		self.assertEqual(brands.sender("tbo"), TBO_SENDER)
		self.assertIsNone(brands.sender("growthx"))  # the default outgoing Email Account
		self.assertEqual(rules.support_inbox("tbo"), TBO_INBOX)
		self.assertEqual(rules.support_inbox(), GX_INBOX)
		self.assertEqual(brands.settings("growthx").support_email, GX_INBOX)
		with patch.dict(frappe.local.conf, {"growthx_support_email": "help@example.com"}):
			self.assertEqual(rules.support_inbox("growthx"), "help@example.com")
			self.assertEqual(brands.settings("growthx").support_email, "help@example.com")
			self.assertEqual(rules.support_inbox("tbo"), TBO_INBOX)
		self.assertEqual(brands.mail_kwargs("growthx"), {})  # GrowthX email arguments stay as they were
		self.assertEqual(brands.mail_kwargs("tbo"), {"sender": TBO_SENDER, "reply_to": TBO_INBOX})

	def test_growthx_support_email_is_where_support_mail_goes(self):
		"""R1: settings("growthx").support_email is support_inbox("growthx"), even with the record's field set."""
		frappe.db.set_value("GX Brand", "growthx", "support_email", "elsewhere@example.com")
		self.assertEqual(brands.settings("growthx").support_email, GX_INBOX)
		self.assertEqual(rules.support_inbox("growthx"), GX_INBOX)


class TestPayForSiteBrand(BrandEmailCase):
	"""/pay_for_site sends a tbo account's visitor to the portal's sign-in and Billing page."""

	def assertRedirect(self, host: str, location: str):
		response = pay_for_site.response(host)
		self.assertEqual((response.status_code, response.headers.get("Location")), (302, location), host)

	def test_pay_for_site_tbo_redirects_to_portal(self):
		_, account = self._customer("pay-tbo", DIRECT, site="acme-tbo.example.com")
		self._customer("pay-gx", APP, site="acme-gx.example.com")
		tenant = frappe.db.get_value("GX Tenant", {"account": account.name})
		self.assertEqual(pay_for_site.billed_tenant("acme-tbo.example.com"), tenant)
		self.assertRedirect("acme-tbo.example.com", PORTAL + BILLING)
		# a custom domain only Press's site list knows: the other way a Direct site is found
		site_sync.report_platform_sites(
			json.dumps([{"site": "acme-tbo.example.com", "domains": ["erp.acme-tbo.example.com"]}])
		)
		self.assertEqual(pay_for_site.billed_tenant("erp.acme-tbo.example.com"), tenant)
		self.assertRedirect("erp.acme-tbo.example.com", PORTAL + BILLING)
		# a GrowthX customer still goes to the website
		self.assertRedirect("acme-gx.example.com", GROWTHX_WEB + BILLING)
		self.assertIsNone(pay_for_site.billed_tenant("unknown.example.com"))

	def test_pay_for_site_switch_off_growthx(self):
		self._customer("pay-off", DIRECT, site="acme-off.example.com")
		self._switch(0)
		self.assertRedirect("acme-off.example.com", GROWTHX_WEB + BILLING)


# ---------------------------------------------------------------- the billing email builders

NAME = "Priya Nair"
WORST_NAME = "Sree Lakshmi Narasimha Agro Exports & Cold Storage Pvt. Ltd."  # 60 characters
# The copy deck's realistic sample per brand (core-payment-link and the renewal emails)
SAMPLE = {
	"growthx": {
		"site": "nairtextiles.tbogrowthx.com",
		"plan_name": "Starter",
		"billing": "billed monthly",
		"price": "₹ 1,499.00 incl. GST",
		"item": "Billax, Starter plan (1 month)",
	},
	"tbo": {
		"site": "nairtextiles.tbo365.io",
		"plan_name": "Standard",
		"billing": "billed monthly",
		"price": "₹ 2,950.00 incl. GST",
		"item": "TBO Cloud, Standard plan (1 month)",
	},
}


def money_rows(sample: dict, due_date: str | None) -> list[str]:
	"""The details rows every money email starts with (copy deck: Site, Plan, Amount, Due date)."""
	rows = [f"Site: {sample['site']}", f"Plan: {sample['plan_name']}, {sample['billing']}"]
	rows.append(f"Amount: {sample['price']}")
	return [*rows, f"Due date: {due_date}"] if due_date else rows


def money_items(sample: dict) -> dict:
	"""The items table and total row of a money email: the plan's line, quantity 1."""
	price = sample["price"]
	return {"items": [(sample["item"], 1, price, price)], "total": ("Total due", price)}


class BuilderCase(IntegrationTestCase):
	"""The builders read only the brand (its names, inbox and website); GrowthX's website is GROWTHX_WEB."""

	def setUp(self):
		frappe.set_user("Administrator")
		brands.ensure_brands()
		self.conf = patch.dict(frappe.local.conf, {"growthx_web_url": GROWTHX_WEB})
		self.conf.start()

	def tearDown(self):
		self.conf.stop()
		frappe.db.rollback()

	def assertDeck(self, email: Email, expected: dict, msg=None):
		self.assertEqual(deck(email), expected, msg)


class TestDirectEmailBuilders(BuilderCase):
	def test_core_direct_invite(self):
		price = "₹ 2,950.00 incl. GST"
		email = "priya@nairtextiles.in"
		for brand in brands.BRANDS:
			portal = brand == "tbo"
			web = WEB[brand]
			link = f"{web}/reset-password?key=KEY"
			item = (
				"TBO Cloud, Standard plan (1 month)" if portal else "ERPNext Direct, Standard plan (1 month)"
			)
			values = {
				"name": NAME,
				"site": "erp.nairtextiles.in",
				"plan_name": "Standard",
				"billing": "billed monthly",
				"price": price,
				"item": item,
				"due_date": "26 Dec 2026",
				"email": email,
				"password_link": link,
				"link_lifetime": "24 hours",
			}
			password = "your Team Back Office portal password" if portal else "your password"
			after = (
				"The link works once and expires in 24 hours. After that, use"
				f" [Forgot password]({web}/forgot-password) to get a new one."
			)
			if portal:
				after += " This password is only for the Team Back Office portal: your ERPNext site keeps its own sign-in."
			billed = f"Your ERPNext site erp.nairtextiles.in is now billed through {'Team Back Office' if portal else 'GrowthX'}."
			expected = {
				"subject": "Pay for your ERPNext site" if portal else "Pay for your ERPNext site on GrowthX",
				"label": "PENDING PAYMENT",
				"tone": "attention",
				"title": "Your ERPNext site is ready for payment",
				"greeting": NAME,
				"intro": [billed, f"Your first payment of {price} is due today."],
				"details_heading": "Payment details",
				"details": [
					"Site: erp.nairtextiles.in",
					"Plan: Standard, billed monthly",
					f"Amount: {price}",
					"Due date: 26 Dec 2026",
					f"Sign-in email: {email}",
				],
				"items": [(item, 1, price, price)],
				"total": ("Total due", price),
				"button": ("Set password and pay", link, True),
				"closing": [
					f"First set {password} with the button below. Then sign in with {email} and pay on your billing"
					" page, securely on PayU by card, UPI or net banking.",
					after,
				],
			}
			self.assertDeck(billing.core_direct_invite(brand, **values, online=True), expected, brand)

			# billing starts later
			self.assertDeck(
				billing.core_direct_invite(brand, **values, starts_later=True, online=True),
				{
					**expected,
					"intro": [
						billed,
						f"Your first payment of {price} is due on 26 Dec 2026. You can pay any time before then.",
					],
				},
				brand,
			)

			# online payment off: no pay button, and no promise of a later email (spec 6.2, settled point 4)
			off = billing.core_direct_invite(brand, **values, online=False)
			off_expected = {
				**expected,
				"title": "Your ERPNext site is awaiting payment",
				"button": ("Set password", link, False),
				"closing": [
					f"First set {password} with the button below, so you can sign in with {email}. Online payment"
					f" isn't open yet. If you have any questions, write to {INBOX[brand]}.",
					after,
				],
			}
			self.assertDeck(off, off_expected, brand)
			self.assertNotIn("email you", " ".join(lines(off, brand)))

			# billing starts later with online payment off: the due date only, no "You can pay any time before
			# then." (copy deck, controller ruling 15 Dec)
			later_off = billing.core_direct_invite(brand, **values, starts_later=True, online=False)
			self.assertDeck(
				later_off,
				{**off_expected, "intro": [billed, f"Your first payment of {price} is due on 26 Dec 2026."]},
				brand,
			)
			self.assertNotIn("any time before then", " ".join(lines(later_off, brand)))

			# already paid offline: nothing to pay, whether online payment is on or off
			paid = {
				"subject": "Set your Team Back Office portal password"
				if portal
				else "Set your GrowthX password for your ERPNext site",
				"label": "PAID",
				"tone": "success",
				"title": "Your payment is recorded",
				"greeting": NAME,
				"intro": [
					billed,
					"We've recorded your payment, so there's nothing to pay now. Your plan runs until 25 Jan 2027.",
				],
				"details_heading": "Payment details",
				"details": [
					"Site: erp.nairtextiles.in",
					"Plan: Standard, billed monthly",
					"Paid until: 25 Jan 2027",
					f"Sign-in email: {email}",
				],
				"items": [],
				"total": None,
				"button": ("Set password", link, False),
				"closing": [f"Set {password} with the button below, so you can sign in with {email}.", after],
			}
			for online in (True, False):
				self.assertDeck(
					billing.core_direct_invite(
						brand, **values, paid_offline=True, period_end="25 Jan 2027", online=online
					),
					paid,
					brand,
				)
			# a lifetime plan paid offline
			lifetime = billing.core_direct_invite(
				brand, **{**values, "billing": "one-time payment"}, paid_offline=True, online=True
			)
			self.assertDeck(
				lifetime,
				{
					**paid,
					"intro": [
						billed,
						"We've recorded your payment, so there's nothing to pay now. Your plan is paid for life.",
					],
					"details": [
						"Site: erp.nairtextiles.in",
						"Plan: Standard, one-time payment",
						f"Sign-in email: {email}",
					],
				},
				brand,
			)

			# rendered: the set-password and Forgot password links work; the button's link is written out
			html_message = layout.render(brand, billing.core_direct_invite(brand, **values, online=True))
			self.assertIn(f'href="{link}"', html_message)
			self.assertIn(f'href="{web}/forgot-password"', html_message)
			text = lines(billing.core_direct_invite(brand, **values, online=True), brand)
			self.assertIn(link, text)
			self.assertIn(after.replace(f"[Forgot password]({web}/forgot-password)", "Forgot password"), text)

	def test_core_payment_link(self):
		for brand in brands.BRANDS:
			s, product, web = SAMPLE[brand], PRODUCT[brand], WEB[brand]
			values = {"name": NAME, **s, "due_date": "26 Dec 2026"}
			expected = {
				"subject": f"Your {product} payment for {s['site']}",
				"label": "PENDING PAYMENT",
				"tone": "attention",
				"title": "Your plan is ready for payment",
				"greeting": NAME,
				"intro": [f"Here are the payment details for your {product} plan for {s['site']}."],
				"details_heading": "Payment details",
				"details": money_rows(s, "26 Dec 2026"),
				**money_items(s),
				"button": ("Pay now", f"{web}/customer/billing", True),
				"closing": [PAY_ON],
			}
			self.assertDeck(billing.core_payment_link(brand, **values, online=True), expected, brand)
			# no day 0: no due date row
			self.assertDeck(
				billing.core_payment_link(brand, **{**values, "due_date": None}, online=True),
				{**expected, "details": money_rows(s, None)},
				brand,
			)
			# no password yet: S-PW-NEW first
			link = f"{web}/reset-password?key=KEY"
			with_password = billing.core_payment_link(
				brand, **values, password_link=link, link_lifetime="20 minutes", online=True
			)
			self.assertDeck(
				with_password, {**expected, "closing": [pw_new(link, "20 minutes"), PAY_ON]}, brand
			)
			text = lines(with_password, brand)
			self.assertIn(
				"You haven't set a password yet: set your password first, so you can sign in. The link works once"
				" and expires in 20 minutes.",
				text,
			)
			self.assertIn(f'href="{link}"', layout.render(brand, with_password))
			# online payment off
			off = {
				**expected,
				"title": "Your plan is awaiting payment",
				"button": ("Open billing page", f"{web}/customer/billing", False),
			}
			self.assertDeck(
				billing.core_payment_link(brand, **values, online=False),
				{**off, "closing": [pay_off(brand)]},
				brand,
			)
			self.assertDeck(
				billing.core_payment_link(
					brand, **values, password_link=link, link_lifetime="24 hours", online=False
				),
				{**off, "closing": [pw_new(link, "24 hours"), pay_off(brand)]},
				brand,
			)

		# the worst case: no person's name (the account's), the longest site, a long plan, billed yearly
		worst = billing.core_payment_link(
			"growthx",
			name=WORST_NAME,
			site="sreelakshmi-narasimha-agroexport.tbogrowthx.com",
			plan_name="Annual Enterprise with Priority Support",
			billing="billed yearly",
			price="₹ 59,999.00 no GST (export of services)",
			item="Billax, Annual Enterprise with Priority Support plan (1 year)",
			due_date="26 Dec 2026",
			online=True,
		)
		self.assertEqual(deck(worst)["greeting"], WORST_NAME)
		self.assertIn("Plan: Annual Enterprise with Priority Support, billed yearly", deck(worst)["details"])
		self.assertIn(f"Hello {WORST_NAME},", lines(worst, "growthx"))
		no_name = billing.core_payment_link("growthx", name=None, **SAMPLE["growthx"], online=True)
		self.assertIsNone(no_name.greeting_name)  # no greeting line

	def test_core_password_reset(self):
		"""core-password-reset in both brands (copy deck), with the deck's sample values, both lifetimes."""
		for brand in brands.BRANDS:
			for lifetime in ("24 hours", "20 minutes"):
				link = f"{WEB[brand]}/reset-password?key=KEY"
				email = account_emails.core_password_reset(
					brand, name=NAME, email="priya@nairtextiles.in", reset_link=link, link_lifetime=lifetime
				)
				password = "Team Back Office portal password" if brand == "tbo" else "GrowthX password"
				only = (
					" This password is only for the Team Back Office portal: your ERPNext site has its own sign-in."
					if brand == "tbo"
					else ""
				)
				self.assertDeck(
					email,
					{
						"subject": f"Reset your {password}",
						"label": "PASSWORD RESET",
						"tone": "info",
						"title": "Reset your password",
						"greeting": NAME,
						"intro": [f"We received a request to reset your {password}."],
						"details_heading": "Your account",
						"details": ["Email: priya@nairtextiles.in"],
						"items": [],
						"total": None,
						"button": ("Reset password", link, False),
						"closing": [
							f"The link works once and expires in {lifetime}.{only} If you didn't ask for this, you can"
							" ignore this email: your password stays as it is."
						],
					},
					(brand, lifetime),
				)
		# a desk edit of the tbo Display Name shows in the next email (Review Focus 5)
		frappe.db.set_value("GX Brand", "tbo", "display_name", "TBO Group")
		email = account_emails.core_password_reset(
			"tbo", name=None, email="a@example.com", reset_link=f"{PORTAL}/x", link_lifetime="24 hours"
		)
		self.assertEqual(email.subject, "Reset your TBO Group portal password")
		self.assertIsNone(email.greeting_name)

	def test_billing_and_period_labels(self):
		"""{billing} and {period} (copy deck 1.3), from GX Plan billing_interval; n days (F-DATE)."""
		self.assertEqual(
			[billing.billing_label(interval) for interval in ("month", "year", "one_time")],
			["billed monthly", "billed yearly", "one-time payment"],
		)
		self.assertEqual(
			[
				billing.item_label("Billax, Starter plan", interval)
				for interval in ("month", "year", "one_time")
			],
			[
				"Billax, Starter plan (1 month)",
				"Billax, Starter plan (1 year)",
				"Billax, Starter plan (one-time payment)",
			],
		)
		self.assertEqual([billing.in_days(n) for n in (1, 3, 7)], ["1 day", "3 days", "7 days"])


# The gallery's money emails with their realistic sample (each gets an online-payment-off variant, "-online-off")
ONLINE_OFF_PARENTS = (
	"core-payment-link",
	"renewal-paid-reminder",
	"renewal-paid-reminder-first-payment",
	"renewal-paid-expired",
	"renewal-first-due",
	"renewal-paid-warning",
	"renewal-paid-final",
	"renewal-suspended",
)


class TestGalleryVariants(BuilderCase):
	"""The gallery shows Arun each variant that has its own copy (copy deck): the Direct invite paid offline,
	with online payment off and with billing starting later, and each realistic money email with online payment
	off. Each variant is its parent sample with only the deck's differences, in the same brands as its
	parent."""

	def setUp(self):
		super().setUp()
		gallery.load()

	def sample(self, email_id: str, brand: str) -> dict:
		builder, _ = gallery.SAMPLES[email_id]
		return deck(builder(brand))

	def assertSameBrands(self, variant: str, parent: str):
		self.assertIn(variant, gallery.SAMPLES)
		self.assertIs(gallery.SAMPLES[variant][1], gallery.SAMPLES[parent][1], variant)

	def test_direct_invite_variants(self):
		email = "priya@nairtextiles.in"
		for variant in ("paid-offline", "online-off", "starts-later"):
			self.assertSameBrands(f"core-direct-invite-{variant}", "core-direct-invite")
		for brand in brands.BRANDS:
			portal = brand == "tbo"
			password = "your Team Back Office portal password" if portal else "your password"
			parent = self.sample("core-direct-invite", brand)
			link = parent["button"][1]
			billed, after = parent["intro"][0], parent["closing"][1]
			self.assertEqual(
				parent["button"], ("Set password and pay", link, True)
			)  # online payment on, due today
			self.assertEqual(
				self.sample("core-direct-invite-starts-later", brand),
				{
					**parent,
					"intro": [
						billed,
						"Your first payment of ₹ 2,950.00 incl. GST is due on 26 Dec 2026. You can pay any time"
						" before then.",
					],
				},
				brand,
			)
			self.assertEqual(
				self.sample("core-direct-invite-online-off", brand),
				{
					**parent,
					"title": "Your ERPNext site is awaiting payment",
					"button": ("Set password", link, False),
					"closing": [
						f"First set {password} with the button below, so you can sign in with {email}. {pay_off(brand)}",
						after,
					],
				},
				brand,
			)
			self.assertEqual(
				self.sample("core-direct-invite-paid-offline", brand),
				{
					**parent,
					"subject": "Set your Team Back Office portal password"
					if portal
					else "Set your GrowthX password for your ERPNext site",
					"label": "PAID",
					"tone": "success",
					"title": "Your payment is recorded",
					"intro": [
						billed,
						"We've recorded your payment, so there's nothing to pay now. Your plan runs until 25 Jan 2027.",
					],
					"details": [
						"Site: erp.nairtextiles.in",
						"Plan: Standard, billed monthly",
						"Paid until: 25 Jan 2027",
						f"Sign-in email: {email}",
					],
					"items": [],
					"total": None,
					"button": ("Set password", link, False),
					"closing": [
						f"Set {password} with the button below, so you can sign in with {email}.",
						after,
					],
				},
				brand,
			)

	def test_money_emails_with_online_payment_off(self):
		"""Open billing page (teal) instead of the pay button, and S-PAY-OFF instead of S-PAY-ON (after the
		password line, if any); the payment link's title also changes."""
		for parent_id in ONLINE_OFF_PARENTS:
			variant_id = f"{parent_id}-online-off"
			self.assertSameBrands(variant_id, parent_id)
			for brand in brands.BRANDS:
				with self.subTest(email=variant_id, brand=brand):
					parent = self.sample(parent_id, brand)
					_, url, pay = parent["button"]
					self.assertIs(pay, True)  # the parent has online payment on
					self.assertEqual(parent["closing"][-1], PAY_ON)
					expected = {
						**parent,
						"button": ("Open billing page", url, False),
						"closing": [*parent["closing"][:-1], pay_off(brand)],
					}
					if parent_id == "core-payment-link":
						expected["title"] = "Your plan is awaiting payment"
					self.assertEqual(self.sample(variant_id, brand), expected)


TICKET = "TKT-00042"
TICKET_SUBJECT = "Invoice shows the wrong GST number"


class TestSupportEmailBuilders(BuilderCase):
	"""emails/support.py against the copy deck, with its sample values. The team alerts are always the GrowthX
	wording; the staff reply is in the customer's brand."""

	def test_support_new_ticket(self):
		email = support_emails.support_new_ticket(
			"growthx",
			ticket_id=TICKET,
			ticket_subject=TICKET_SUBJECT,
			account_name="Nair Textiles Pvt Ltd",
			customer_email="priya@nairtextiles.in",
			category="Billing",
			priority="Normal",
			message_text="Hello team,\nOur invoice shows the wrong GST number.\nPlease correct it.",
		)
		expected = {
			"subject": f"New ticket [{TICKET}] {TICKET_SUBJECT}",
			"label": "NEW TICKET",
			"tone": "info",
			"title": TICKET_SUBJECT,
			"greeting": None,
			"intro": ["Nair Textiles Pvt Ltd opened a new support ticket."],
			"details_heading": "Ticket",
			"details": [
				f"Ticket: {TICKET}",
				f"Subject: {TICKET_SUBJECT}",
				"Customer: Nair Textiles Pvt Ltd (priya@nairtextiles.in)",
				"Category: Billing",
				"Priority: Normal",
				"Message: Hello team,<br>Our invoice shows the wrong GST number.<br>Please correct it.",
			],
			"items": [],
			"total": None,
			"button": ("Open in admin", f"{GROWTHX_WEB}/admin/support/{TICKET}", False),
			"closing": [TEAM_REPLY],
		}
		self.assertDeck(email, expected)

		# The ticket Core opens when it can't close an account (copy deck variant): no Message row.
		email = support_emails.support_new_ticket(
			"growthx",
			ticket_id=TICKET,
			ticket_subject="Close my account",
			account_name="Nair Textiles Pvt Ltd",
			customer_email="priya@nairtextiles.in",
			category="Billing",
			priority="High",
			message_text=customer_api.DELETION_TICKET_MESSAGE,
			account_closure=True,
		)
		expected.update(
			subject=f"New ticket [{TICKET}] Close my account",
			title="Close my account",
			intro=[
				"Nair Textiles Pvt Ltd asked to close their account, and Core couldn't do it automatically because a"
				" payment or invoice needs attention. Core opened this ticket for the team. The reason is in the"
				" ticket's internal note and in the Error Log.",
				"The customer was told that our team will contact them.",
			],
			details=[
				f"Ticket: {TICKET}",
				"Subject: Close my account",
				"Customer: Nair Textiles Pvt Ltd (priya@nairtextiles.in)",
				"Category: Billing",
				"Priority: High",
			],
		)
		self.assertDeck(email, expected)

		# No customer address: the account alone, never "None" or empty brackets.
		email = support_emails.support_new_ticket(
			"growthx",
			ticket_id=TICKET,
			ticket_subject=TICKET_SUBJECT,
			account_name="Nair Textiles Pvt Ltd",
			customer_email=None,
			category="Billing",
			priority="Normal",
			message_text="x",
		)
		self.assertIn("Customer: Nair Textiles Pvt Ltd", deck(email)["details"])

	def test_support_staff_reply(self):
		"""In the customer's brand; the message keeps its line breaks, escaped."""
		for brand, company in (("growthx", "GrowthX"), ("tbo", "Team Back Office")):
			email = support_emails.support_staff_reply(
				brand,
				name=NAME,
				staff_name="Rahul Varma",
				ticket_id=TICKET,
				ticket_subject=TICKET_SUBJECT,
				message_text="We've corrected it.\n\nThe new invoice is on your <invoices> page.",
			)
			self.assertDeck(
				email,
				{
					"subject": f"Re: [{TICKET}] {TICKET_SUBJECT}",
					"label": "NEW REPLY",
					"tone": "info",
					"title": "We replied to your ticket",
					"greeting": NAME,
					"intro": [f"Rahul Varma from {company} support replied to your ticket {TICKET}."],
					"details_heading": "Your ticket",
					"details": [
						f"Ticket: {TICKET}",
						f"Subject: {TICKET_SUBJECT}",
						"Reply: We&#39;ve corrected it.<br><br>The new invoice is on your &lt;invoices&gt; page.",
					],
					"items": [],
					"total": None,
					"button": ("Open ticket", f"{WEB[brand]}/customer/support/{TICKET}", False),
					"closing": [REPLY_PORTAL],
				},
				brand,
			)
		email = support_emails.support_staff_reply(
			"tbo", name=None, staff_name="Rahul Varma", ticket_id=TICKET, ticket_subject="x", message_text="y"
		)
		self.assertIsNone(email.greeting_name)

	def test_support_customer_reply(self):
		email = support_emails.support_customer_reply(
			"growthx",
			customer_name=NAME,
			ticket_id=TICKET,
			ticket_subject=TICKET_SUBJECT,
			message_text="Thanks, the corrected invoice looks right.",
		)
		self.assertDeck(
			email,
			{
				"subject": f"Customer reply [{TICKET}] {TICKET_SUBJECT}",
				"label": "CUSTOMER REPLY",
				"tone": "info",
				"title": TICKET_SUBJECT,
				"greeting": None,
				"intro": [f"{NAME} replied to ticket {TICKET}."],
				"details_heading": "Ticket",
				"details": [
					f"Ticket: {TICKET}",
					f"Subject: {TICKET_SUBJECT}",
					"Message: Thanks, the corrected invoice looks right.",
				],
				"items": [],
				"total": None,
				"button": ("Open in admin", f"{GROWTHX_WEB}/admin/support/{TICKET}", False),
				"closing": [TEAM_REPLY],
			},
		)

	def test_contact_request(self):
		"""The website's Contact form; the customer Support form; the Company and Customer account rows and the
		subject's company only when there is one."""
		core_url = f"{frappe.utils.get_url()}/desk/gx-contact-request/GXC-00017"
		email = support_emails.contact_request(
			"growthx",
			request_id="GXC-00017",
			sender_name="Arvind Shah",
			sender_email="arvind@shahfoods.in",
			sender_company="Shah Foods",
			account_id=None,
			message_text="We run three restaurants in Kochi.\nCould someone call us?",
			source="contact",
		)
		expected = {
			"subject": "Contact request from Arvind Shah (Shah Foods)",
			"label": "CONTACT REQUEST",
			"tone": "info",
			"title": "Message from Arvind Shah",
			"greeting": None,
			"intro": ["Arvind Shah sent a message through the website's Contact form."],
			"details_heading": "Message",
			"details": [
				"Request: GXC-00017",
				"Name: Arvind Shah",
				"Email: arvind@shahfoods.in",
				"Company: Shah Foods",
				"Message: We run three restaurants in Kochi.<br>Could someone call us?",
			],
			"items": [],
			"total": None,
			"button": ("Open in Core", core_url, False),
			"closing": [
				"Reply to this email to answer Arvind Shah: your reply goes to arvind@shahfoods.in.",
				"Opening the request in Core needs a Core login.",
			],
		}
		self.assertDeck(email, expected)

		email = support_emails.contact_request(
			"growthx",
			request_id="GXC-00017",
			sender_name="Arvind Shah",
			sender_email="arvind@shahfoods.in",
			sender_company=None,
			account_id="GXA-00012",
			message_text="We run three restaurants in Kochi.\nCould someone call us?",
			source="support",
		)
		expected.update(
			subject="Support request from Arvind Shah",
			label="SUPPORT REQUEST",
			intro=["Arvind Shah sent a message through the customer Support form."],
			details=[
				"Request: GXC-00017",
				"Name: Arvind Shah",
				"Email: arvind@shahfoods.in",
				"Customer account: GXA-00012",
				"Message: We run three restaurants in Kochi.<br>Could someone call us?",
			],
		)
		self.assertDeck(email, expected)

	def test_labels(self):
		"""{category} and {priority} (copy deck 1.5)."""
		self.assertEqual(
			[support_emails.category_label(c) for c in rules.CATEGORIES],
			["Billing", "Technical", "Site", "Other"],
		)
		self.assertEqual(
			[support_emails.priority_label(p) for p in rules.PRIORITIES], ["Low", "Normal", "High", "Urgent"]
		)


def _text(html: str) -> str:
	"""What a reader sees of some HTML: tags and comments dropped, whitespace collapsed."""
	return " ".join(re.sub(r"<[^>]*>", " ", html).split())


NO_ACCOUNT = (
	"GrowthX email footer: left in System Settings, as there is no default outgoing Email Account to move it"
	" to yet.\n"
)


def _printed(fn) -> str:
	"""Call fn; what it printed."""
	out = io.StringIO()
	with redirect_stdout(out):
		fn()
	return out.getvalue()


class TestFooterPatch(IntegrationTestCase):
	"""install.move_footer_to_email_account, run by patches/v1/footer_to_email_account and after every migrate:
	GrowthX's footer line moves from System Settings (under every email, whichever account sends it) to the
	default outgoing Email Account."""

	def setUp(self):
		frappe.set_user("Administrator")
		# No default outgoing account but the ones a test makes, whatever this site has (rolled back).
		frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
		# System Settings as install.py left them before this change
		install._set_system_setting("disable_standard_email_footer", 1)
		install._set_system_setting("email_footer_address", install.EMAIL_FOOTER)

	def tearDown(self):
		frappe.db.rollback()
		# Email reads the footer from the defaults cache, which the rollback doesn't reset.
		clear_defaults_cache("__default")

	def _account(self, footer: str | None = None, default: int = 1) -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "Email Account",
					"email_account_name": "Brand Footer Test",
					"email_id": "noreply@footer-test.example.com",
					"enable_outgoing": 1,
					"default_outgoing": default,
					"smtp_server": "smtp.footer-test.example.com",
					"awaiting_password": 1,
					"footer": footer,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	def _execute(self) -> str:
		"""Run the patch; what it printed."""
		from growthx_core.patches.v1 import footer_to_email_account

		return _printed(footer_to_email_account.execute)

	def _footer(self, account: str) -> str:
		return get_footer(frappe.get_doc("Email Account", account))

	def _system_footer(self):
		return (
			frappe.db.get_single_value("System Settings", "email_footer_address"),
			frappe.db.get_default("email_footer_address"),
		)

	def _state(self, account: str):
		return (
			frappe.db.get_value("Email Account", account, ["footer", "modified"]),
			self._system_footer(),
			cint(frappe.db.get_single_value("System Settings", "disable_standard_email_footer")),
		)

	def test_footer_patch_moves_footer(self):
		account = self._account()
		before = self._footer(account)
		self.assertIn(install.EMAIL_FOOTER, _text(before))

		self.assertEqual(self._execute(), "")

		self.assertEqual(frappe.db.get_value("Email Account", account, "footer"), install.EMAIL_FOOTER)
		self.assertFalse(any(self._system_footer()))
		self.assertEqual(
			cint(frappe.db.get_single_value("System Settings", "disable_standard_email_footer")), 1
		)
		# A GrowthX email reads the same: the line now comes from the sending account, not System Settings.
		after = self._footer(account)
		self.assertEqual(_text(after), _text(before))
		self.assertNotIn("sender-address", after)
		self.assertIn("email-account-footer", after)
		# Running it again changes nothing.
		state = self._state(account)
		self.assertEqual(self._execute(), "")
		self.assertEqual(self._state(account), state)

	def test_footer_patch_without_a_default_account_changes_nothing(self):
		account = self._account(default=0)
		self.assertEqual(self._execute(), NO_ACCOUNT)
		self.assertFalse(frappe.db.get_value("Email Account", account, "footer"))
		self.assertEqual(self._system_footer(), (install.EMAIL_FOOTER, install.EMAIL_FOOTER))

	def test_apply_settings_moves_footer_once_a_default_account_exists(self):
		"""The patch runs once; apply_settings (after every migrate) finishes the move later."""
		self.assertEqual(_printed(install.apply_settings), NO_ACCOUNT)
		self.assertEqual(self._system_footer(), (install.EMAIL_FOOTER, install.EMAIL_FOOTER))

		account = self._account()
		self.assertEqual(_printed(install.apply_settings), "")
		self.assertEqual(frappe.db.get_value("Email Account", account, "footer"), install.EMAIL_FOOTER)
		self.assertFalse(any(self._system_footer()))
		# and the next migrate changes nothing
		state = self._state(account)
		self.assertEqual(_printed(install.apply_settings), "")
		self.assertEqual(self._state(account), state)

	def test_footer_patch_keeps_footers_someone_set(self):
		account = self._account(footer="Acme Traders, Kochi")
		before = _text(self._footer(account))  # the account's line, then System Settings'
		self.assertEqual(before, f"Acme Traders, Kochi {install.EMAIL_FOOTER}")

		self._execute()

		# The account's own text first, then GrowthX's line once, as a line of its own
		footer = frappe.db.get_value("Email Account", account, "footer")
		self.assertEqual(footer, f"Acme Traders, Kochi<div>{install.EMAIL_FOOTER}</div>")
		self.assertEqual(footer.count(install.EMAIL_FOOTER), 1)
		self.assertFalse(any(self._system_footer()))
		self.assertEqual(_text(self._footer(account)), before)  # GrowthX mail reads the same
		# Running it again changes nothing.
		state = self._state(account)
		self._execute()
		self.assertEqual(self._state(account), state)
		# An account footer that already has the line doesn't get it twice.
		install._set_system_setting("email_footer_address", install.EMAIL_FOOTER)
		self._execute()
		self.assertEqual(frappe.db.get_value("Email Account", account, "footer"), footer)
		self.assertFalse(any(self._system_footer()))
		# A System Settings footer that isn't ours stays where it is.
		install._set_system_setting("email_footer_address", "GrowthX, Kochi")
		self._execute()
		self.assertEqual(self._system_footer(), ("GrowthX, Kochi", "GrowthX, Kochi"))
		self.assertEqual(frappe.db.get_value("Email Account", account, "footer"), footer)
