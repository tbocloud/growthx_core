"""A look-alike of an account's email is never that account. The database's collation (utf8mb4_unicode_ci)
treats a dotted capital I (or the i with a dot it becomes in lower case) and accented letters as the plain
letter, so a lookup by email alone also finds other people's addresses: a domain anyone could register.
Sign-in, sign-up and the admin's email lookups use an account only when its stored email is exactly the
one given, letter case aside (`accounts.user_by_email`).

Google's and Microsoft's token endpoints are mocked (test_brand_signin); every key is fake."""

import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts, brands, direct
from growthx_core.api.v1 import _core, admin, auth
from growthx_core.tests.test_brand_signin import (
	APP,
	CONF,
	DIRECT,
	GROWTHX_GOOGLE_ID,
	GROWTHX_MICROSOFT_ID,
	PORTAL,
	STAFF_TENANT,
	_call,
	_google,
	_microsoft,
)

ADMIN_ROLE = "GrowthX Admin"


def _dotted_i(email: str) -> str:
	return email.replace("@mail", "@maİl")


def _accented(email: str) -> str:
	return email.replace(".example.com", ".exámple.com")


SPELLINGS = {"dotted capital I": _dotted_i, "accent after the first dot": _accented}


def _shown(body: dict):
	"""What a failing assertion may print: the error, or only the keys (never tokens)."""
	return body.get("error") or sorted(body)


class LookalikeTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		conf = patch.dict(frappe.conf, CONF)
		conf.start()
		self.addCleanup(conf.stop)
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

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.db.rollback()

	def _email(self) -> str:
		return f"gx-alike-{uuid.uuid4().hex[:8]}@mail.example.com"

	def _customer(self, product=APP) -> str:
		user, _ = accounts.create_customer_account(
			email=self._email(), full_name="Real Customer", company="Real Co", password="x" * 20 + "9A"
		)
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": frappe.db.get_value("GX Account", {"user": user}),
				"product": product,
				"origin": "imported" if product == DIRECT else "provisioned",
				"subdomain": "alike-" + frappe.generate_hash(length=10),
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		return user

	def _admin(self) -> str:
		user = frappe.get_doc(
			{"doctype": "User", "email": self._email(), "first_name": "Admin", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		user.add_roles(ADMIN_ROLE)
		return user.name

	def _closed(self) -> str:
		"""A customer whose account was closed: its email may sign up again."""
		user = self._customer()
		frappe.db.set_value("GX Account", {"user": user}, "status", "churned")
		frappe.db.set_value("User", user, "enabled", 0)
		return user

	def _state(self, user: str) -> tuple:
		"""What a look-alike must leave alone: tokens, linked sign-ins, roles, enabled, and how many users
		the address finds."""
		return (
			frappe.db.count("GX Auth Token", {"user": user}),
			frappe.db.count("User Social Login", {"parent": user}),
			sorted(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role")),
			frappe.db.get_value("User", user, "enabled"),
			frappe.db.count("User", {"email": user}),
		)

	def _refused(self, result, expected: tuple):
		status, body = result
		self.assertEqual((status, (body.get("error") or {}).get("code")), expected, _shown(body))


class TestLookalikeSocialSignIn(LookalikeTestCase):
	def _google_sign_in(self, email, sub, **data):
		frappe.set_user("Guest")
		with _google(client_id=GROWTHX_GOOGLE_ID, email=email, sub=sub):
			return _call(auth.google, {"code": "4/abc", **data})

	def test_google_lookalike_of_a_customer_or_an_admin_is_a_new_person(self):
		for make in (self._customer, self._admin):
			user = make()
			before = self._state(user)
			for label, spell in SPELLINGS.items():
				with self.subTest(user=make.__name__, spelling=label):
					sub = uuid.uuid4().hex
					status, body = self._google_sign_in(spell(user), sub)
					self.assertEqual((status, body.get("signupRequired")), (202, True), _shown(body))
					self.assertEqual(self._state(user), before)
					self.assertIsNone(accounts.user_by_social("google", sub))
					self._refused(
						self._google_sign_in(spell(user), sub, signInOnly=True), (404, "no_account")
					)

					# Signing up with it would make a second user with the "same" name: refused, as for any
					# taken email.
					form = {
						"accountType": "customer",
						"company": "Other Co",
						"socialToken": body["signupToken"],
					}
					self._refused(_call(auth.signup, form), (409, "email_taken"))
					self.assertEqual(self._state(user), before)

	def test_portal_lookalike_has_no_account(self):
		user = self._customer(DIRECT)
		before = self._state(user)
		for label, spell in SPELLINGS.items():
			for endpoint, provider in ((auth.google, _google), (auth.microsoft, _microsoft)):
				with self.subTest(spelling=label, endpoint=endpoint.__name__):
					frappe.set_user("Guest")
					with provider(email=spell(user)):
						self._refused(_call(endpoint, {"code": "4/abc", "brand": "tbo"}), (404, "no_account"))
					self.assertEqual(self._state(user), before)

	def test_the_same_address_in_another_letter_case_signs_in(self):
		customer, admin_user, portal = self._customer(), self._admin(), self._customer(DIRECT)
		for user in (customer, admin_user):
			self.assertEqual(self._google_sign_in(f" {user.upper()} ", uuid.uuid4().hex)[0], 200)
		frappe.set_user("Guest")
		with _google(email=portal.upper(), sub=uuid.uuid4().hex):
			self.assertEqual(_call(auth.google, {"code": "4/abc", "brand": "tbo"})[0], 200)

	def test_a_linked_provider_account_signs_in_whatever_its_email(self):
		user = self._customer()
		sub = uuid.uuid4().hex
		accounts.link_social(user, "google", sub)
		status, body = self._google_sign_in(_dotted_i(user), sub)
		self.assertEqual((status, (body.get("user") or {}).get("email")), (200, user), _shown(body))

	def _staff(self, email):
		frappe.set_user("Guest")
		with _microsoft(tid=STAFF_TENANT, client_id=GROWTHX_MICROSOFT_ID, email=email):
			return _call(auth.microsoft, {"code": "0.Abc"})

	def test_a_staff_lookalike_never_makes_a_customer_an_admin(self):
		user = self._customer()
		before = self._state(user)
		for label, spell in SPELLINGS.items():
			with self.subTest(spelling=label):
				self._refused(self._staff(spell(user)), (403, "account_unavailable"))
				self.assertEqual(self._state(user), before)

	def test_staff_already_linked_keep_signing_in(self):
		user = self._admin()
		self.assertEqual(self._staff(user.upper())[0], 200)  # links the Microsoft account
		self.assertEqual(self._staff(_accented(user))[0], 200)


class TestLookalikeSignUp(LookalikeTestCase):
	def test_a_closed_accounts_lookalike_cannot_take_it_over(self):
		user = self._closed()
		before = self._state(user)
		for label, spell in SPELLINGS.items():
			typed = spell(user)  # as a request sends it: get_email lower-cases it after checking it
			with self.subTest(spelling=label, step="signup"):
				form = {
					"accountType": "customer",
					"name": "Someone Else",
					"company": "Other Co",
					"email": typed,
					"password": "Long-Enough-Pass-91",
				}
				frappe.set_user("Guest")
				with patch.dict(frappe.conf, {"growthx_signup_email_code": 0}):
					self._refused(_call(auth.signup, form), (409, "email_taken"))
				self.assertEqual(self._state(user), before)
			with self.subTest(spelling=label, step="code"):
				frappe.set_user("Guest")
				with patch.object(frappe, "sendmail") as sendmail:
					self._refused(_call(auth.send_signup_code, {"email": typed}), (409, "email_taken"))
				self.assertEqual(sendmail.call_count, 0)
		self.assertEqual(accounts.reusable_user(user.upper()), user)  # its own address still can


class TestLookalikeAdminLookups(LookalikeTestCase):
	def test_a_direct_site_never_joins_a_lookalikes_account(self):
		live, closed = self._customer(DIRECT), self._closed()
		for label, spell in SPELLINGS.items():
			for user in (live, closed):
				with self.subTest(spelling=label, closed=user == closed):
					with self.assertRaises(_core.ApiError) as e:
						direct.existing_customer(spell(user).lower())
					self.assertEqual((e.exception.status, e.exception.code), (409, "email_in_use"))
		self.assertEqual(direct.existing_customer(live), frappe.db.get_value("GX Account", {"user": live}))
		self.assertIsNone(direct.existing_customer(closed))

	def test_add_staff_never_gives_the_role_to_a_lookalike(self):
		user = self._customer()
		before = self._state(user)
		for label, spell in SPELLINGS.items():
			with self.subTest(spelling=label):
				with patch.object(_core, "_require_auth"), patch.object(frappe, "sendmail") as sendmail:
					result = _call(
						admin.add_staff, {"email": spell(user), "name": "New Admin", "role": "admin"}
					)
				self._refused(result, (422, "validation_failed"))
				self.assertEqual(list(result[1]["error"]["fields"]), ["email"])
				self.assertEqual(sendmail.call_count, 0)
				self.assertEqual(self._state(user), before)
