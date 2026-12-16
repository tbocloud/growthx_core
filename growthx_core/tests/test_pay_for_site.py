"""/pay_for_site?site=<host>: the Pay now target on Press's suspended page, and site_payment.go, its twin under
the API. Requests go through Frappe's website router, so the page_renderer hook is tested too."""

import json
from unittest.mock import patch

import frappe
from frappe.utils import set_request
from frappe.website.serve import get_response

from growthx_core.api.v1 import site_payment
from growthx_core.api.v1._core import web_url
from growthx_core.billing import pay_for_site, site_sync
from growthx_core.tests.test_renewals import RenewalsCase

NEUTRAL = "Payments for this site are handled by its provider. Please contact them."
MALICIOUS = (
	"<script>alert(1)</script>",
	'"><img src=x onerror=alert(1)>',
	"javascript:alert(1)",
	"https://evil.example.com",
	"//evil.example.com",
	"evil.example.com/path",
	"evil.example.com\\@victim.example.com",
	"user@evil.example.com",
	"evil.example.com\r\nSet-Cookie: x=1",
	"evil.example.com%0d%0aLocation:%20https://evil.example.com",
	"\u212aelvin.example.com",  # the Kelvin sign lower-cases to an ASCII k
	"x" * 300,
	"-bad-.example.com",
	"a..example.com",
)


WEB = "https://web.growthx.example"


