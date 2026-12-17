"""Content editors (the /content portal) sign in with a password and then a code from their
authenticator app: the same secret as desk two-factor. Everyone else signs in as before.

`frappe.twofactor.get_otpsecret_for_` commits when it creates a secret, so a signed-in test user
outlives the test's rollback: `remove_users` deletes it afterwards (Frappe refuses new users after
60 in an hour). The test site has no outgoing email account, so `frappe.sendmail` is patched and
the setup email is checked through its arguments."""

import hashlib
import io
import json
import time
import uuid
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime
from unittest.mock import patch

import frappe
import frappe.twofactor
import pyotp
from frappe.tests import IntegrationTestCase
from frappe.utils.password import update_password

from growthx_core import login_code as login_codes
from growthx_core import tokens
from growthx_core.api.v1 import auth
from growthx_core.api.v1._core import ApiError

EDITOR_ROLE = "GrowthX Content Editor"
PASSWORD = "Long-Enough-Pass-91"
WRONG_CODE_MESSAGE = "That code isn't right. Check your authenticator app and try again."
EXPIRED_MESSAGE = "Your sign-in timed out. Please log in again."
TOO_MANY_MESSAGE = "Too many wrong codes for this account. Please try again tomorrow."
DAY = 24 * 60 * 60
# What the request around a logged event carries (dummies): none of it may reach the Error Log or Sentry.
REQUEST_DUMMIES = {
	"ticket": "dummy-ticket-Q7wZ3kV9pR2mX8nL4tY6",
	"code": "135791",
	"email": "dummy-sender@example.com",
	"password": "Dummy-Request-Pass-62",
}


def _call(fn, **data):
	frappe.local.form_dict = frappe._dict(data)
	frappe.local.request = None
	response = fn()
	return response.status_code, json.loads(response.get_data())


def _shown(body: dict):
	"""What a failing assertion may print: the error, or only the keys (never tokens or tickets)."""
	return body.get("error") or sorted(body)


def _code(user: str) -> str:
	return pyotp.TOTP(frappe.twofactor.get_otpsecret_for_(user)).now()


def _wrong_code(user: str) -> str:
	"""A well-formed code that isn't valid now, 30 s ago or 30 s ahead."""
	totp = pyotp.TOTP(frappe.twofactor.get_otpsecret_for_(user))
	now = time.time()
	valid = {totp.at(now + drift) for drift in (-30, 0, 30)}
	return next(c for c in (f"{d}" * 6 for d in range(10)) if c not in valid)


def _ticket_key(ticket: str) -> str:
	return "gx_login_code:" + hashlib.sha256(ticket.encode()).hexdigest()


def _counter_key(ticket: str) -> bytes:
	"""The ticket's try counter, a raw Redis key."""
	return frappe.cache.make_key("gx_login_code_attempts:" + hashlib.sha256(ticket.encode()).hexdigest())


def _account_key(user: str) -> bytes:
	"""The account's code-try counter across tickets, a raw Redis key."""
	return frappe.cache.make_key("gx_login_code_fails:" + user)


def _drop_ticket(ticket: str):
	frappe.cache.delete_value(_ticket_key(ticket))
	frappe.cache.delete(_counter_key(ticket))


def sign_in(email: str, password: str = PASSWORD) -> tuple[int, dict]:
	"""Sign in as the portal does: the password, then the authenticator code when Core asks for one."""
	frappe.set_user("Guest")
	with patch.object(frappe, "sendmail"):  # the setup email; test sites have no email account
		status, body = _call(auth.login, email=email, password=password)
	if status != 202:
		return status, body
	return _call(auth.login_code, ticket=body["ticket"], code=_code(email))


def _post_request(path: str, **fields):
	"""A real POST request context: `fields` as the JSON body and in form_dict, as Frappe sets them."""
	from werkzeug.test import EnvironBuilder
	from werkzeug.wrappers import Request

	frappe.local.request = Request(EnvironBuilder(method="POST", path=path, json=fields).get_environ())
	frappe.local.form_dict = frappe._dict(fields)


