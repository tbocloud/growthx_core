import html
import re
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from markupsafe import Markup

from growthx_core import accounts, brands
from growthx_core.emails import account as account_emails
from growthx_core.emails import layout
from growthx_core.provisioning import runner
from growthx_core.provisioning.press import FakePressClient, PressSite


class CountingPress(FakePressClient):
	def __init__(self, fail_step=None):
		super().__init__(fail_step)
		self.created = 0

	def create_site(self, subdomain, release_group, apps):
		self.created += 1
		return super().create_site(subdomain, release_group, apps)


class PendingPress(FakePressClient):
	def get_site(self, site_id):
		return PressSite(id=site_id, status="creating")


class TestProvisioning(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		if not frappe.db.exists("GX Product", "test-vertical"):
			frappe.get_doc(
				{
					"doctype": "GX Product",
					"slug": "test-vertical",
					"product_name": "Test",
					"availability": "available",
				}
			).insert()
		user = (
			frappe.db.get_value("User", {"email": "gx-prov-test@example.com"})
			or frappe.get_doc(
				{
					"doctype": "User",
					"email": "gx-prov-test@example.com",
					"first_name": "Prov",
					"send_welcome_email": 0,
				}
			)
			.insert()
			.name
		)
		self.account = (
			frappe.db.get_value("GX Account", {"user": user})
			or frappe.get_doc(
				{
					"doctype": "GX Account",
					"account_name": "Prov Test",
					"user": user,
					"contact_email": "gx-prov-test@example.com",
				}
			)
			.insert()
			.name
		)

	def _tenant(self):
		tenant = frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": self.account,
				"product": "test-vertical",
				"display_name": "Prov Test",
				"subdomain": runner.make_subdomain("Prov Test"),
			}
		)
		runner.init_steps(tenant)
		return tenant.insert().name

	def tearDown(self):
		for name in frappe.get_all("GX Tenant", {"account": self.account}, pluck="name"):
			frappe.delete_doc("GX Tenant", name, force=True)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		# The runner commits, so remove everything this test created from the real catalogue.
		frappe.set_user("Administrator")
		frappe.db.delete("GX Account", {"contact_email": "gx-prov-test@example.com"})
		frappe.delete_doc("User", "gx-prov-test@example.com", force=True, ignore_missing=True)
		frappe.delete_doc("GX Product", "test-vertical", force=True, ignore_missing=True)
		frappe.db.commit()
		super().tearDownClass()

	def test_happy_path(self):
		name = self._tenant()
		runner.run(name, CountingPress())
		tenant = frappe.get_doc("GX Tenant", name)
		self.assertEqual(tenant.status, "ready")
		self.assertTrue(tenant.ready_at)
		self.assertEqual({s.state for s in tenant.steps}, {"done"})

	def test_failure_then_retry_resumes_from_failed_step(self):
		name = self._tenant()
		press = CountingPress(fail_step="configure")
		runner.run(name, press)
		tenant = frappe.get_doc("GX Tenant", name)
		self.assertEqual(tenant.status, "failed")
		self.assertIn("configure", tenant.last_error)
		self.assertNotIn("configure", tenant.status_message)  # customer-safe message
		self.assertEqual([s.state for s in tenant.steps], ["done", "done", "done", "failed", "pending"])

		self.assertTrue(runner.retry(name))
		press.fail_step = None
		runner.run(name, press)
		tenant = frappe.get_doc("GX Tenant", name)
		self.assertEqual(tenant.status, "ready")
		self.assertEqual(tenant.attempts, 2)
		self.assertEqual(press.created, 1, "a retry must not create a second site")

	def test_running_twice_does_not_create_two_sites(self):
		name = self._tenant()
		press = CountingPress()
		runner.run(name, press)
		frappe.db.set_value("GX Tenant", name, "status", "provisioning")
		runner.run(name, press)
		self.assertEqual(press.created, 1)

	def test_waiting_on_press_leaves_step_running(self):
		name = self._tenant()
		runner.run(name, PendingPress())
		tenant = frappe.get_doc("GX Tenant", name)
		self.assertEqual(tenant.status, "provisioning")
		self.assertEqual(tenant.steps[1].state, "running")
		runner.run(name, FakePressClient())  # the scheduler resumes it
		self.assertEqual(frappe.db.get_value("GX Tenant", name, "status"), "ready")

	def test_retry_only_from_failed(self):
		name = self._tenant()
		self.assertFalse(runner.retry(name))

	def test_subdomain_is_unique_and_safe(self):
		self.assertEqual(runner.make_subdomain("Noor Solar & Sons!"), "noor-solar-sons")
		self.assertEqual(runner.make_subdomain("www"), "www-site")