class TestPayForSite(RenewalsCase):
	def setUp(self):
		super().setUp()
		frappe.local.request_ip = "127.0.0.1"
		# The website's address: without it there is nowhere safe to send anyone (test_no_web_url_no_redirect).
		self.web = patch.dict(frappe.local.conf, {"growthx_web_url": WEB})
		self.web.start()

	def tearDown(self):
		self.web.stop()
		frappe.local.request = None
		frappe.flags.gx_enforce_rate_limits = False
		super().tearDown()

	def _get(self, site=None, method="GET", **params):
		if site is not None:
			params["site"] = site
		set_request(method=method, path="/pay_for_site", query_string=params)
		return get_response()

	def _assert_redirect(self, site):
		response = self._get(site)
		self.assertEqual(response.status_code, 302, site)
		self.assertEqual(response.headers["Location"], web_url() + "/login?next=/customer/billing")
		self.assertEqual(response.headers["Cache-Control"], "no-store")
		return response

	def _assert_neutral(self, site, **params):
		response = self._get(site, **params)
		self.assertEqual(response.status_code, 200, site)
		self.assertNotIn("Location", response.headers)
		body = response.get_data(as_text=True)
		self.assertIn(NEUTRAL, body)
		self.assertEqual(response.headers["Cache-Control"], "no-store")
		return body

	def _platform(self, *sites):
		site_sync.report_platform_sites(json.dumps(list(sites)))

	# ---------------------------------------------------------------- matched: redirect

	def test_imported_tenant_by_its_platform_site(self):
		_, _, tenant = self._direct_customer("suspended", current_period_end="2026-11-01")
		frappe.db.set_value("GX Tenant", tenant.name, "platform_site", "acme.press.example.com")
		self._assert_redirect("acme.press.example.com")
		self._assert_redirect("ACME.Press.Example.com.")  # any case, a trailing dot
		self._assert_redirect("acme.press.example.com:443")
		self._assert_redirect(site_sync.host_of(tenant.site_url))  # its address too

	def test_custom_domain_from_the_stored_platform_list(self):
		_, _, tenant = self._direct_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)
		self._platform({"site": host, "domains": ["erp.acme-customer.example.com"]})
		tenant.reload()
		self.assertEqual(tenant.platform_site, host)
		self._assert_redirect("erp.acme-customer.example.com")
		self._assert_redirect("ERP.acme-customer.example.com")
		# a domain of a Press site no imported tenant is: nobody GrowthX bills
		self._platform(
			{"site": host, "domains": []},
			{"site": "theirs.example.com", "domains": ["erp.theirs.example.com"]},
		)
		self._assert_neutral("erp.theirs.example.com")

	def test_growthx_app_tenant_by_its_press_site_id(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		frappe.db.set_value("GX Tenant", tenant.name, "press_site_id", "gx-app.press.example.com")
		self._assert_redirect("gx-app.press.example.com")
		self._assert_redirect(site_sync.host_of(tenant.site_url))
		# platform_site counts for imported tenants only
		frappe.db.set_value("GX Tenant", tenant.name, "platform_site", "gx-other.press.example.com")
		self._assert_neutral("gx-other.press.example.com")

	def test_custom_domain_counts_once_it_is_active(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		frappe.db.set_value(
			"GX Tenant",
			tenant.name,
			{"custom_domain": "shop.customer.in", "custom_domain_status": "verifying"},
		)
		self._assert_neutral("shop.customer.in")
		frappe.db.set_value("GX Tenant", tenant.name, "custom_domain_status", "active")
		self._assert_redirect("shop.customer.in")

	def test_the_redirect_goes_only_to_the_website(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)
		with patch.dict(frappe.local.conf, {"growthx_web_url": "https://web.growthx.example/"}):
			response = self._get(host, next="https://evil.example.com", redirect_to="//evil.example.com")
			self.assertEqual(response.status_code, 302)
			self.assertEqual(
				response.headers["Location"], "https://web.growthx.example/login?next=/customer/billing"
			)
			self.assertEqual(response.headers["Location"], web_url() + "/login?next=/customer/billing")
		self.assertEqual(response.get_data(), b"")

	# ---------------------------------------------------------------- anything else: the neutral page

	def test_archived_tenant_gets_the_neutral_page(self):
		_, _, gx = self._gx_customer("canceled", current_period_end="2026-11-01")
		frappe.db.set_value(
			"GX Tenant",
			gx.name,
			{"status": "archived", "custom_domain": "old.customer.in", "custom_domain_status": "active"},
		)
		_, _, direct = self._direct_customer("canceled", current_period_end="2026-11-01")
		direct_host = site_sync.host_of(direct.site_url)
		self._platform({"site": direct_host, "domains": ["erp.old-direct.example.com"]})
		frappe.db.set_value("GX Tenant", direct.name, "status", "archived")
		for site in (
			site_sync.host_of(gx.site_url),
			gx.press_site_id,
			"old.customer.in",
			direct_host,
			"erp.old-direct.example.com",
		):
			self._assert_neutral(site)

	def test_unknown_empty_and_malicious_input_get_the_same_page_never_echoed(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)
		page = self._assert_neutral("unknown.example.com")
		self.assertNotIn("unknown.example.com", page)
		for site in (
			"",
			" ",
			".",
			None,
			"x" + host,
			host[1:],
			"." + host,
			host + ".evil.example.com",
			*MALICIOUS,
		):
			body = self._assert_neutral(site)
			self.assertEqual(body, page, site)  # byte for byte: nothing about the input
		# a billed host with anything around it is malformed, not billed
		for site in (
			host + "\\",
			host + "\x00",
			host + "\n",
			"\t" + host,
			host + "/",
			"https://" + host,
			host + ":443/x",
			"user@" + host,
			" " + host,
		):
			self.assertEqual(self._assert_neutral(site), page, repr(site))

	def test_the_host_is_capped_and_plain(self):
		label = "a" * 63
		longest = ".".join([label, label, label, "b" * 61])  # 253 characters
		self.assertEqual(len(longest), 253)
		self.assertEqual(pay_for_site.parse_host(longest), longest)
		self.assertIsNone(pay_for_site.parse_host(longest + "."))  # 254 characters, even if the dot would go
		self.assertEqual(pay_for_site.parse_host("Shop.Example.COM.:8443"), "shop.example.com")
		for value in (None, 42, ["a.example.com"], "", "localhost", *MALICIOUS):
			self.assertIsNone(pay_for_site.parse_host(value), repr(value))

	def test_core_sites_get_the_neutral_page(self):
		_, _, by_address = self._direct_customer("suspended", current_period_end="2026-11-01")
		frappe.db.set_value("GX Tenant", by_address.name, "site_url", "https://core-test.tbogrowthx.com")
		_, _, by_platform = self._direct_customer("suspended", current_period_end="2026-11-01")
		frappe.db.set_value("GX Tenant", by_platform.name, "platform_site", "growthx-core.tbogrowthx.com")
		self._platform(
			{"site": "growthx-core.tbogrowthx.com", "domains": ["api.core-alias.example.com"]},
			{"site": "erp.our-own.example.com", "domains": []},
		)
		frappe.db.set_value("GX Tenant", by_platform.name, "platform_site", "growthx-core.tbogrowthx.com")
		for site in ("core-test.tbogrowthx.com", "growthx-core.tbogrowthx.com", "api.core-alias.example.com"):
			self._assert_neutral(site)
		# a host site_config names as Core's own
		frappe.db.set_value("GX Tenant", by_address.name, "platform_site", "erp.our-own.example.com")
		self._assert_redirect("erp.our-own.example.com")
		with patch.dict(frappe.local.conf, {"growthx_core_sites": ["erp.our-own.example.com"]}):
			self._assert_neutral("erp.our-own.example.com")
		for site in site_sync.core_sites():
			self._assert_neutral(site)

	# ---------------------------------------------------------------- limits

	def test_rate_limited_to_30_a_minute_per_ip(self):
		frappe.flags.gx_enforce_rate_limits = True
		frappe.local.request_ip = f"test-{frappe.generate_hash(length=10)}"
		with patch.object(pay_for_site, "billed_tenant", return_value=None) as lookup:
			for _ in range(30):
				self.assertEqual(self._get("unknown.example.com").status_code, 200)
			response = self._get("unknown.example.com")
		self.assertEqual(response.status_code, 429)
		self.assertGreaterEqual(int(response.headers["Retry-After"]), 1)
		self.assertNotIn(NEUTRAL, response.get_data(as_text=True))
		self.assertEqual(lookup.call_count, 30)  # the 31st never looked anything up
		# another address has its own count
		frappe.local.request_ip = f"test-{frappe.generate_hash(length=10)}"
		self.assertEqual(self._get("unknown.example.com").status_code, 200)

	def test_site_payment_go_shares_the_pages_count(self):
		frappe.flags.gx_enforce_rate_limits = True
		frappe.local.request_ip = f"test-{frappe.generate_hash(length=10)}"

		def go():
			frappe.local.request = None
			frappe.local.form_dict = frappe._dict({"site": "unknown.example.com"})
			return site_payment.go()

		for _ in range(20):
			self.assertEqual(self._get("unknown.example.com").status_code, 200)
		for _ in range(10):
			self.assertEqual(go().status_code, 200)
		response = go()
		self.assertEqual(response.status_code, 429)
		self.assertEqual(json.loads(response.get_data())["error"]["code"], "rate_limited")
		self.assertEqual(self._get("unknown.example.com").status_code, 429)

	def test_no_web_url_no_redirect(self):
		"""Without site_config growthx_web_url, web_url() would fall back to this site's own URL, which can follow
		the request's Host: never redirect then."""
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)
		self._assert_redirect(host)
		for unset in (None, "", "  "):
			with patch.dict(frappe.local.conf, {"growthx_web_url": unset}):
				self._assert_neutral(host)
				frappe.local.request = None
				frappe.local.form_dict = frappe._dict({"site": host})
				response = site_payment.go()
				self.assertEqual(response.status_code, 200, repr(unset))
				self.assertNotIn("Location", response.headers)

	def test_only_get_and_head(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)
		self.assertEqual(self._get(host, method="HEAD").status_code, 302)
		response = self._get(host, method="POST")
		self.assertEqual(response.status_code, 405)
		self.assertEqual(response.headers["Allow"], "GET, HEAD")
		self.assertNotIn("Location", response.headers)

	def test_a_failed_lookup_fails_closed(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		with (
			patch.object(pay_for_site, "_tenant_with_host", side_effect=Exception("db gone")),
			patch.object(frappe, "log_error") as log,
		):
			self._assert_neutral(site_sync.host_of(tenant.site_url))
		log.assert_called_once()

	def test_site_payment_go_answers_the_same(self):
		_, _, tenant = self._gx_customer("suspended", current_period_end="2026-11-01")
		host = site_sync.host_of(tenant.site_url)

		def go(site):
			frappe.local.request = None
			frappe.local.form_dict = frappe._dict({"site": site})
			return site_payment.go()

		response = go(host.upper())
		self.assertEqual(
			(response.status_code, response.headers["Location"]),
			(302, web_url() + "/login?next=/customer/billing"),
		)
		for site in ("unknown.example.com", "", None, "<script>alert(1)</script>", "https://" + host):
			response = go(site)
			self.assertEqual(response.status_code, 200, site)
			self.assertEqual(response.get_data(as_text=True), self._assert_neutral("unknown.example.com"))
