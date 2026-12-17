"""Brand-aware sign-in: auth.login, auth.google, auth.microsoft and auth.link_provider with `brand: "tbo"`
(the Team Back Office portal). The portal signs in only customers of a `tbo` account; anyone else is refused
like a wrong password (auth.login) or `404 no_account` (social). It never signs in staff, never starts a
sign-up and never adds a role. Google's and Microsoft's token endpoints are mocked; every key is fake."""

import base64
import json
import time
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts, brands, google_signin, microsoft_signin
from growthx_core.api.v1 import _core, auth

DIRECT = "erpnext-direct-test"  # a Direct product: an account with only these sites is `tbo`
APP = "test-brand-signin-app"  # a GrowthX app
PASSWORD = "Long-Enough-Pass-91"
PORTAL = "https://portal.teambackoffice.com"

TBO_CUSTOMER = "customer@example.com"
GX_CUSTOMER = "gx-brand-signin-growthx@example.com"
UNKNOWN = "gx-brand-signin-nobody@example.com"

GROWTHX_GOOGLE_ID = "growthx-test.apps.googleusercontent.com"
TBO_GOOGLE_ID = "tbo-test.apps.googleusercontent.com"
GROWTHX_MICROSOFT_ID = "66666666-7777-8888-9999-000000000000"
TBO_MICROSOFT_ID = "77777777-8888-9999-0000-111111111111"
STAFF_TENANT = "11111111-2222-3333-4444-555555555555"
OID = "aaaaaaaa-0000-0000-0000-000000000002"

CONF = {
	"google_oauth_client_id": GROWTHX_GOOGLE_ID,
	"google_oauth_client_secret": "growthx-fake-secret",
	"google_oauth_redirect_uri": "http://localhost:3000/api/auth/google/callback",
	"tbo_google_oauth_client_id": TBO_GOOGLE_ID,
	"tbo_google_oauth_client_secret": "tbo-fake-secret",
	"tbo_google_oauth_redirect_uri": None,  # the default: the portal's callback
	"microsoft_oauth_client_id": GROWTHX_MICROSOFT_ID,
	"microsoft_oauth_client_secret": "growthx-fake-secret",
	"microsoft_oauth_redirect_uri": "http://localhost:3000/api/auth/microsoft/callback",
	"microsoft_oauth_staff_tenant_id": STAFF_TENANT,
	"microsoft_oauth_tenant_id": None,
	"tbo_microsoft_oauth_client_id": TBO_MICROSOFT_ID,
	"tbo_microsoft_oauth_client_secret": "tbo-fake-secret",
	"tbo_microsoft_oauth_redirect_uri": None,
	"growthx_content_portal_login": 1,
}


def _call(fn, data=None):
	frappe.local.form_dict = frappe._dict(data or {})
	frappe.local.request = None
	frappe.local.request_ip = "127.0.0.1"
	with (
		patch.object(_core, "_idempotency_key", return_value=None),
		# An error response rolls back; keep whatever a refused attempt wrote, so the tests can see it.
		patch.object(frappe.db, "rollback"),
	):
		response = fn()
	return response.status_code, json.loads(response.get_data())


def _part(d: dict) -> str:
	return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def _token_response(claims: dict):
	response = MagicMock(status_code=200)
	response.json.return_value = {
		"id_token": f"{_part({'alg': 'RS256'})}.{_part(claims)}.signature",
		"access_token": "x",
	}
	return response


def _google(client_id=TBO_GOOGLE_ID, **claims):
	claims = {
		"iss": "https://accounts.google.com",
		"aud": client_id,
		"sub": "brand-signin-sub",
		"email": TBO_CUSTOMER,
		"email_verified": True,
		"name": "Portal Person",
		"exp": int(time.time()) + 3600,
		**claims,
	}
	return patch.object(google_signin.requests, "post", return_value=_token_response(claims))


def _microsoft(tid=microsoft_signin.PERSONAL_TENANT, client_id=TBO_MICROSOFT_ID, **claims):
	claims = {
		"iss": f"https://login.microsoftonline.com/{tid}/v2.0",
		"aud": client_id,
		"tid": tid,
		"sub": "pairwise-id",
		"oid": OID,
		"email": TBO_CUSTOMER,
		"name": "Portal Person",
		"exp": int(time.time()) + 3600,
		**claims,
	}
	return patch.object(microsoft_signin.requests, "post", return_value=_token_response(claims))


