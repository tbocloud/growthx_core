"""Brand-aware emails: the password reset, the Direct invite and payment link, the support-ticket emails and
the contact form; /pay_for_site's redirect; the footer patch (System Settings → the default Email Account).

The GrowthX golden checks pin today's exact subject and message for a growthx account, and for a Direct-only
account while the tbo switch is off. For a tbo account, the customer's emails come from Team Back Office
(sender, reply-to, wording, portal links only) and the team's alerts go to the TBO inbox; those alerts keep
their links to the GrowthX admin, which only staff use (spec 6.3). frappe.sendmail is patched: nothing is
ever sent."""

import io
import json
import re
from contextlib import redirect_stdout
from unittest.mock import patch

import frappe
from frappe.cache_manager import clear_defaults_cache
from frappe.email.email_body import get_footer
from frappe.tests import IntegrationTestCase
from frappe.utils import cint, sha256_hash

from growthx_core import accounts, brands, direct
from growthx_core import support as rules
from growthx_core.api.v1 import _core, auth, contact
from growthx_core.billing import pay_for_site, site_sync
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


def _key(text: str) -> str:
	"""The text with each set-password key replaced by KEY (a key is random)."""
	return re.sub(r"key=[0-9a-f]+", "key=KEY", text)


# ---------------------------------------------------------------- today's GrowthX emails


def gx_reset(email):
	return {
		"recipients": [email],
		"subject": "Reset your GrowthX password",
		"message": (
			"<p>We received a request to reset your GrowthX password.</p>"
			'<p><a href="https://tbogrowthx.com/reset-password?key=KEY">Choose a new password</a>.'
			" The link works once and expires in 24 hours.</p>"
			"<p>If you didn't ask for this, you can ignore this email.</p>"
		),
	}


def gx_invite(email):
	return {
		"recipients": [email],
		"subject": "Pay for your ERPNext site on GrowthX",
		"message": (
			"<p>Hello Acme Traders,</p>"
			"<p>Your ERPNext site <b>acme-erp.example.com</b> is now billed through GrowthX"
			" (Direct Monthly).</p>"
			'<p><a href="https://tbogrowthx.com/reset-password?key=KEY">Set your password</a> to sign in'
			" to your GrowthX dashboard and pay securely with PayU. The link works once and expires in"
			" 24 hours; after that, use"
			' <a href="https://tbogrowthx.com/forgot-password">Forgot password</a>.</p>'
			f"<p>Sign in at https://tbogrowthx.com/login with {email}.</p>"
		),
	}


def gx_payment_link(email):
	return {
		"recipients": [email],
		"subject": "Your GrowthX payment link",
		"message": (
			"<p>Hello Acme Traders,</p>"
			"<p>Your payment for <b>acme-erp.example.com</b> (Direct Monthly) is due.</p>"
			'<p><a href="https://tbogrowthx.com/customer/billing">Open your billing page</a>, sign in and'
			" press <b>Pay now</b>. You pay securely on PayU with a card, UPI or net banking.</p>"
			"<p>You have not set a password yet:"
			' <a href="https://tbogrowthx.com/reset-password?key=KEY">set it here</a>'
			" (the link works once and expires in 24 hours).</p>"
		),
	}


def gx_new_ticket(tid, email):
	return {
		"recipients": [GX_INBOX],
		"reply_to": email,
		"subject": f"New ticket [{tid}] Invoice wrong",
		"message": (
			f"<p><b>Customer:</b> Acme Traders ({email})<br>"
			"<b>Category:</b> billing &middot; <b>Priority:</b> normal</p>"
			"<p>Hello<br>team</p>"
			f'<p><a href="https://tbogrowthx.com/admin/support/{tid}">Open {tid} in the admin portal</a>'
			" to reply.</p>"
		),
	}


def gx_staff_reply(tid, email):
	return {
		"recipients": [email],
		"reply_to": GX_INBOX,
		"subject": f"Re: [{tid}] Invoice wrong",
		"message": (
			f"<p>Priya from GrowthX support replied to your ticket {tid}:</p>"
			"<p>We fixed it.</p>"
			f'<p><a href="https://tbogrowthx.com/customer/support/{tid}">View the conversation and reply</a>'
			" (sign in required).</p>"
		),
	}