@contextmanager
def deferred_error_logs():
	"""The Error Log records deferred inside the block, captured instead of queued (the deferred-insert
	queue is shared and outlives the test). Yields the list they are added to."""
	logs = []

	def capture(doctype, records):
		if doctype == "Error Log":
			logs.extend(records if isinstance(records, list) else [records])

	with patch("frappe.deferred_insert.deferred_insert", side_effect=capture):
		yield logs


def remove_users(emails: list[str]):
	"""Delete test users, and their two-factor secrets, that a sign-in committed, and their code-try
	counters."""
	for email in emails:
		frappe.delete_doc("User", email, force=True, ignore_permissions=True, delete_permanently=True)
		for suffix in ("_otpsecret", "_otplogin"):
			frappe.twofactor.clear_default(email + suffix)
		frappe.cache.delete(_account_key(email))
	frappe.db.commit()


class TestLoginCode(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		self.email = self._user(EDITOR_ROLE)
		sendmail = patch.object(frappe, "sendmail")
		self.sendmail = sendmail.start()
		self.addCleanup(sendmail.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.local.request = None
		frappe.db.rollback()

	def _user(self, *roles):
		frappe.set_user("Administrator")
		email = f"gx-code-{uuid.uuid4().hex[:8]}@example.com"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Sree", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		user.add_roles(*roles)
		update_password(email, PASSWORD)
		self.addCleanup(remove_users, [email])  # after tearDown's rollback
		return email

	def _login(self, email=None, password=PASSWORD):
		frappe.set_user("Guest")
		status, body = _call(auth.login, email=email or self.email, password=password, client="web")
		if status == 202:
			self.addCleanup(_drop_ticket, body["ticket"])
		return status, body

	def _ticket(self, email=None):
		status, body = self._login(email)
		self.assertEqual(status, 202, _shown(body))
		return body["ticket"]

	def _send_code(self, ticket, code):
		frappe.set_user("Guest")
		return _call(auth.login_code, ticket=ticket, code=code, client="web")

	def _assert_error(self, result, status, code, message=None):
		self.assertEqual(result[0], status, _shown(result[1]))
		self.assertEqual(result[1]["error"]["code"], code)
		if message:
			self.assertEqual(result[1]["error"]["message"], message)

	# ---------------------------------------------------------------- step one

	def test_editor_login_asks_for_a_code(self):
		status, body = self._login()
		self.assertEqual(status, 202, _shown(body))
		self.assertEqual(set(body), {"codeRequired", "ticket", "enrolled", "expiresAt"})
		self.assertIs(body["codeRequired"], True)
		self.assertGreaterEqual(len(body["ticket"]), 40)
		expires = datetime.strptime(body["expiresAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
		self.assertAlmostEqual((expires - datetime.now(UTC)).total_seconds(), 600, delta=10)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)

	def test_admin_customer_and_admin_editor_log_in_as_before(self):
		for roles in (("GrowthX Admin",), ("GrowthX Customer",), ("GrowthX Admin", EDITOR_ROLE)):
			email = self._user(*roles)
			status, body = self._login(email)
			self.assertEqual(status, 200, (roles, _shown(body)))
			self.assertTrue(body["accessToken"], roles)

	def test_unenrolled_editor_gets_the_setup_email(self):
		status, body = self._login()
		self.assertEqual(status, 202, _shown(body))
		self.assertIs(body["enrolled"], False)
		self.sendmail.assert_called_once()
		sent = self.sendmail.call_args.kwargs
		self.assertEqual(sent["recipients"], self.email)
		self.assertTrue(sent["subject"].startswith("One Time Password (OTP) Registration Code"))
		self.assertIn("/qrcode?k=", sent["message"])  # the QR code comes by email only
		text = json.dumps(body)
		for secret_part in ("otpauth://", "/qrcode", frappe.twofactor.get_otpsecret_for_(self.email)):
			self.assertNotIn(secret_part, text)

	def test_setup_email_failure_keeps_the_secret_out_of_logs(self):
		started = frappe.utils.now_datetime()
		tickets_before = len(frappe.cache.get_keys("gx_login_code"))
		self.sendmail.side_effect = frappe.OutgoingEmailError("Please setup default outgoing Email Account")
		with deferred_error_logs() as logs:
			result = self._login()
		self._assert_error(
			result,
			503,
			"email_unavailable",
			"We couldn't send the setup email just now. Please try again in a few minutes.",
		)
		# Logged once, deferred (survives the rollback), by name only: no traceback of frame variables.
		self.assertEqual(
			[(log["method"], log["error"]) for log in logs],
			[("GrowthX: editor setup email failed", "OutgoingEmailError")],
		)
		secret = frappe.twofactor.get_otpsecret_for_(self.email)
		new_logs = frappe.get_all("Error Log", {"creation": (">=", started)}, ["method", "error"])
		for text in (json.dumps(result[1]), json.dumps(logs, default=str), json.dumps(new_logs, default=str)):
			for secret_part in ("otpauth://", "/qrcode", secret):
				self.assertNotIn(secret_part, text)
		# No ticket was made, and no tokens.
		self.assertEqual(len(frappe.cache.get_keys("gx_login_code")), tickets_before)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)

	def test_enrolled_editor_gets_no_email(self):
		frappe.twofactor.get_otpsecret_for_(self.email)
		frappe.twofactor.set_default(self.email + "_otplogin", 1)
		status, body = self._login()
		self.assertEqual(status, 202, _shown(body))
		self.assertIs(body["enrolled"], True)
		self.sendmail.assert_not_called()

	# ---------------------------------------------------------------- step two

	def test_right_code_signs_in_and_enrols(self):
		ticket = self._ticket()
		self.assertFalse(frappe.twofactor.get_default(self.email + "_otplogin"))
		status, body = self._send_code(ticket, _code(self.email))
		self.assertEqual(status, 200, _shown(body))
		self.assertEqual(set(body), {"accessToken", "expiresAt", "refreshToken", "refreshExpiresAt", "user"})
		self.assertEqual(body["user"]["role"], "content_editor")
		self.assertEqual(body["user"]["email"], self.email)
		self.assertTrue(frappe.twofactor.get_default(self.email + "_otplogin"))
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email, "status": "Active"}), 1)

	def test_desk_secret_is_reused(self):
		secret = frappe.twofactor.get_otpsecret_for_(self.email)  # as desk creates it
		ticket = self._ticket()
		status, body = self._send_code(ticket, pyotp.TOTP(secret).now())
		self.assertEqual(status, 200, _shown(body))
		self.assertEqual(frappe.twofactor.get_otpsecret_for_(self.email), secret)

	def test_wrong_code(self):
		ticket = self._ticket()
		result = self._send_code(ticket, _wrong_code(self.email))
		self._assert_error(result, 401, "invalid_code", WRONG_CODE_MESSAGE)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)
		# The ticket survives a wrong code.
		self.assertEqual(self._send_code(ticket, _code(self.email))[0], 200)

	def test_five_wrong_codes_end_the_ticket(self):
		ticket = self._ticket()
		for _ in range(5):
			self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		self.assertIsNone(frappe.cache.get_value(_ticket_key(ticket), use_local_cache=False))
		self.assertIsNone(frappe.cache.get(_counter_key(ticket)))  # neither key is left
		result = self._send_code(ticket, _code(self.email))
		self._assert_error(result, 401, "code_expired", EXPIRED_MESSAGE)

	def test_tries_are_counted_before_the_code_is_checked(self):
		# Five tries already counted (in flight at once, say) while the ticket still exists: a sixth
		# isn't checked at all, even with the right code.
		ticket = self._ticket()
		frappe.cache.incrby(_counter_key(ticket), 5)
		result = self._send_code(ticket, _code(self.email))
		self._assert_error(result, 401, "code_expired", EXPIRED_MESSAGE)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)

	def test_a_lost_counter_ends_the_ticket(self):
		# The ticket ended between reading it and counting the try: counting made a new counter with
		# no expiry, which must not live on (or count from zero again).
		ticket = self._ticket()
		frappe.cache.delete(_counter_key(ticket))
		self._assert_error(self._send_code(ticket, _code(self.email)), 401, "code_expired", EXPIRED_MESSAGE)
		self.assertIsNone(frappe.cache.get(_counter_key(ticket)))
		self.assertIsNone(frappe.cache.get_value(_ticket_key(ticket), use_local_cache=False))

	def test_ticket_is_single_use(self):
		ticket = self._ticket()
		self.assertEqual(self._send_code(ticket, _code(self.email))[0], 200)
		self._assert_error(self._send_code(ticket, _code(self.email)), 401, "code_expired", EXPIRED_MESSAGE)

	def test_unknown_ticket(self):
		self._ticket()
		result = self._send_code("not-a-ticket", _code(self.email))
		self._assert_error(result, 401, "code_expired", EXPIRED_MESSAGE)

	def test_expired_ticket(self):
		ticket = self._ticket()
		key = _ticket_key(ticket)
		self.assertIsNone(frappe.cache.get_value("gx_login_code:" + ticket))  # stored as its hash only
		self.assertEqual(frappe.cache.get_value(key), {"user": self.email})
		self.assertAlmostEqual(frappe.cache.ttl(frappe.cache.make_key(key)), 600, delta=10)
		self.assertEqual(frappe.cache.get(_counter_key(ticket)), b"0")
		self.assertAlmostEqual(frappe.cache.ttl(_counter_key(ticket)), 600, delta=10)
		frappe.cache.delete_value(key)  # what Redis does after 600 s
		frappe.cache.delete(_counter_key(ticket))
		self._assert_error(self._send_code(ticket, _code(self.email)), 401, "code_expired", EXPIRED_MESSAGE)

	def test_disabled_or_switched_off_between_steps(self):
		ticket = self._ticket()
		frappe.db.set_value("User", self.email, "enabled", 0)
		self._assert_error(self._send_code(ticket, _code(self.email)), 401, "code_expired", EXPIRED_MESSAGE)

		frappe.db.set_value("User", self.email, "enabled", 1)
		ticket = self._ticket()
		with patch.dict(frappe.conf, {"growthx_content_portal_login": 0}):
			result = self._send_code(ticket, _code(self.email))
		self._assert_error(result, 401, "code_expired", EXPIRED_MESSAGE)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)

	def test_refused_recheck_leaves_the_editor_unenrolled(self):
		# `<user>_otplogin` is desk's too: a right code that ends in code_expired (portal sign-in switched
		# off since the password step) must not mark the app as set up.
		ticket = self._ticket()
		with patch.dict(frappe.conf, {"growthx_content_portal_login": 0}):
			result = self._send_code(ticket, _code(self.email))
		self._assert_error(result, 401, "code_expired", EXPIRED_MESSAGE)
		self.assertFalse(frappe.twofactor.get_default(self.email + "_otplogin"))
		self.assertFalse(
			frappe.db.exists("DefaultValue", {"parent": "__2fa", "defkey": self.email + "_otplogin"})
		)

	def test_malformed_code(self):
		ticket = self._ticket()
		for code in ("12345", "abcdef", "1234567", "١٢٣٤٥٦", 123456, None):
			status, body = self._send_code(ticket, code)
			self.assertEqual(status, 422, (code, _shown(body)))
			self.assertIn("code", body["error"]["fields"], code)
		# A malformed code never uses up a try.
		self.assertEqual(frappe.cache.get(_counter_key(ticket)), b"0")
		self.assertEqual(self._send_code(ticket, _code(self.email))[0], 200)

	# ---------------------------------------------------------------- wrong codes per account

	def test_ten_wrong_codes_across_tickets_lock_the_account(self):
		tickets = [self._ticket() for _ in range(4)]
		with deferred_error_logs():
			for ticket, tries in zip(tickets, (4, 4, 2), strict=False):
				for _ in range(tries):
					result = self._send_code(ticket, _wrong_code(self.email))
					self._assert_error(result, 401, "invalid_code", WRONG_CODE_MESSAGE)
			# The fourth ticket was issued before the cap: even the right code isn't checked now.
			result = self._send_code(tickets[3], _code(self.email))
		self._assert_error(result, 429, "rate_limited", TOO_MANY_MESSAGE)
		self.assertIsNone(frappe.cache.get_value(_ticket_key(tickets[3]), use_local_cache=False))
		self.assertIsNone(frappe.cache.get(_counter_key(tickets[3])))
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)
		self.assertFalse(frappe.twofactor.get_default(self.email + "_otplogin"))

	def test_at_the_cap_the_right_password_gets_429_and_no_email(self):
		frappe.cache.set(_account_key(self.email), 10, ex=60 * 60)
		tickets_before = len(frappe.cache.get_keys("gx_login_code:"))
		frappe.set_user("Guest")
		frappe.local.form_dict = frappe._dict(email=self.email, password=PASSWORD, client="web")
		frappe.local.request = None
		response = auth.login()
		self.assertEqual(response.status_code, 429)
		self.assertEqual(
			json.loads(response.get_data())["error"], {"code": "rate_limited", "message": TOO_MANY_MESSAGE}
		)
		self.assertTrue(0 < int(response.headers["Retry-After"]) <= 60 * 60)
		self.sendmail.assert_not_called()  # no setup email
		self.assertEqual(len(frappe.cache.get_keys("gx_login_code:")), tickets_before)  # no ticket
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)
		# A wrong password still answers as before: the cap shows only to someone with the password.
		self._assert_error(self._login(password="Wrong-Password-77"), 401, "invalid_credentials")

	def test_a_capped_counter_without_an_expiry_gets_one(self):
		frappe.cache.set(_account_key(self.email), 10)  # no expiry: must not lock the account forever
		self._assert_error(self._login(), 429, "rate_limited", TOO_MANY_MESSAGE)
		self.assertTrue(0 < frappe.cache.ttl(_account_key(self.email)) <= DAY)

	def test_right_code_after_wrong_ones_clears_the_count(self):
		ticket = self._ticket()
		for _ in range(3):
			self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		self.assertEqual(frappe.cache.get(_account_key(self.email)), b"3")
		self.assertEqual(self._send_code(ticket, _code(self.email))[0], 200)
		self.assertIsNone(frappe.cache.get(_account_key(self.email)))

	def test_malformed_codes_cost_no_account_try(self):
		ticket = self._ticket()
		self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		for code in ("12345", "abcdef", "1234567", "١٢٣٤٥٦", 123456, None):
			self.assertEqual(self._send_code(ticket, code)[0], 422, code)
		self.assertEqual(frappe.cache.get(_account_key(self.email)), b"1")

	def test_the_count_lasts_a_day_from_the_first_try(self):
		key = _account_key(self.email)
		ticket = self._ticket()
		self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		self.assertTrue(DAY - 60 < frappe.cache.ttl(key) <= DAY)
		# Later tries don't move the window.
		frappe.cache.expire(key, 100)
		self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		self.assertTrue(0 < frappe.cache.ttl(key) <= 100)
		# A counter found without an expiry gets one.
		frappe.cache.persist(key)
		self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
		self.assertTrue(0 < frappe.cache.ttl(key) <= DAY)
		self.assertEqual(frappe.cache.get(key), b"3")

	def test_one_error_log_when_the_cap_is_reached(self):
		frappe.cache.set(_account_key(self.email), 8, ex=60 * 60)
		ticket = self._ticket()
		with deferred_error_logs() as logs:
			self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
			self.assertEqual(logs, [])  # 9
			self._assert_error(self._send_code(ticket, _wrong_code(self.email)), 401, "invalid_code")
			self.assertEqual(len(logs), 1)  # 10: the cap
			self._assert_error(
				self._send_code(ticket, _code(self.email)), 429, "rate_limited", TOO_MANY_MESSAGE
			)
			self._assert_error(self._login(), 429, "rate_limited", TOO_MANY_MESSAGE)
		# Once per window, deferred, and only the user's name: no ticket, code, secret or traceback.
		self.assertEqual(
			[(log["method"], log["error"]) for log in logs],
			[("Editor sign-in: too many wrong codes", self.email)],
		)

	def test_tries_in_flight_cant_pass_the_account_cap(self):
		# Ten tries already counted for the account (in flight at once, say): another isn't checked at
		# all, even with the right code, and ends its ticket.
		ticket = self._ticket()
		frappe.cache.incrby(_account_key(self.email), 10)
		frappe.cache.expire(_account_key(self.email), 60 * 60)
		with (
			patch.object(pyotp.TOTP, "verify") as check,
			deferred_error_logs() as logs,
		):
			result = self._send_code(ticket, _code(self.email))
		self._assert_error(result, 429, "rate_limited", TOO_MANY_MESSAGE)
		check.assert_not_called()
		self.assertEqual(logs, [])  # the try that reached the cap logged; refusals don't
		self.assertIsNone(frappe.cache.get_value(_ticket_key(ticket), use_local_cache=False))
		self.assertIsNone(frappe.cache.get(_counter_key(ticket)))
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": self.email}), 0)

	# ---------------------------------------------------------------- what the logs keep

	def _assert_only(self, logs, title, message):
		"""One Error Log with exactly this title and message, and nothing from the request around it."""
		self.assertEqual([(log["method"], log["error"]) for log in logs], [(title, message)])
		self.assertFalse(bool(logs[0].get("metadata")), "the Error Log stored the request")
		text = json.dumps(logs, default=str)
		for field, value in REQUEST_DUMMIES.items():
			self.assertFalse(value in text, f"the request's {field} reached the Error Log")
		# The queued record becomes a v16 Error Log as Frappe's flush inserts it. `tabError Log` is MyISAM
		# (no transactions), so the rollback can't undo this: the cleanup deletes it.
		frappe.set_user("Administrator")
		saved = frappe.get_doc({**logs[0], "doctype": "Error Log"}).insert()
		self.addCleanup(frappe.db.delete, "Error Log", {"name": saved.name})
		self.assertEqual((saved.method, saved.error, saved.metadata), (title, message, None))

	def test_cap_log_keeps_the_request_out(self):
		frappe.cache.set(_account_key(self.email), 9, ex=60 * 60)
		ticket = self._ticket()
		_post_request(
			"/api/method/growthx_core.api.v1.auth.login_code",
			ticket=REQUEST_DUMMIES["ticket"],
			code=REQUEST_DUMMIES["code"],
			client="web",
		)
		with (
			deferred_error_logs() as logs,
			patch("frappe.utils.sentry.capture_exception") as sentry,
			self.assertRaises(ApiError) as refused,
		):
			login_codes.verify(ticket, _wrong_code(self.email))  # the tenth wrong code
		self.assertEqual(refused.exception.code, "invalid_code")
		self._assert_only(logs, "Editor sign-in: too many wrong codes", self.email)
		sentry.assert_not_called()

	def test_setup_email_log_keeps_the_request_out(self):
		self.sendmail.side_effect = frappe.OutgoingEmailError("Please setup default outgoing Email Account")
		_post_request(
			"/api/method/growthx_core.api.v1.auth.login",
			email=REQUEST_DUMMIES["email"],
			password=REQUEST_DUMMIES["password"],
			ticket=REQUEST_DUMMIES["ticket"],
			code=REQUEST_DUMMIES["code"],
			client="web",
		)
		with (
			deferred_error_logs() as logs,
			patch("frappe.utils.sentry.capture_exception") as sentry,
			self.assertRaises(ApiError) as refused,
		):
			login_codes.start(self.email)
		self.assertEqual(refused.exception.code, "email_unavailable")
		self._assert_only(logs, "GrowthX: editor setup email failed", "OutgoingEmailError")
		sentry.assert_not_called()

	# ---------------------------------------------------------------- go-live

	def test_patch_ends_editor_sessions_only(self):
		from growthx_core.patches.v1 import end_editor_password_sessions

		admin_editor = self._user("GrowthX Admin", EDITOR_ROLE)
		disabled_editor = self._user(EDITOR_ROLE)
		for user in (self.email, admin_editor, disabled_editor):
			tokens.issue(user)
			tokens.issue(user)
		frappe.db.set_value("User", disabled_editor, "enabled", 0)

		out = io.StringIO()
		with redirect_stdout(out):
			end_editor_password_sessions.execute()

		for user in (self.email, disabled_editor):
			self.assertEqual(frappe.db.count("GX Auth Token", {"user": user, "status": "Active"}), 0)
			self.assertEqual(frappe.db.count("GX Auth Token", {"user": user, "status": "Revoked"}), 2)
		self.assertEqual(frappe.db.count("GX Auth Token", {"user": admin_editor, "status": "Active"}), 2)
		self.assertNotIn("@", out.getvalue())  # the count only, never who