GROWTHX_WEB = "https://tbogrowthx.com"
READY = "gx-site-ready@example.com"
SITE_URL = "https://nairtextiles.tbogrowthx.com"
FORGOT = f"[Forgot password]({GROWTHX_WEB}/forgot-password)"
THEME_OPEN = (
	"To open your site, sign in to GrowthX and press Open my app on your dashboard. It signs you in to your site,"
	" so there's no separate password for it."
)


def _plain(value) -> str:
	"""A paragraph or row value as the copy deck writes it: a link as [text](url)."""
	if isinstance(value, Markup):
		return html.unescape(re.sub(r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)", str(value)))
	return value


def _deck(email) -> dict:
	return {
		"subject": email.subject,
		"label": email.label,
		"tone": email.tone,
		"title": email.title,
		"greeting": email.greeting_name,
		"intro": [_plain(line) for line in email.intro],
		"details_heading": email.details_heading,
		"details": [f"{label}: {_plain(value)}" for label, value in email.details if value is not None],
		"button": (email.button.label, email.button.url, email.button.pay),
		"closing": [_plain(line) for line in email.closing],
	}


def site_ready(
	signin: str,
	closing: list[str],
	*,
	site_row=f"Site: [nairtextiles.tbogrowthx.com]({SITE_URL})",
	button=f"{GROWTHX_WEB}/customer",
	login=READY,
) -> dict:
	"""core-site-ready (copy deck) for Priya Nair's site nairtextiles.tbogrowthx.com."""
	return {
		"subject": "Welcome to GrowthX: your site is ready",
		"label": "SITE READY",
		"tone": "success",
		"title": "Your site is ready",
		"greeting": "Priya Nair",
		"intro": ["Welcome to GrowthX. Your site nairtextiles.tbogrowthx.com is ready."],
		"details_heading": "Your site",
		"details": [site_row, f"Sign-in email: {login}", f"How you sign in: {signin}"],
		"button": ("Open my app", button, False),
		"closing": closing,
	}


class TestSiteReadyEmail(IntegrationTestCase):
	"""core-site-ready through the real sender (runner._send_ready_email): the sign-in instruction follows how
	the account's user really signs in (accounts.social_providers, then accounts.has_password)."""

	def setUp(self):
		frappe.set_user("Administrator")
		brands.ensure_brands()
		self.conf = patch.dict(frappe.local.conf, {"growthx_web_url": GROWTHX_WEB})
		self.conf.start()
		for slug, theme in (("test-site-ready", 1), ("test-site-ready-no-theme", 0)):
			frappe.get_doc(
				{
					"doctype": "GX Product",
					"slug": slug,
					"product_name": slug,
					"availability": "available",
					"install_theme": theme,
				}
			).insert()
		self.user = (
			frappe.get_doc(
				{
					"doctype": "User",
					"email": READY,
					"first_name": "Priya",
					"last_name": "Nair",
					"send_welcome_email": 0,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		self.account = (
			frappe.get_doc(
				{
					"doctype": "GX Account",
					"account_name": "Nair Textiles",
					"user": self.user,
					"contact_email": READY,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		self.mail = patch.object(frappe, "sendmail")
		self.sendmail = self.mail.start()
		self.layout_patch = patch.object(layout, "send", wraps=layout.send)
		self.layout_send = self.layout_patch.start()

	def tearDown(self):
		self.layout_patch.stop()
		self.mail.stop()
		self.conf.stop()
		frappe.db.rollback()

	def _ready(self, product="test-site-ready", site_url=SITE_URL) -> dict:
		"""Send the site-ready email for a new ready tenant; the copy deck view of the Email it sent."""
		tenant = frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": self.account,
				"product": product,
				"display_name": "Nair Textiles ERP",
				"subdomain": "site-ready-" + frappe.generate_hash(length=8),
				"site_url": site_url,
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		self.sendmail.reset_mock()
		self.layout_send.reset_mock()
		runner._send_ready_email(tenant)
		brand, email, recipients = self.layout_send.call_args.args
		self.assertEqual((brand, recipients), ("growthx", [READY]))
		kwargs = self.sendmail.call_args.kwargs
		self.assertEqual(kwargs["message"], layout.render("growthx", email))
		self.assertEqual(kwargs["subject"], email.subject)
		self.assertEqual(kwargs["inline_images"], layout.images("growthx"))
		self.assertEqual(kwargs["reply_to"], brands.settings("growthx").support_email)
		self.assertIsNone(kwargs.get("sender"))
		self.assertIs(kwargs["now"], False)  # queued, as before
		return _deck(email)

	def test_password_only(self):
		self.assertEqual(
			self._ready(),
			site_ready(
				"Your email and password",
				[THEME_OPEN, f"Forgot your password? Reset it with {FORGOT}."],
			),
		)

	def test_each_provider_without_a_password(self):
		accounts.mark_no_password(self.user)
		for provider, label in (
			("apple", "Apple"),
			("github", "GitHub"),
			("microsoft", "Microsoft"),
			("google", "Google"),
		):
			with self.subTest(provider=provider):
				accounts.link_social(self.user, provider, f"{provider}-1")
				# the first of social_providers' order: Google, Microsoft, GitHub, Apple
				self.assertEqual(
					self._ready(),
					site_ready(
						f"Continue with {label}",
						[
							THEME_OPEN,
							f"You can also set a password: use {FORGOT} and we'll email you a link.",
						],
					),
				)

	def test_provider_and_a_password(self):
		accounts.link_social(self.user, "github", "gh-1")
		self.assertEqual(
			self._ready(), site_ready("Continue with GitHub, or your email and password", [THEME_OPEN])
		)

	def test_site_without_the_theme(self):
		accounts.link_social(self.user, "google", "g-1")  # the site has its own sign-in, whatever GrowthX's
		login = f"{SITE_URL}/login"
		self.assertEqual(
			self._ready("test-site-ready-no-theme"),
			site_ready(
				"Login with Email Link on your site",
				[
					f"To open your site, go to [nairtextiles.tbogrowthx.com/login]({login}), enter {READY} and press"
					" Login with Email Link. Then open the link we email you. There's no password to remember.",
					f"Your subscription and invoices are in your [GrowthX dashboard]({GROWTHX_WEB}/login).",
				],
				button=login,
			),
		)

	def test_site_without_an_address_and_names_from_the_account(self):
		"""No site address: the site's display name, unlinked. No full name: the account's name."""
		frappe.db.set_value("User", self.user, {"first_name": READY, "last_name": None, "full_name": READY})
		email = self._ready(site_url=None)
		self.assertEqual(email["greeting"], "Nair Textiles")
		self.assertEqual(email["intro"], ["Welcome to GrowthX. Your site Nair Textiles ERP is ready."])
		self.assertEqual(email["details"][0], "Site: Nair Textiles ERP")

	def test_no_contact_email_no_email(self):
		frappe.db.set_value("GX Account", self.account, "contact_email", None)
		tenant = frappe._dict(
			account=self.account, product="test-site-ready", site_url=SITE_URL, name="GXT-x"
		)
		runner._send_ready_email(tenant)
		self.sendmail.assert_not_called()

	def test_not_sent_to_a_team_back_office_account(self):
		"""core-site-ready is GrowthX's only (copy deck: tbo "not sent"), and its text always says GrowthX. An
		account whose brand isn't growthx (here every site of it is Direct, with the tbo switch on) gets no
		email; the Error Log names the tenant. With the switch off the account is growthx and gets it."""
		direct = "erpnext-direct-site-ready"
		frappe.get_doc(
			{"doctype": "GX Product", "slug": direct, "product_name": direct, "availability": "hidden"}
		).insert()
		tenant = frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": self.account,
				"product": direct,
				"origin": "imported",
				"display_name": "Nair Textiles ERP",
				"subdomain": "site-ready-" + frappe.generate_hash(length=8),
				"site_url": SITE_URL,
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("GX Brand", "tbo", "enabled", 1)
		self.assertEqual(brands.account_brand(self.account), "tbo")
		title = f"GrowthX: site-ready email not sent for {tenant.name}: its account is tbo"
		logged = frappe.db.count("Error Log", {"method": title})
		runner._send_ready_email(tenant)
		self.layout_send.assert_not_called()
		self.sendmail.assert_not_called()
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), logged + 1)

		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		runner._send_ready_email(tenant)
		self.assertEqual(self.layout_send.call_args.args[0], "growthx")
		self.sendmail.assert_called_once()

	def test_a_failure_is_logged_not_raised(self):
		self.sendmail.side_effect = frappe.OutgoingEmailError("no account")
		tenant = frappe._dict(
			account=self.account, product="test-site-ready", site_url=SITE_URL, name="GXT-x"
		)
		with patch.object(frappe, "log_error") as log_error:
			runner._send_ready_email(tenant)  # provisioning carries on: the site is ready
		log_error.assert_called_once()

	def test_core_site_ready_builder(self):
		"""The builder with the copy deck's sample values (the sender's tests above cover every variant)."""
		email = account_emails.core_site_ready(
			"growthx",
			name="Priya Nair",
			site="nairtextiles.tbogrowthx.com",
			site_url=SITE_URL,
			login_email="priya@nairtextiles.in",
			provider="google",
			has_password=False,
			theme=True,
		)
		self.assertEqual(
			_deck(email),
			site_ready(
				"Continue with Google",
				[THEME_OPEN, f"You can also set a password: use {FORGOT} and we'll email you a link."],
				login="priya@nairtextiles.in",
			),
		)