def gx_customer_reply(tid, email):
	return {
		"recipients": [GX_INBOX],
		"reply_to": email,
		"subject": f"Customer reply [{tid}] Invoice wrong",
		"message": (
			f"<p>Asha Nair replied to {tid}:</p>"
			"<p>Thanks<br>again</p>"
			f'<p><a href="https://tbogrowthx.com/admin/support/{tid}">Open the ticket</a> in the admin portal'
			" to reply.</p>"
		),
	}


def gx_contact(name, account):
	return {
		"recipients": [GX_INBOX],
		"reply_to": VISITOR,
		"subject": "Support request from Asha Rao (Sun Co)",
		"message": (
			f"<p><b>Name:</b> Asha Rao<br><b>Email:</b> {VISITOR}<br><b>Company:</b> Sun Co"
			f"<br><b>Customer:</b> {account}</p>"
			"<p>Line one<br>Line two</p>"
			"<p>Reply to this email to answer the sender.</p>"
			f'<p><a href="{frappe.utils.get_url()}/desk/gx-contact-request/{name}">Open {name} in Core</a>'
			" (needs a Core login).</p>"
		),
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
		self.mail = patch.object(frappe, "sendmail")
		self.sendmail = self.mail.start()

	def tearDown(self):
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

	def _invite(self, user, account) -> dict:
		self.sendmail.reset_mock()
		self.assertTrue(direct.send_invite(account, SITE, frappe.get_doc("GX Plan", PLAN), user))
		return self._sent()

	def _payment_link(self, user, account) -> dict:
		self.sendmail.reset_mock()
		plan = frappe.get_doc("GX Plan", PLAN)
		self.assertTrue(direct.send_payment_link(account, SITE, plan, user, with_password=True))
		return self._sent()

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

	# ------------------------------------------------------------ assertions

	def assertGolden(self, kwargs: dict, expected: dict):
		"""Exactly today's email: the same subject, message and addresses, and no sender (the default
		outgoing Email Account)."""
		for field, value in expected.items():
			actual = kwargs.get(field)
			if field == "message":
				actual = _key(actual)
			self.assertEqual(actual, value, field)
		self.assertIsNone(kwargs.get("sender"))
		if "reply_to" not in expected:
			self.assertIsNone(kwargs.get("reply_to"))


class TestGrowthXEmailsUnchanged(BrandEmailCase):
	"""A growthx account (a GrowthX app site) with the tbo switch on: every email is exactly today's."""

	def setUp(self):
		super().setUp()
		self.user, self.account = self._customer("growthx", APP)
		self.email = self.account.contact_email

	def test_growthx_forgot_password_golden(self):
		self.assertGolden(self._forgot_password(self.email), gx_reset(self.email))

	def test_growthx_send_invite_golden(self):
		self.assertGolden(self._invite(self.user, self.account), gx_invite(self.email))

	def test_growthx_send_payment_link_golden(self):
		self.assertGolden(self._payment_link(self.user, self.account), gx_payment_link(self.email))

	def test_growthx_email_new_ticket_golden(self):
		ticket, kwargs = self._new_ticket(self.user, self.account)
		self.assertGolden(kwargs, gx_new_ticket(ticket.name, self.email))

	def test_growthx_email_staff_reply_golden(self):
		ticket, kwargs = self._staff_reply(self.user, self.account)
		self.assertGolden(kwargs, gx_staff_reply(ticket.name, self.email))

	def test_growthx_email_customer_reply_golden(self):
		ticket, kwargs = self._customer_reply(self.user, self.account)
		self.assertGolden(kwargs, gx_customer_reply(ticket.name, self.email))

	def test_growthx_email_support_golden(self):
		kwargs = self._contact(self.user)
		self.assertGolden(kwargs, gx_contact(kwargs["reference_name"], self.account.name))


class TestSwitchOff(BrandEmailCase):
	"""Review Focus 5: with the switch off, a Direct-only account gets exactly today's GrowthX emails."""

	def test_switch_off_direct_account_gets_growthx_emails(self):
		user, account = self._customer("direct-off", DIRECT)
		email = account.contact_email
		self._switch(0)
		self.assertGolden(self._forgot_password(email), gx_reset(email))
		self.assertGolden(self._invite(user, account), gx_invite(email))
		self.assertGolden(self._payment_link(user, account), gx_payment_link(email))
		ticket, kwargs = self._new_ticket(user, account)
		self.assertGolden(kwargs, gx_new_ticket(ticket.name, email))
		ticket, kwargs = self._staff_reply(user, account)
		self.assertGolden(kwargs, gx_staff_reply(ticket.name, email))
		ticket, kwargs = self._customer_reply(user, account)
		self.assertGolden(kwargs, gx_customer_reply(ticket.name, email))
		kwargs = self._contact(user)
		self.assertGolden(kwargs, gx_contact(kwargs["reference_name"], account.name))


class TestTboEmails(BrandEmailCase):
	"""A Direct-only account with the switch on is `tbo`."""

	def setUp(self):
		super().setUp()
		self.user, self.account = self._customer("tbo", DIRECT)
		self.email = self.account.contact_email
		self.assertEqual(brands.account_brand(self.account.name), "tbo")

	def assertTboCustomerEmail(self, kwargs: dict, subject: str):
		"""The leak rule for an email to a tbo customer: no GrowthX anywhere, sent by Team Back Office with
		replies to its inbox, and every link on the portal."""
		self.assertEqual(kwargs["recipients"], [self.email])
		self.assertEqual(kwargs["subject"], subject)
		for field in ("subject", "message"):
			text = kwargs[field].lower()
			self.assertNotIn("growthx", text, field)
			self.assertNotIn("tbogrowthx", text, field)
		self.assertEqual(kwargs["sender"], TBO_SENDER)
		self.assertEqual(kwargs["reply_to"], TBO_INBOX)
		hrefs = re.findall(r'href="([^"]*)"', kwargs["message"])
		self.assertTrue(hrefs)
		for href in hrefs:
			self.assertTrue(href.startswith(PORTAL + "/"), href)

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
		self.assertIn(
			"<p>We received a request to reset your Team Back Office portal password.</p>", kwargs["message"]
		)
		key = re.search(rf'href="{PORTAL}/reset-password\?key=([0-9a-f]+)"', kwargs["message"]).group(1)
		self.assertEqual(frappe.db.get_value("User", self.user, "reset_password_key"), sha256_hash(key))

	def test_tbo_send_invite_no_growthx(self):
		kwargs = self._invite(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, "Pay for your ERPNext site")
		self.assertRegex(kwargs["message"], rf'href="{PORTAL}/reset-password\?key=[0-9a-f]+"')
		self.assertIn(f'href="{PORTAL}/forgot-password"', kwargs["message"])
		self.assertIn(f"Sign in at {PORTAL}/login with {self.email}.", kwargs["message"])

	def test_tbo_send_payment_link_no_growthx(self):
		kwargs = self._payment_link(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, "Your TBO Cloud payment link")  # the product
		self.assertIn(f'href="{PORTAL}/customer/billing"', kwargs["message"])
		self.assertRegex(kwargs["message"], rf'href="{PORTAL}/reset-password\?key=[0-9a-f]+"')
		frappe.db.set_value("GX Brand", "tbo", "product_name", "TBO Cloud ERP")  # the brand's setting
		self.assertEqual(
			self._payment_link(self.user, self.account)["subject"], "Your TBO Cloud ERP payment link"
		)

	def test_tbo_email_staff_reply_no_growthx(self):
		ticket, kwargs = self._staff_reply(self.user, self.account)
		self.assertTboCustomerEmail(kwargs, f"Re: [{ticket.name}] Invoice wrong")
		self.assertIn(
			f"Priya from Team Back Office support replied to your ticket {ticket.name}:", kwargs["message"]
		)
		self.assertIn(f'href="{PORTAL}/customer/support/{ticket.name}"', kwargs["message"])

	def test_tbo_email_new_ticket_to_tbo_inbox(self):
		ticket, kwargs = self._new_ticket(self.user, self.account)
		self.assertTboTeamAlert(kwargs, f"{GROWTHX_WEB}/admin/support/{ticket.name}")
		self.assertEqual(kwargs["reply_to"], self.email)

	def test_tbo_email_customer_reply_to_tbo_inbox(self):
		ticket, kwargs = self._customer_reply(self.user, self.account)
		self.assertTboTeamAlert(kwargs, f"{GROWTHX_WEB}/admin/support/{ticket.name}")
		self.assertEqual(kwargs["reply_to"], self.email)

	def test_tbo_contact_request_to_tbo_inbox(self):
		kwargs = self._contact(self.user)
		self.assertEqual(kwargs["recipients"], [TBO_INBOX])
		self.assertIsNone(kwargs.get("sender"))
		self.assertEqual(kwargs["reply_to"], VISITOR)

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