class TestResetOtpSecret(IntegrationTestCase):
	"""Desk's "Reset OTP Secret" is DevOps's (System Manager) alone (spec §6.6: lost phone). Frappe lets
	anyone reset their own, and a password-reset link signs in without two-factor, so the mailbox alone
	would remove an editor's authenticator."""

	METHOD = "frappe.twofactor.reset_otp_secret"

	def setUp(self):
		frappe.set_user("Administrator")
		# Frappe's "OTP Secret Reset" email goes through the job queue: keep it off the shared queue.
		enqueue = patch.object(frappe.twofactor, "enqueue")
		self.enqueue = enqueue.start()
		self.addCleanup(enqueue.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None
		frappe.db.rollback()

	def _enrolled_user(self, *roles):
		frappe.set_user("Administrator")
		email = f"gx-reset-{uuid.uuid4().hex[:8]}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Sree", "send_welcome_email": 0}
		).insert(ignore_permissions=True).add_roles(*roles)
		self.addCleanup(remove_users, [email])  # the secret is committed when it's made
		frappe.twofactor.get_otpsecret_for_(email)
		frappe.twofactor.set_default(email + "_otplogin", 1)
		return email

	def _has_second_factor(self, email) -> tuple[bool, bool]:
		"""Whether the secret and the enrolment flag are there (never their values)."""
		return tuple(bool(frappe.twofactor.get_default(email + s)) for s in ("_otpsecret", "_otplogin"))

	def _request(self, as_user, target):
		"""A POST to Frappe's method path, signed in as `as_user`."""
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		frappe.set_user(as_user)
		frappe.local.request = Request(
			EnvironBuilder(method="POST", path=f"/api/method/{self.METHOD}").get_environ()
		)
		frappe.local.form_dict = frappe._dict(user=target)

	def test_an_editor_cannot_reset_their_own(self):
		from frappe.api.v2 import handle_rpc_call
		from frappe.handler import execute_cmd

		editor = self._enrolled_user(EDITOR_ROLE)
		for call in (execute_cmd, handle_rpc_call):  # /api/method/… and /api/v2/method/…
			self._request(editor, editor)
			with self.assertRaises(frappe.PermissionError, msg=call.__module__):
				call(self.METHOD)
			frappe.set_user("Administrator")
			self.assertEqual(self._has_second_factor(editor), (True, True), call.__module__)
		self.enqueue.assert_not_called()

	def test_a_system_manager_resets_another_users(self):
		from frappe.handler import execute_cmd

		editor = self._enrolled_user(EDITOR_ROLE)
		manager = self._enrolled_user("System Manager")
		self._request(manager, editor)
		execute_cmd(self.METHOD)  # desk's button calls this method
		frappe.set_user("Administrator")
		self.assertEqual(self._has_second_factor(editor), (False, False))
		self.enqueue.assert_called_once()  # Frappe's "OTP Secret Reset" email to the editor
		self.assertEqual(self.enqueue.call_args.kwargs["recipients"], editor)