class TestBrandSignin(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.conf = patch.dict(frappe.conf, CONF)
		self.conf.start()
		self.addCleanup(self.conf.stop)  # also when the rest of setUp fails (tearDown wouldn't run)
		for slug, availability in ((DIRECT, "hidden"), (APP, "available")):
			if not frappe.db.exists("GX Product", slug):
				frappe.get_doc(
					{
						"doctype": "GX Product",
						"slug": slug,
						"product_name": slug,
						"availability": availability,
					}
				).insert()
		brands.ensure_brands()
		frappe.db.set_value("GX Brand", "tbo", {"enabled": 1, "web_url": PORTAL})
		self._customer(TBO_CUSTOMER, DIRECT)
		self._customer(GX_CUSTOMER, APP)
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.db.rollback()

	def _customer(self, email: str, product: str) -> str:
		user, _ = accounts.create_customer_account(
			email=email, full_name="Brand Signin", company=f"Brand Signin {product}", password=PASSWORD
		)
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": frappe.db.get_value("GX Account", {"user": user}),
				"product": product,
				"origin": "imported" if product == DIRECT else "provisioned",
				"subdomain": "brand-signin-" + frappe.generate_hash(length=10),
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		return user

	def _login(self, email, password=PASSWORD, brand=None):
		frappe.set_user("Guest")
		data = {"email": email, "password": password}
		if brand is not None:
			data["brand"] = brand
		return _call(auth.login, data)

	def _tokens(self, user: str) -> int:
		return frappe.db.count("GX Auth Token", {"user": user})

	def _as_user(self, user, fn, data):
		frappe.set_user(user)  # before the form: set_user resets frappe.local.form_dict
		frappe.local.gx_token = "test-token"
		with patch.object(_core, "_require_auth", return_value=None):
			return _call(fn, data)

	# ------------------------------------------------------------ auth.login

	def test_login_tbo_customer_ok(self):
		status, body = self._login(TBO_CUSTOMER, brand="tbo")
		self.assertEqual(status, 200, body)
		self.assertTrue(body["accessToken"].startswith("gxa_"))
		self.assertEqual((body["user"]["email"], body["user"]["brand"]), (TBO_CUSTOMER, "tbo"))

	def test_login_tbo_refuses_growthx_customer_like_wrong_password(self):
		wrong_password = self._login(GX_CUSTOMER, password="Wrong-Password-000")
		unknown_email = self._login(UNKNOWN, brand="tbo")
		refused = self._login(GX_CUSTOMER, brand="tbo")  # the right password
		self.assertEqual(wrong_password[0], 401)
		self.assertEqual(wrong_password[1]["error"]["code"], "invalid_credentials")
		# Status, code and message: nothing tells a refusal apart from a wrong password or an unknown email.
		self.assertEqual(refused, wrong_password)
		self.assertEqual(refused, unknown_email)
		self.assertEqual(self._tokens(GX_CUSTOMER), 0)  # no session for the refused user

	def test_login_tbo_refuses_admin_and_partner(self):
		frappe.set_user("Administrator")
		admin = accounts.create_user(
			"gx-brand-signin-admin@example.com", "Brand Admin", PASSWORD, "GrowthX Admin"
		)
		partner = accounts.create_partner_account(
			email="gx-brand-signin-partner@example.com", full_name="Brand Partner", password=PASSWORD
		)
		editor = accounts.create_user(
			"gx-brand-signin-editor@example.com", "Brand Editor", PASSWORD, "GrowthX Content Editor"
		)
		wrong_password = self._login(TBO_CUSTOMER, password="Wrong-Password-000", brand="tbo")
		for user in (admin, partner, editor):
			before = self._tokens(user)
			self.assertEqual(self._login(user, brand="tbo"), wrong_password, user)
			self.assertEqual(self._tokens(user), before, user)
			# Their password is right: without a brand they sign in as today. An account that is only a
			# content editor gets the authenticator-code step first (202, then `login_code`), not a token.
			# The step itself is stubbed: it reads Frappe's OTP secret, which commits (and would keep this
			# test's users and products); test_login_code covers it.
			with patch.object(auth.login_codes, "start", return_value={"codeRequired": True}) as start:
				status, body = self._login(user)
			if user == editor:
				self.assertEqual((status, body), (202, {"codeRequired": True}), user)
				start.assert_called_once_with(editor)
				self.assertEqual(self._tokens(user), before, user)
			else:
				self.assertEqual(status, 200, user)
				start.assert_not_called()

	def test_tbo_customer_who_is_also_a_content_editor_is_refused(self):
		frappe.set_user("Administrator")
		frappe.get_doc("User", TBO_CUSTOMER).add_roles("GrowthX Content Editor")
		self.assertEqual(brands.user_brand(TBO_CUSTOMER), "growthx")
		wrong_password = self._login(TBO_CUSTOMER, password="Wrong-Password-000", brand="tbo")
		self.assertEqual(wrong_password[0], 401)
		self.assertEqual(self._login(TBO_CUSTOMER, brand="tbo"), wrong_password)
		with _google():
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		self.assertEqual(self._tokens(TBO_CUSTOMER), 0)
		self.assertEqual(accounts.social_providers(TBO_CUSTOMER), [])

	def test_login_tbo_email_case_whitespace(self):
		status, body = self._login(" Customer@Example.com ", brand="tbo")
		self.assertEqual(status, 200, body)
		self.assertEqual((body["user"]["email"], body["user"]["brand"]), (TBO_CUSTOMER, "tbo"))

	def test_login_without_brand_unchanged(self):
		for brand in (None, "", "growthx"):
			status, body = self._login(TBO_CUSTOMER, brand=brand)
			self.assertEqual(status, 200, (brand, body))
			self.assertEqual(body["user"]["brand"], "tbo")
		status, body = self._login(GX_CUSTOMER)
		self.assertEqual((status, body["user"]["brand"]), (200, "growthx"))

	# ------------------------------------------------------------ auth.google

	def test_google_tbo_uses_tbo_keys_and_redirect(self):
		with _google() as post:
			status, body = _call(auth.google, {"code": "4/abc", "codeVerifier": "v" * 43, "brand": "tbo"})
		self.assertEqual(status, 200, body)
		self.assertEqual((body["user"]["email"], body["user"]["brand"]), (TBO_CUSTOMER, "tbo"))
		sent = post.call_args.kwargs["data"]
		self.assertEqual(sent["client_id"], TBO_GOOGLE_ID)
		self.assertEqual(sent["client_secret"], CONF["tbo_google_oauth_client_secret"])
		self.assertEqual(sent["redirect_uri"], f"{PORTAL}/api/auth/google/callback")
		self.assertEqual(google_signin.redirect_uri("tbo"), f"{PORTAL}/api/auth/google/callback")
		with patch.dict(frappe.conf, {"tbo_google_oauth_redirect_uri": "http://localhost:3001/cb"}):
			self.assertEqual(google_signin.redirect_uri("tbo"), "http://localhost:3001/cb")
		# A token issued to the GrowthX client isn't accepted for the portal.
		with _google(client_id=GROWTHX_GOOGLE_ID):
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (400, "google_failed"))

	def test_google_tbo_missing_keys_unavailable(self):
		with patch.dict(frappe.conf, {"tbo_google_oauth_client_secret": None}), _google() as post:
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (503, "google_unavailable"))
		post.assert_not_called()  # the GrowthX keys are never used instead

	def test_google_tbo_unknown_email_no_account(self):
		with _google(email=UNKNOWN):
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		self.assertNotIn("growthx", body["error"]["message"].lower())
		self.assertNotIn("signupToken", body)
		self.assertFalse(frappe.db.exists("User", {"email": UNKNOWN}))

	def test_google_tbo_growthx_customer_no_account(self):
		with _google(email=UNKNOWN):
			unknown = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		with _google(email=GX_CUSTOMER):
			refused = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((refused[0], refused[1]["error"]["code"]), (404, "no_account"))
		self.assertEqual(refused, unknown)
		self.assertEqual(self._tokens(GX_CUSTOMER), 0)
		self.assertEqual(accounts.social_providers(GX_CUSTOMER), [])

	def test_google_tbo_identity_email_case_matches_customer(self):
		with _google(email="Customer@Example.COM"):
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual(status, 200, body)
		self.assertEqual(body["user"]["email"], TBO_CUSTOMER)
		with _microsoft(email="CUSTOMER@example.com", oid="aaaaaaaa-0000-0000-0000-000000000003"):
			status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": "tbo"})
		self.assertEqual(status, 200, body)
		self.assertEqual(body["user"]["email"], TBO_CUSTOMER)

	# ------------------------------------------------------------ auth.microsoft

	def test_microsoft_tbo_uses_tbo_keys_and_redirect(self):
		with _microsoft() as post:
			status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": "tbo"})
		self.assertEqual(status, 200, body)
		self.assertEqual(body["user"]["brand"], "tbo")
		sent = post.call_args.kwargs["data"]
		self.assertEqual(sent["client_id"], TBO_MICROSOFT_ID)
		self.assertEqual(sent["client_secret"], CONF["tbo_microsoft_oauth_client_secret"])
		self.assertEqual(sent["redirect_uri"], f"{PORTAL}/api/auth/microsoft/callback")

	def test_microsoft_tbo_staff_tenant_never_admin(self):
		users = frappe.db.count("User")
		staff_audits = {"action": ("like", "staff.%")}
		audits = frappe.db.count("GX Audit Log", staff_audits)
		# A new staff-directory email, and one that is a tbo customer's: neither signs in or gains a role.
		for email in ("gx-brand-signin-staff@teambackoffice.com", TBO_CUSTOMER):
			with _microsoft(tid=STAFF_TENANT, email=email):
				status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": "tbo"})
			self.assertEqual((status, body["error"]["code"]), (404, "no_account"), email)
		self.assertEqual(frappe.db.count("User"), users)
		self.assertNotIn("GrowthX Admin", frappe.get_roles(TBO_CUSTOMER))
		self.assertEqual(self._tokens(TBO_CUSTOMER), 0)
		self.assertEqual(accounts.social_providers(TBO_CUSTOMER), [])
		self.assertEqual(frappe.db.count("GX Audit Log", staff_audits), audits)

	def test_microsoft_tbo_unknown_email_no_account(self):
		users = frappe.db.count("User")
		with _microsoft(email=UNKNOWN):
			status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		self.assertEqual(frappe.db.count("User"), users)

	# ------------------------------------------------------------ auth.link_provider

	def test_link_provider_tbo(self):
		with _google(email="someone-else@gmail.com") as post:
			status, body = self._as_user(
				TBO_CUSTOMER, auth.link_provider, {"provider": "google", "code": "4/abc", "brand": "tbo"}
			)
		self.assertEqual((status, body["socialLogins"]), (200, ["google"]), body)
		self.assertEqual(post.call_args.kwargs["data"]["client_id"], TBO_GOOGLE_ID)
		self.assertEqual(post.call_args.kwargs["data"]["redirect_uri"], f"{PORTAL}/api/auth/google/callback")

		# A GrowthX customer's token gets no_account and nothing is exchanged or linked.
		with _google(email="someone-else@gmail.com", sub="other-sub") as post:
			status, body = self._as_user(
				GX_CUSTOMER, auth.link_provider, {"provider": "google", "code": "4/abc", "brand": "tbo"}
			)
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		post.assert_not_called()
		self.assertEqual(accounts.social_providers(GX_CUSTOMER), [])

		# The portal has no GitHub or Apple.
		status, body = self._as_user(
			TBO_CUSTOMER, auth.link_provider, {"provider": "github", "code": "abc", "brand": "tbo"}
		)
		self.assertEqual((status, list(body["error"]["fields"])), (422, ["provider"]))

	# ------------------------------------------------------------ the switch and the brand value

	def test_switch_off_tbo_refuses_all(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("GX Brand", "tbo", "enabled", 0)
		wrong_password = self._login(TBO_CUSTOMER, password="Wrong-Password-000")
		self.assertEqual(self._login(TBO_CUSTOMER, brand="tbo"), wrong_password)
		with _google():
			status, body = _call(auth.google, {"code": "4/abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		with _microsoft():
			status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": "tbo"})
		self.assertEqual((status, body["error"]["code"]), (404, "no_account"))
		self.assertEqual(self._tokens(TBO_CUSTOMER), 0)
		# Without a brand the same customer signs in as today, as a GrowthX user.
		status, body = self._login(TBO_CUSTOMER)
		self.assertEqual((status, body["user"]["brand"]), (200, "growthx"))

	def test_unknown_brand_422(self):
		for brand in ("TBO", "x", 1):
			status, body = self._login(TBO_CUSTOMER, brand=brand)
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["brand"]), brand)
			with _google() as post:
				status, body = _call(auth.google, {"code": "4/abc", "brand": brand})
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["brand"]), brand)
			post.assert_not_called()
			with _microsoft() as post:
				status, body = _call(auth.microsoft, {"code": "0.Abc", "brand": brand})
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["brand"]), brand)
			post.assert_not_called()
		self.assertEqual(self._tokens(TBO_CUSTOMER), 0)
