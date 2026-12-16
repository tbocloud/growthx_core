"""Brands: the GX Brand settings, an account's brand (the account brand rule), the tbo switch, and the
`brand` that `web_url`, the user serializer and the admin lists carry."""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts, brands
from growthx_core.api.v1 import _core, admin
from growthx_core.api.v1 import _serializers as s

DIRECT = "erpnext-direct-test"  # the Direct product of test_admin_direct.DirectCase
APP = "test-brands-app"  # a GrowthX app
PASSWORD = "Long-Enough-Pass-91"


def _call(fn, data=None):
	frappe.local.form_dict = frappe._dict(data or {})
	frappe.local.request = None
	frappe.local.request_ip = "127.0.0.1"
	with (
		patch.object(_core, "_idempotency_key", return_value=None),
		patch.object(_core, "_require_auth"),  # the caller is an admin
		patch.object(frappe.db, "rollback"),  # an error response would roll back this test's data
	):
		response = fn()
	return response.status_code, json.loads(response.get_data())


class TestBrands(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		for slug, availability in ((DIRECT, "hidden"), (APP, "available")):
			frappe.get_doc(
				{"doctype": "GX Product", "slug": slug, "product_name": slug, "availability": availability}
			).insert()
		brands.ensure_brands()
		self._switch(1)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _switch(self, enabled: int):
		frappe.db.set_value("GX Brand", "tbo", "enabled", enabled)

	def _customer(self, slug: str) -> tuple[str, str]:
		"""(user, GX Account) of a new customer with no sites."""
		user, _ = accounts.create_customer_account(
			email=f"brands-{slug}@example.com",
			full_name=f"Brand {slug}",
			company=f"Brandtest {slug}",
			password=PASSWORD,
		)
		return user, frappe.db.get_value("GX Account", {"user": user})

	def _tenant(self, account: str, product: str, status: str = "ready") -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "GX Tenant",
					"account": account,
					"product": product,
					"origin": "imported" if product == DIRECT else "provisioned",
					"subdomain": "brands-" + frappe.generate_hash(length=10),
					"status": status,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	# ------------------------------------------------------------ the account brand rule

	def test_all_live_direct_is_tbo(self):
		_, account = self._customer("direct")
		self._tenant(account, DIRECT)
		self.assertEqual(brands.account_brand(account), "tbo")

	def test_mixed_is_growthx(self):
		_, account = self._customer("mixed")
		self._tenant(account, DIRECT)
		self._tenant(account, APP)
		self.assertEqual(brands.account_brand(account), "growthx")

	def test_archived_growthx_ignored(self):
		_, account = self._customer("archived-app")
		self._tenant(account, DIRECT)
		self._tenant(account, APP, status="archived")
		self.assertEqual(brands.account_brand(account), "tbo")

	def test_only_archived_direct_is_tbo(self):
		_, account = self._customer("archived-direct")
		self._tenant(account, DIRECT, status="archived")
		self._tenant(account, DIRECT, status="archived")
		self.assertEqual(brands.account_brand(account), "tbo")

	def test_only_archived_mixed_is_growthx(self):
		_, account = self._customer("archived-mixed")
		self._tenant(account, DIRECT, status="archived")
		self._tenant(account, APP, status="archived")
		self.assertEqual(brands.account_brand(account), "growthx")

	def test_no_tenants_is_growthx(self):
		_, account = self._customer("empty")
		self.assertEqual(brands.account_brand(account), "growthx")
		self.assertEqual(brands.account_brand(None), "growthx")

	def test_switch_off_everything_growthx(self):
		user, account = self._customer("switch-off")
		self._tenant(account, DIRECT)
		self._switch(0)
		self.assertFalse(brands.tbo_enabled())
		self.assertEqual(brands.account_brand(account), "growthx")
		self.assertEqual(brands.user_brand(user), "growthx")
		self.assertEqual(brands.account_brands([account]), {account: "growthx"})

	def test_switch_off_user_brand_looks_nothing_up(self):
		user, account = self._customer("switch-off-lookups")
		self._tenant(account, DIRECT)
		self._switch(0)
		with patch.object(frappe, "get_roles") as get_roles:
			self.assertEqual(brands.user_brand(user), "growthx")
		get_roles.assert_not_called()

	def test_account_brands_matches_account_brand(self):
		_, direct_only = self._customer("batch-direct")
		self._tenant(direct_only, DIRECT)
		_, mixed = self._customer("batch-mixed")
		self._tenant(mixed, DIRECT)
		self._tenant(mixed, APP)
		_, empty = self._customer("batch-empty")
		self.assertEqual(
			brands.account_brands([direct_only, mixed, empty]),
			{direct_only: "tbo", mixed: "growthx", empty: "growthx"},
		)

	def test_user_brand_staff_and_partner_growthx(self):
		self.assertEqual(brands.user_brand("Administrator"), "growthx")
		partner = accounts.create_partner_account(
			email="brands-partner@example.com", full_name="Brand Partner", password=PASSWORD
		)
		self.assertEqual(brands.user_brand(partner), "growthx")

	# ------------------------------------------------------------ brand ids and settings

	def test_normalize(self):
		self.assertEqual(brands.normalize(None), "growthx")
		self.assertEqual(brands.normalize(""), "growthx")
		self.assertEqual(brands.normalize("growthx"), "growthx")
		self.assertEqual(brands.normalize("tbo"), "tbo")
		for value in ("TBO", "x"):
			with self.assertRaises(_core.ApiError) as raised:
				brands.normalize(value)
			self.assertEqual(raised.exception.status, 422)
			self.assertIn("brand", raised.exception.fields)

	def test_web_url_per_brand(self):
		with patch.dict(frappe.conf, {"growthx_web_url": "https://example.test"}):
			self.assertEqual(_core.web_url("/a"), "https://example.test/a")
			self.assertEqual(_core.web_url("/a", "growthx"), "https://example.test/a")
			self.assertEqual(_core.web_url("/a", "tbo"), "https://portal.teambackoffice.com/a")
			self.assertEqual(brands.settings("growthx").web_url, "https://example.test")

	def test_settings_tbo_values(self):
		tbo = brands.settings("tbo")
		self.assertEqual(tbo.brand, "tbo")
		self.assertTrue(tbo.enabled)
		self.assertEqual(tbo.display_name, "Team Back Office")
		self.assertEqual(tbo.sender, "Team Back Office <noreply@teambackoffice.com>")
		self.assertEqual(tbo.support_email, "support@teambackoffice.com")
		self.assertEqual(tbo.logo_url, "https://portal.teambackoffice.com/brand/tbo-logo.png")
		self.assertEqual(tbo.primary_color, "#17667f")
		self.assertEqual(tbo.invoice_series, "TBO/.GXFY./.####")
		self.assertEqual(tbo.privacy_url, "https://teambackoffice.com/privacy-policy")

		growthx = brands.settings("growthx")
		self.assertEqual(growthx.display_name, "GrowthX")
		self.assertIsNone(growthx.sender)
		self.assertIsNone(growthx.invoice_series)
		self.assertEqual(growthx.print_format, "GrowthX Tax Invoice")
		with patch.dict(frappe.conf, {"growthx_support_email": "help@example.test"}):
			self.assertEqual(brands.settings("growthx").support_email, "help@example.test")

	def test_settings_product_name(self):
		"""What the customer pays for: tbo's record (TBO Cloud when it is empty); always GrowthX for growthx,
		whose emails a desk edit must not change."""
		self.assertEqual(brands.settings("tbo").product_name, "TBO Cloud")
		for empty in ("", "  ", None):
			frappe.db.set_value("GX Brand", "tbo", "product_name", empty)
			self.assertEqual(brands.settings("tbo").product_name, "TBO Cloud", repr(empty))
		frappe.db.set_value("GX Brand", "tbo", "product_name", " TBO Cloud ERP ")
		self.assertEqual(brands.settings("tbo").product_name, "TBO Cloud ERP")

		self.assertEqual(brands.settings("growthx").product_name, "GrowthX")
		frappe.db.set_value("GX Brand", "growthx", "product_name", "Edited")
		self.assertEqual(brands.settings("growthx").product_name, "GrowthX")

	def test_settings_company_url_and_footer(self):
		"""The email footer's company link and line: tbo's record (its seed when empty); always GrowthX's own
		for growthx, whose footer line a desk edit must not change (portal R1)."""
		for field in ("company_url", "email_footer"):
			frappe.db.set_value("GX Brand", "tbo", field, None)
		tbo = brands.settings("tbo")
		self.assertEqual(tbo.company_url, "https://teambackoffice.com")
		self.assertEqual(tbo.email_footer, "Team Back Office · https://teambackoffice.com")

		frappe.db.set_value(
			"GX Brand",
			"tbo",
			{
				"company_url": " https://www.example-tbo.test ",
				"email_footer": "TBO Edited · https://www.example-tbo.test",
			},
		)
		tbo = brands.settings("tbo")
		self.assertEqual(tbo.company_url, "https://www.example-tbo.test")
		self.assertEqual(tbo.email_footer, "TBO Edited · https://www.example-tbo.test")
		for empty in ("", "  ", None):
			frappe.db.set_value("GX Brand", "tbo", {"company_url": empty, "email_footer": empty})
			tbo = brands.settings("tbo")
			self.assertEqual(tbo.company_url, "https://teambackoffice.com", repr(empty))
			self.assertEqual(tbo.email_footer, "Team Back Office · https://teambackoffice.com", repr(empty))

		growthx = brands.settings("growthx")
		self.assertEqual(growthx.company_url, "https://tbogrowthx.com")
		self.assertEqual(growthx.email_footer, "TBO GrowthX · https://tbogrowthx.com")
		frappe.db.set_value(
			"GX Brand", "growthx", {"company_url": "https://edited.test", "email_footer": "Edited"}
		)
		growthx = brands.settings("growthx")
		self.assertEqual(growthx.company_url, "https://tbogrowthx.com")
		self.assertEqual(growthx.email_footer, "TBO GrowthX · https://tbogrowthx.com")

		# A new tbo record is seeded with both.
		frappe.delete_doc("GX Brand", "tbo", ignore_permissions=True, force=True)
		brands.ensure_brands()
		self.assertEqual(
			frappe.db.get_value("GX Brand", "tbo", ["company_url", "email_footer"]),
			("https://teambackoffice.com", "Team Back Office · https://teambackoffice.com"),
		)

	def test_ensure_brands_idempotent_keeps_edits(self):
		for brand in brands.BRANDS:
			frappe.delete_doc("GX Brand", brand, ignore_permissions=True, force=True)
		brands.ensure_brands()  # seeds both
		tbo = frappe.get_doc("GX Brand", "tbo")
		self.assertEqual(tbo.enabled, 0)  # the switch is off by default
		self.assertEqual(tbo.web_url, "https://portal.teambackoffice.com")
		self.assertEqual(tbo.sender_email, "noreply@teambackoffice.com")
		self.assertEqual(tbo.print_format, "Team Back Office Tax Invoice")  # filled in while empty
		self.assertEqual(tbo.product_name, "TBO Cloud")
		# the footer's social links (16 Dec): Team Back Office's pages; GrowthX has none
		self.assertEqual(
			(tbo.facebook_url, tbo.instagram_url, tbo.linkedin_url),
			(
				"https://www.facebook.com/teambackofficeinternational",
				"https://www.instagram.com/team.backoffice/",
				"https://www.linkedin.com/company/81356413/",
			),
		)
		self.assertEqual(
			(brands.settings("tbo").facebook_url, brands.settings("tbo").linkedin_url),
			(tbo.facebook_url, tbo.linkedin_url),
		)
		growthx = frappe.get_doc("GX Brand", "growthx")
		self.assertEqual(growthx.enabled, 1)
		self.assertEqual(growthx.print_format, "GrowthX Tax Invoice")
		self.assertFalse(growthx.web_url)
		self.assertFalse(growthx.product_name)
		self.assertFalse(growthx.facebook_url or growthx.instagram_url or growthx.linkedin_url)
		self.assertIsNone(brands.settings("growthx").instagram_url)

		tbo.display_name = "TBO Edited"
		tbo.product_name = ""  # an emptied product name stays empty: settings() falls back to TBO Cloud
		tbo.save(ignore_permissions=True)
		brands.ensure_brands()
		brands.ensure_brands()
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "display_name"), "TBO Edited")
		self.assertFalse(frappe.db.get_value("GX Brand", "tbo", "product_name"))
		self.assertEqual(frappe.db.count("GX Brand"), 2)

	# ------------------------------------------------------------ the record's own checks

	def test_an_enabled_brand_needs_what_its_customers_see(self):
		"""Blank on an enabled tbo, each of these would fall back to GrowthX's (a blank website URL breaks
		forgot-password instead): saving it enabled is refused, naming each blank field. Switched off it
		saves, so the record can be set up before the switch goes on; growthx needs none of them."""
		required = {
			"web_url": "Website URL",
			"sender_email": "Sender Email",
			"invoice_series": "Invoice Series",
			"logo_url": "Logo URL",
			"support_email": "Support Email",
		}
		for field, label in required.items():
			for blank in ("", "   ", None):
				tbo = frappe.get_doc("GX Brand", "tbo")
				self.assertEqual(tbo.enabled, 1)
				tbo.set(field, blank)
				with self.assertRaises(frappe.ValidationError, msg=f"{field}={blank!r}") as caught:
					tbo.save(ignore_permissions=True)
				self.assertIn(label, str(caught.exception))
				for other in set(required.values()) - {label}:
					self.assertNotIn(other, str(caught.exception))

		tbo = frappe.get_doc("GX Brand", "tbo")
		for field in required:
			tbo.set(field, "")
		with self.assertRaises(frappe.ValidationError) as caught:
			tbo.save(ignore_permissions=True)
		for label in required.values():
			self.assertIn(label, str(caught.exception))

		tbo = frappe.get_doc("GX Brand", "tbo")  # a refused save leaves the document stale
		for field in required:
			tbo.set(field, "")
		tbo.enabled = 0
		tbo.save(ignore_permissions=True)
		self.assertFalse(frappe.db.get_value("GX Brand", "tbo", "web_url"))
		brands.ensure_brands()  # migrate and install leave the record as it is

		tbo = frappe.get_doc("GX Brand", "tbo")
		tbo.enabled = 1
		with self.assertRaises(frappe.ValidationError):
			tbo.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "enabled"), 0)
		tbo = frappe.get_doc("GX Brand", "tbo")
		tbo.enabled = 1
		tbo.update(
			{
				"web_url": "https://portal.teambackoffice.com",
				"sender_email": "noreply@teambackoffice.com",
				"invoice_series": "TBO/.GXFY./.####",
				"logo_url": "https://portal.teambackoffice.com/brand/tbo-logo.png",
				"support_email": "support@teambackoffice.com",
			}
		)
		tbo.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "enabled"), 1)

		growthx = frappe.get_doc("GX Brand", "growthx")
		self.assertEqual(growthx.enabled, 1)
		for field in required:
			growthx.set(field, "")
		growthx.save(ignore_permissions=True)  # its own fall back to GrowthX's settings, by design

	def test_brand_links_are_full_web_addresses(self):
		"""A link without its scheme ("teambackoffice.com") would reach customers as
		https://<Core site>/teambackoffice.com: Frappe expands relative links in every email
		(expand_relative_urls), which also puts Core's address in a tbo email. So each link field, when set,
		must be an absolute http:// or https:// address with a host, on every brand record, enabled or not.
		Blank stays allowed (each falls back or is hidden). ensure_brands' own write is not a save, so a stored
		value is never re-checked by a migrate."""
		fields = {
			"web_url": "Website URL",
			"company_url": "Company website",
			"privacy_url": "Privacy Policy URL",
			"terms_url": "Terms URL",
			"refund_url": "Refund Policy URL",
			"facebook_url": "Facebook page",
			"instagram_url": "Instagram page",
			"linkedin_url": "LinkedIn page",
		}
		refused = (
			"teambackoffice.com",
			"www.teambackoffice.com/privacy-policy",
			"/privacy-policy",
			"//teambackoffice.com",
			"https:teambackoffice.com",
			"https://",
			"https:///privacy-policy",
			"ftp://teambackoffice.com",
			"mailto:support@teambackoffice.com",
			"javascript:alert(1)",
		)
		stored = {
			brand: frappe.db.get_value("GX Brand", brand, list(fields), as_dict=True)
			for brand in brands.BRANDS
		}
		for enabled in (1, 0):
			self._switch(enabled)
			for brand in brands.BRANDS:
				for field, label in fields.items():
					for value in refused:
						with self.subTest(enabled=enabled, brand=brand, field=field, value=value):
							doc = frappe.get_doc("GX Brand", brand)
							doc.set(field, value)
							with self.assertRaises(frappe.ValidationError) as caught:
								doc.save(ignore_permissions=True)
							self.assertIn(label, str(caught.exception))
							for other in set(fields.values()) - {label}:
								self.assertNotIn(other, str(caught.exception))
		for brand in brands.BRANDS:  # nothing refused was stored
			self.assertEqual(
				frappe.db.get_value("GX Brand", brand, list(fields), as_dict=True), stored[brand]
			)

		self._switch(1)
		accepted = (
			"https://teambackoffice.com",
			"https://teambackoffice.com/privacy-policy",
			"HTTPS://TeamBackOffice.com/terms",
			" https://teambackoffice.com/refund-policy ",
			"http://localhost:8000",  # http for local and dev hosts
			"http://portal.tbo.test/terms",
		)
		for brand in brands.BRANDS:
			for field in fields:
				for value in accepted:
					with self.subTest(brand=brand, field=field, value=value):
						doc = frappe.get_doc("GX Brand", brand)
						doc.set(field, value)
						doc.save(ignore_permissions=True)
						self.assertEqual(frappe.db.get_value("GX Brand", brand, field).strip(), value.strip())
				if brand == "growthx" or field != "web_url":  # an enabled tbo needs its website
					for blank in ("", "  ", None):
						doc = frappe.get_doc("GX Brand", brand)
						doc.set(field, blank)
						doc.save(ignore_permissions=True)

		# A record stored before this check (or written with set_value) is left alone by ensure_brands.
		frappe.db.set_value("GX Brand", "tbo", {"privacy_url": "teambackoffice.com", "print_format": None})
		brands.ensure_brands()
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "privacy_url"), "teambackoffice.com")
		self.assertEqual(frappe.db.get_value("GX Brand", "tbo", "print_format"), brands.TBO_PRINT_FORMAT)
		# and a new record is seeded with the seed's links, which pass
		for brand in brands.BRANDS:
			frappe.delete_doc("GX Brand", brand, ignore_permissions=True, force=True)
		brands.ensure_brands()
		self.assertEqual(frappe.db.count("GX Brand"), 2)

	# ------------------------------------------------------------ what the API returns

	def test_me_has_brand(self):
		user, account = self._customer("me")
		self._tenant(account, DIRECT)
		self.assertEqual(s.user(user)["brand"], "tbo")
		self.assertEqual(s.user("Administrator")["brand"], "growthx")

	def test_admin_rows_have_brand(self):
		_, direct_only = self._customer("rows-direct")
		direct_site = self._tenant(direct_only, DIRECT)
		_, app_only = self._customer("rows-app")
		app_site = self._tenant(app_only, APP)

		status, body = _call(admin.tenants, {"q": "Brandtest rows", "pageSize": 50})
		self.assertEqual(status, 200)
		rows = {row["id"]: row for row in body["items"]}
		self.assertEqual(rows[direct_site]["brand"], "tbo")
		self.assertEqual(rows[app_site]["brand"], "growthx")

		status, body = _call(admin.customers, {"q": "Brandtest rows", "pageSize": 50})
		self.assertEqual(status, 200)
		rows = {row["id"]: row for row in body["items"]}
		self.assertEqual(rows[direct_only]["brand"], "tbo")
		self.assertEqual(rows[app_only]["brand"], "growthx")

		status, body = _call(admin.tenant, {"id": direct_site})
		self.assertEqual((status, body["brand"]), (200, "tbo"))
		status, body = _call(admin.customer, {"id": direct_only})
		self.assertEqual((status, body["brand"]), (200, "tbo"))
