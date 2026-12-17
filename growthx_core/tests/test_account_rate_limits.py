"""The email limits in auth.py count an account, not only what was typed: an address written with
accented or fullwidth letters finds the same User under the database's collation (utf8mb4_unicode_ci)
but has an email count of its own. An email no account has keeps its email count only."""

import hashlib
import json
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import check_password, update_password

from growthx_core.api.v1 import auth
from growthx_core.tests.test_login_code import remove_users

PASSWORD = "Long-Enough-Pass-91"
WRONG_PASSWORD = "Wrong-Pass-For-Limits-37"


def _accented(email: str) -> str:
	return email.replace(".com", ".c\u00f3m")


def _fullwidth(email: str) -> str:
	return email.replace(".com", ".c\uff4fm")


class TestAccountRateLimits(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		self.saved_ip = getattr(frappe.local, "request_ip", None)
		frappe.local.request_ip = f"198.51.100.{uuid.uuid4().int % 250 + 1}"
		self.email = f"gx-limit-{uuid.uuid4().hex[:8]}@example.com"
		user = frappe.get_doc(
			{"doctype": "User", "email": self.email, "first_name": "Limit", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		user.add_roles("GrowthX Partner")
		update_password(self.email, PASSWORD)
		frappe.db.commit()  # an error response rolls back
		self.counted = []
		frappe.flags.gx_enforce_rate_limits = True
		self.addCleanup(self._reset)

	def _reset(self):
		frappe.flags.gx_enforce_rate_limits = False
		ip = frappe.local.request_ip
		for name, seconds_key in self.counted:
			for parts in ([name, ip], [name, "email", seconds_key], [name, "account", self.email]):
				digest = hashlib.sha256("|".join(parts).encode()).hexdigest()
				frappe.cache.delete(frappe.cache.make_key("gx:rl:" + digest))
		frappe.local.request_ip = self.saved_ip
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.delete("GX Auth Token", {"user": self.email})
		remove_users([self.email])

	def _call(self, fn, **data):
		self.counted.append((fn.__name__, data["email"].lower()))
		frappe.local.form_dict = frappe._dict(data)
		frappe.local.request = None
		response = fn()
		body = json.loads(response.get_data())
		# The error, or only the keys: a failing test prints its variables, and a login's body holds tokens.
		return response.status_code, body.get("error") or sorted(body), response.headers.get("Retry-After")

	def _login(self, email: str, password: str = WRONG_PASSWORD):
		return self._call(auth.login, email=email, password=password)

	def _limited(self, result, label=None):
		status, error, retry_after = result
		self.assertEqual(status, 429, label)
		self.assertEqual(error["code"], "rate_limited", label)
		self.assertTrue(int(retry_after) > 0, label)
		return error

	def test_variants_share_the_accounts_login_count(self):
		for _ in range(5):
			self.assertEqual(self._login(self.email)[0], 401)
		with patch.object(auth, "check_password", wraps=check_password) as checked:
			accented = self._limited(self._login(_accented(self.email), PASSWORD), "accented")
			fullwidth = self._limited(self._login(_fullwidth(self.email), PASSWORD), "fullwidth")
		self.assertEqual(checked.call_count, 0, "limited before the password")
		# The same answer as the email's own limit.
		self.assertEqual([accented, fullwidth], [self._limited(self._login(self.email))] * 2)

	def test_the_accounts_count_also_stops_the_real_address(self):
		for variant in (_accented, _accented, _accented, _fullwidth, _fullwidth):
			self.assertEqual(self._login(variant(self.email))[0], 401)
		self._limited(self._login(self.email, PASSWORD))

	def test_an_unknown_email_keeps_its_own_count(self):
		unknown = f"gx-limit-nobody-{uuid.uuid4().hex[:8]}@example.com"
		for _ in range(5):
			self.assertEqual(self._login(unknown)[0], 401)
		self.assertEqual(self._login(_accented(unknown))[0], 401)  # nobody's account: a count of its own
		self._limited(self._login(unknown))
		self.assertEqual(self._login(self.email, PASSWORD)[0], 200)  # others are unaffected

	def test_forgot_password_counts_the_account_and_emails_its_address(self):
		frappe.set_user("Guest")
		with patch.object(auth.frappe, "sendmail") as sendmail:
			self.assertEqual(self._call(auth.forgot_password, email=_accented(self.email))[0], 202)
			# to the account's own address, never to the one typed: another domain could be someone else's
			self.assertEqual([c.kwargs["recipients"] for c in sendmail.call_args_list], [[self.email]])
			for _ in range(2):
				self.assertEqual(self._call(auth.forgot_password, email=self.email)[0], 202)
			self._limited(self._call(auth.forgot_password, email=_fullwidth(self.email)))
		self.assertEqual(len(sendmail.call_args_list), 3)

	def test_a_count_left_without_an_expiry_gets_one(self):
		# INCR made the key, but its EXPIRE never ran (a restart between the two): it must not last forever.
		digest = hashlib.sha256("|".join(["login", "account", self.email]).encode()).hexdigest()
		key = frappe.cache.make_key("gx:rl:" + digest)
		frappe.cache.set(key, 5)
		self._limited(self._login(self.email))
		self.assertTrue(0 < frappe.cache.ttl(key) <= 15 * 60)

	def test_a_later_try_does_not_move_the_window(self):
		self._login(self.email)
		digest = hashlib.sha256("|".join(["login", "account", self.email]).encode()).hexdigest()
		key = frappe.cache.make_key("gx:rl:" + digest)
		frappe.cache.expire(key, 100)
		self._login(self.email)
		self.assertTrue(0 < frappe.cache.ttl(key) <= 100)

	def test_signup_code_counts_the_account(self):
		frappe.set_user("Guest")
		for _ in range(5):
			self.assertEqual(self._call(auth.send_signup_code, email=self.email)[0], 409)  # taken
		self._limited(self._call(auth.send_signup_code, email=_accented(self.email)))
