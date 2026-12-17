"""Accounts whose only GrowthX role is Content Editor never get a Frappe session (growthx_core.desk_access):
they work in the /content portal only. Desk sign-in answers them exactly as a wrong password, without
checking the password or a code; every other way to a session refuses them; everyone else signs in as
before.

The sign-in tests send real requests to Frappe's app (`frappe.app.application`) from another thread with
its own database connection, as Frappe's own API tests do, so the users they use are committed and
removed afterwards (`_forget`). Responses are compared by status, body and cookie names: a cookie's value
(a session id) is never shown. Reset keys, second-step ids and codes live on the test case, not in a test's
local variables, which a failing test prints."""

import hashlib
import json
import threading
import time
import uuid
from typing import ClassVar
from unittest.mock import patch

import frappe
import frappe.twofactor
import pyotp
from frappe.auth import CookieManager, LoginManager
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime, set_request
from frappe.utils.password import check_password, update_password
from werkzeug.test import Client

from growthx_core import desk_access, tokens
from growthx_core.api.v1 import _core, auth
from growthx_core.api.v1 import admin as admin_api
from growthx_core.desk_access import end_sessions as end_editor_sessions
from growthx_core.tests.test_login_code import _call, remove_users

EDITOR_ROLE = "GrowthX Content Editor"
ADMIN_ROLE = "GrowthX Admin"
PASSWORD = "Long-Enough-Pass-91"
WRONG_PASSWORD = "Wrong-Pass-For-Desk-37"
NEW_PASSWORD = "Fresh-Strong-Pass-58#Kq"
PORTAL_ONLY = "This account works in the GrowthX content portal only and can't sign in here."
LOGIN_PATHS = (
	# (path, JSON body): the desk login page and scripts; a `cmd=login` post to any other path; the v2 API.
	# All ask for JSON: this bench has no built assets, so Frappe can't render its HTML error page.
	("/api/method/login", False),
	("/", False),
	("/api/v2/method/login", True),
)
EDITOR_ATTEMPTS = (
	"wrong password",
	"right password",
	"right password and code",
	"right password, wrong code",
	"accented email, right password",
)


def _desk(
	path="/api/method/login", ip="198.51.100.1", as_json=False, method="POST", send_headers=None, **fields
):
	"""One request to Frappe's app as a browser or client sends it. Returns (status, body, cookies): the
	cookies as sorted (name, value) pairs where any value but "" or "Guest" (a session id) is "set"."""
	out = {}
	headers = {
		"Accept": "application/json",
		"X-Frappe-Site-Name": frappe.local.site,
		"X-Forwarded-For": ip,
		**(send_headers or {}),
	}
	if as_json:
		data = {"json": fields}
	elif method == "GET":
		data = {"query_string": fields}
	else:
		data = {"data": fields}

	def run():
		from frappe.app import application

		# buffered: the app's close (frappe.destroy) runs here, in this thread's own context
		client = Client(application, use_cookies=False)  # a Cookie header is sent as given
		response = client.open(path, method=method, headers=headers, buffered=True, **data)
		cookies = []
		for header in response.headers.getlist("Set-Cookie"):
			name, _, rest = header.partition("=")
			value = rest.split(";", 1)[0]
			cookies.append((name, value if value in ("", "Guest") else "set"))
		out["response"] = (response.status_code, response.get_data(as_text=True), sorted(cookies))

	thread = threading.Thread(target=run)
	thread.start()
	thread.join()
	frappe.db.commit()  # a new snapshot: see what the request committed
	return out["response"]


def _without_exc_id(response):
	"""The response with the random id Frappe gives each thrown message (`__frappe_exc_id`) taken out:
	two requests never share it, whoever sends them."""
	status, body, cookies = response
	data = json.loads(body)
	if "_server_messages" in data:
		messages = [json.loads(m) for m in json.loads(data["_server_messages"])]
		for message in messages:
			message.pop("__frappe_exc_id", None)
		data["_server_messages"] = messages
	return status, data, cookies


def _fresh_ip() -> str:
	n = uuid.uuid4().int
	return f"198.51.{100 + n % 3}.{n % 250 + 1}"


def _tracker(key: str):
	return frappe.cache.hget("login_failed_count", key), frappe.cache.hget("login_failed_time", key)


def _session_ids(user: str) -> list[str]:
	frappe.db.commit()
	table = frappe.qb.DocType("Sessions")
	return frappe.qb.from_(table).select(table.sid).where(table.user == user).run(pluck=True)


def _sessions(user: str) -> int:
	"""How many sessions the user has (their ids are never shown)."""
	return len(_session_ids(user))


def _code(user: str) -> str:
	return pyotp.TOTP(frappe.twofactor.get_otpsecret_for_(user)).now()


def _wrong_code(user: str) -> str:
	totp = pyotp.TOTP(frappe.twofactor.get_otpsecret_for_(user))
	now = time.time()
	valid = {totp.at(now + drift) for drift in (-30, 0, 30)}
	return next(c for c in (f"{d}" * 6 for d in range(10)) if c not in valid)


def _variant(email: str) -> str:
	"""The address with an accented letter: the same User under the database's collation."""
	return email.replace(".com", ".c\u00f3m")


class DeskAccessTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The first request in a process runs as Administrator until its session is set (frappe.init ->
		# get_installed_apps -> connect), so a sign-in that fails there carries a traceback. Spend it here.
		_desk(ip=_fresh_ip(), usr="gx-desk-warm-up@example.com", pwd=WRONG_PASSWORD)
		frappe.db.delete("Activity Log", {"user": "gx-desk-warm-up@example.com"})
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		self.started = now_datetime()
		self.ips = []
		self._sids = {}
		self.oauth_clients = []
		self.names = []  # users and typed names whose sessions, logs and counters go at the end
		self.addCleanup(self._forget)

	def _ip(self) -> str:
		ip = _fresh_ip()
		self.ips.append(ip)
		return ip

	def _user(self, *roles, domain="example.com") -> str:
		email = f"gx-desk-{uuid.uuid4().hex[:8]}@{domain}"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Desk", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		user.add_roles(*roles)
		update_password(email, PASSWORD)
		# The authenticator is set up already, so desk's two-factor step never emails a QR code.
		frappe.twofactor.set_default(email + "_otplogin", 1)
		frappe.db.commit()
		self.names.append(email)
		return email

	def _forget_tries(self, *keys):
		for key in keys:
			frappe.cache.hdel("login_failed_count", key)
			frappe.cache.hdel("login_failed_time", key)

	def _forget(self):
		frappe.set_user("Administrator")
		frappe.local.request = None
		frappe.db.rollback()
		for name in self.names:
			for sid in _session_ids(name):
				frappe.cache.hdel("session", sid)
			frappe.db.delete("Sessions", {"user": name})
			frappe.db.delete("Activity Log", {"user": name})
			frappe.db.delete("GX Auth Token", {"user": name})
		for client in self.oauth_clients:
			frappe.db.delete("OAuth Bearer Token", {"client": client})
			frappe.delete_doc("OAuth Client", client, force=True, ignore_permissions=True)
		self._forget_tries(*self.names, *self.ips)
		frappe.db.delete("Error Log", {"creation": (">=", self.started)})
		remove_users([n for n in self.names if frappe.db.exists("User", n)])

	def _session(self, user: str):
		"""A desk session as Frappe stores one (Session.insert_session_record); its id is kept on the test."""
		sid = frappe.generate_hash()
		now = frappe.utils.now()
		data = frappe._dict(
			{"user": user, "sid": sid, "data": frappe._dict({"user": user, "last_updated": now})}
		)
		table = frappe.qb.DocType("Sessions")
		(
			frappe.qb.into(table)
			.columns(table.sessiondata, table.user, table.lastupdate, table.sid, table.status)
			.insert((frappe.as_json(data["data"]), user, now, sid, "Active"))
		).run()
		frappe.cache.hset("session", sid, data)
		self._sids[user] = sid
		frappe.db.commit()


class TestEditorDeskLogin(DeskAccessTestCase):
	def setUp(self):
		super().setUp()
		self.editor = self._user(EDITOR_ROLE)
		self.admin = self._user(ADMIN_ROLE)
		self.unknown = f"gx-desk-nobody-{uuid.uuid4().hex[:8]}@example.com"
		self.names.append(self.unknown)

	def _otp_step(self, user: str) -> str:
		"""A second-step id as desk's first step leaves it (frappe.twofactor.cache_2fa_data)."""
		tmp_id = uuid.uuid4().hex[:8]
		secret = frappe.twofactor.get_otpsecret_for_(user)
		for suffix, value in (("_usr", user), ("_pwd", PASSWORD), ("_otp_secret", secret)):
			frappe.cache.set(tmp_id + suffix, value, ex=180)
			self.addCleanup(frappe.cache.delete, tmp_id + suffix)
		return tmp_id

	def _editor_fields(self, attempt: str) -> dict:
		right = {"usr": self.editor, "pwd": PASSWORD}
		return {
			"wrong password": lambda: {"usr": self.editor, "pwd": WRONG_PASSWORD},
			"right password": lambda: right,
			"right password and code": lambda: {
				**right,
				"tmp_id": self._otp_step(self.editor),
				"otp": _code(self.editor),
			},
			"right password, wrong code": lambda: {
				**right,
				"tmp_id": self._otp_step(self.editor),
				"otp": _wrong_code(self.editor),
			},
			"accented email, right password": lambda: {"usr": _variant(self.editor), "pwd": PASSWORD},
		}[attempt]()

	def test_editor_gets_exactly_a_wrong_password(self):
		for path, as_json in LOGIN_PATHS:
			with self.subTest(path=path):
				ask = {
					"path": path,
					"as_json": as_json,
					**({"cmd": "login"} if path != "/api/method/login" else {}),
				}
				baseline_ip = self._ip()
				unknown = _desk(ip=baseline_ip, **ask, usr=self.unknown, pwd=WRONG_PASSWORD)
				wrong = _desk(ip=baseline_ip, **ask, usr=self.admin, pwd=WRONG_PASSWORD)
				self.assertEqual(unknown, wrong)  # Frappe itself: an unknown email = a wrong password
				self.assertEqual(wrong[0], 401)

				editor_ip = self._ip()
				with patch("frappe.core.doctype.user.user.check_password", wraps=check_password) as checked:
					for attempt in EDITOR_ATTEMPTS:
						self.assertEqual(
							_desk(ip=editor_ip, **ask, **self._editor_fields(attempt)), wrong, attempt
						)
				self.assertEqual(checked.call_count, 0, "the password was checked")
				# Each counts as a wrong password does, for the address and for the account, right or wrong.
				tries = len(EDITOR_ATTEMPTS)
				self.assertEqual((_tracker(editor_ip)[0], _tracker(self.editor)[0]), (tries, tries))
				self.assertEqual(_sessions(self.editor), 0)
				self._forget_tries(self.editor)

	def _tries(self, ip_of, count: int, *attempts: dict) -> list:
		"""The answers to `count` sign-ins, from the address `ip_of(n)`, taking `attempts` in turn."""
		return [_without_exc_id(_desk(ip=ip_of(n), **attempts[n % len(attempts)])) for n in range(count)]

	def test_the_lock_comes_at_the_same_try_as_for_anyone(self):
		limit = frappe.get_system_settings("allow_consecutive_login_attempts")
		editor = ({"usr": self.editor, "pwd": WRONG_PASSWORD}, {"usr": self.editor, "pwd": PASSWORD})
		with self.subTest("one address: an unknown email"):
			ips = [self._ip(), self._ip()]
			unknown = self._tries(lambda n: ips[0], limit + 3, {"usr": self.unknown, "pwd": WRONG_PASSWORD})
			self.assertEqual(self._tries(lambda n: ips[1], limit + 3, *editor), unknown)
			self.assertEqual(unknown[0][0], 401)
			self.assertIn("locked", json.dumps(unknown[-1][1]))
		self._forget_tries(self.editor)
		with self.subTest("a new address each time: a real account"):
			wrong = self._tries(lambda n: self._ip(), limit + 3, {"usr": self.admin, "pwd": WRONG_PASSWORD})
			self.assertEqual(self._tries(lambda n: self._ip(), limit + 3, *editor), wrong)
			self.assertIn("locked", json.dumps(wrong[-1][1]))

	def test_a_locked_address_gets_the_lock_message_for_editors_too(self):
		ip = self._ip()
		frappe.cache.hset("login_failed_count", ip, 99)
		frappe.cache.hset("login_failed_time", ip, now_datetime())
		wrong = _without_exc_id(_desk(ip=ip, usr=self.admin, pwd=WRONG_PASSWORD))
		self.assertIn("locked", json.dumps(wrong[1]))
		self.assertEqual(_without_exc_id(_desk(ip=ip, usr=self.editor, pwd=PASSWORD)), wrong)
		self.assertEqual(_sessions(self.editor), 0)


class TestOthersSignInToDesk(DeskAccessTestCase):
	def _logged_in(self, response, label):
		status, body, cookies = response
		self.assertEqual(status, 200, label)
		self.assertIn(json.loads(body).get("message"), ("Logged In", "No App"), label)
		self.assertIn(("sid", "set"), cookies, label)

	def test_admin_without_two_factor(self):
		admin = self._user(ADMIN_ROLE)
		self._logged_in(_desk(ip=self._ip(), usr=admin, pwd=PASSWORD), "admin")
		self.assertEqual(_sessions(admin), 1)

	def _first_step(self, user: str, ip: str) -> tuple[int, list]:
		"""Desk's first step: the status and the body's keys; its second-step id is kept on the test."""
		status, body, _ = _desk(ip=ip, usr=user, pwd=PASSWORD)
		step = json.loads(body)
		self._tmp_id = step.get("tmp_id")
		return status, sorted(step)

	def test_admin_who_also_edits_signs_in_with_two_factor(self):
		self._signs_in_with_two_factor(ADMIN_ROLE, EDITOR_ROLE)

	def test_a_system_manager_who_edits_keeps_desk(self):
		# Locking a system manager out of desk is worse than the gap. The portal still asks for a code.
		user = self._signs_in_with_two_factor("System Manager", EDITOR_ROLE)
		self.assertEqual(end_editor_sessions(user), 0)
		self._headers = {"Cookie": f"sid={_session_ids(user)[0]}"}
		path = "/api/method/frappe.auth.get_logged_user"
		self.assertEqual(_desk(path, ip=self._ip(), method="GET", send_headers=self._headers)[0], 200)
		frappe.set_user("Guest")
		status, body = _call(auth.login, email=user, password=PASSWORD)
		self.assertEqual((status, body.get("codeRequired")), (202, True), sorted(body))

	def _signs_in_with_two_factor(self, *roles) -> str:
		"""A user with these roles (the editor role brings desk two-factor) signs in to desk in two steps."""
		admin = self._user(*roles)
		ip = self._ip()
		status, keys = self._first_step(admin, ip)
		self.assertEqual(status, 200)
		self.assertIn("verification", keys)
		self.assertIn("tmp_id", keys)
		self.assertEqual(_sessions(admin), 0)
		self._logged_in(
			_desk(ip=ip, usr=admin, pwd=PASSWORD, tmp_id=self._tmp_id, otp=_code(admin)), "second step"
		)
		self.assertEqual(_sessions(admin), 1)
		return admin


class TestOtherWaysToASession(DeskAccessTestCase):
	def setUp(self):
		super().setUp()
		self.editor = self._user(EDITOR_ROLE)

	def _reset_key(self, user: str):
		self._key = frappe.generate_hash()
		frappe.db.set_value(
			"User",
			user,
			{
				"reset_password_key": hashlib.sha256(self._key.encode()).hexdigest(),
				"last_reset_password_key_generated_on": now_datetime(),
			},
		)
		frappe.db.commit()

	def _update_password(self):
		"""Frappe's set-password page (/update-password) sends this."""
		return _desk(
			"/api/method/frappe.core.doctype.user.user.update_password",
			ip=self._ip(),
			key=self._key,
			new_password=NEW_PASSWORD,
		)

	def test_reset_link_on_core_gives_an_editor_no_session(self):
		self._reset_key(self.editor)
		status, body, cookies = self._update_password()
		self.assertEqual((status, json.loads(body).get("message")), (410, PORTAL_ONLY))
		self.assertNotIn(("sid", "set"), cookies)
		self.assertEqual(_sessions(self.editor), 0)
		check_password(self.editor, PASSWORD)  # nothing changed

		# The portal's own reset (auth.reset_password) takes the same key and signs no one in to desk.
		frappe.set_user("Guest")
		status, result = _call(auth.reset_password, key=self._key, newPassword=NEW_PASSWORD)
		self.assertEqual((status, result), (200, {"ok": True}))
		frappe.db.commit()
		check_password(self.editor, NEW_PASSWORD)
		self.assertEqual(_sessions(self.editor), 0)

	def test_reset_link_on_core_still_signs_others_in(self):
		admin = self._user(ADMIN_ROLE)
		self._reset_key(admin)
		status, _, cookies = self._update_password()
		self.assertEqual(status, 200)
		self.assertIn(("sid", "set"), cookies)
		self.assertEqual(_sessions(admin), 1)

	def test_email_link_gives_an_editor_no_session(self):
		# System Settings "Login with email link": the link's key names the user.
		ip = self._ip()
		self._key = frappe.generate_hash()
		frappe.cache.set_value(f"one_time_login_key:{self._key}", self.editor, expires_in_sec=600)
		self.addCleanup(frappe.cache.delete_value, f"one_time_login_key:{self._key}")
		self.addCleanup(frappe.cache.delete_keys, f"rl:frappe.www.login.login_via_key:{ip}")
		status, _, cookies = _desk(
			"/api/method/frappe.www.login.login_via_key", ip=ip, method="GET", key=self._key
		)
		self.assertEqual(status, 403)
		self.assertNotIn(("sid", "set"), cookies)
		self.assertEqual(_sessions(self.editor), 0)

	def _email_link(self, typed: str):
		"""Open the sign-in link Frappe emails for the address `typed` (it keeps that spelling)."""
		ip = self._ip()
		self._key = frappe.generate_hash()
		frappe.cache.set_value(f"one_time_login_key:{self._key}", typed, expires_in_sec=600)
		self.addCleanup(frappe.cache.delete_value, f"one_time_login_key:{self._key}")
		self.addCleanup(frappe.cache.delete_keys, f"rl:frappe.www.login.login_via_key:{ip}")
		return _desk("/api/method/frappe.www.login.login_via_key", ip=ip, method="GET", key=self._key)

	def test_a_lookalike_address_never_opens_the_real_accounts_desk(self):
		# Frappe emails the link to the address typed. A look-alike finds the user in the database, so its
		# owner would get a desk session as that user, with no password or second step.
		admin = self._user(ADMIN_ROLE, domain="mail.example.com")
		for typed in (admin.replace("@mail", "@ma\u0130l"), admin.replace(".example", ".ex\u00e1mple")):
			status, _, cookies = self._email_link(typed)
			self.assertEqual(status, 403)
			self.assertNotIn(("sid", "set"), cookies)
			self.assertEqual(_sessions(admin), 0)
		self._email_link(admin.upper())  # the same address in another letter case
		self.assertEqual(_sessions(admin), 1)

	def _ask_for_link(self, typed: str, ip: str | None = None):
		"""Ask Frappe for a sign-in link as its login page does. Returns (the answer, who it was emailed to,
		the user the link signs in)."""
		ip = ip or self._ip()
		self.addCleanup(frappe.cache.delete_keys, f"rl:frappe.www.login.send_login_link:{ip}")
		with patch.object(frappe, "sendmail") as sendmail:
			answer = _desk("/api/method/frappe.www.login.send_login_link", ip=ip, email=typed)
		sent = [call.kwargs for call in sendmail.call_args_list]
		users = []
		for mail in sent:
			cache_key = "one_time_login_key:" + mail["args"]["link"].split("key=")[1]
			users.append(frappe.cache.get_value(cache_key))
			frappe.cache.delete_value(cache_key)
		return answer, [mail["recipients"] for mail in sent], users

	def test_a_sign_in_link_goes_only_to_the_accounts_own_address(self):
		admin = self._user(ADMIN_ROLE, domain="mail.example.com")
		answer, to, users = self._ask_for_link(admin)
		self.assertEqual((answer[0], to, users), (200, [admin], [admin]))
		for typed in (
			admin.replace("@mail", "@ma\u0130l"),
			admin.replace(".example", ".ex\u00e1mple"),
			admin.upper(),
		):
			self.assertEqual(self._ask_for_link(typed), (answer, [admin], [admin]), typed)

		# No link, and the same answer: nobody's address, an editor, an account whose email was changed.
		moved = self._user(ADMIN_ROLE)
		frappe.db.set_value("User", moved, "email", "gx-desk-moved@example.com")
		frappe.db.commit()
		for typed in ("gx-desk-nobody@example.com", self.editor, moved, "Administrator"):
			self.assertEqual(self._ask_for_link(typed), (answer, [], []), typed)

	def test_asking_for_a_link_keeps_frappes_limit_and_methods(self):
		path = "/api/method/frappe.www.login.send_login_link"
		for typed in (self._user(ADMIN_ROLE), self.editor):
			ip = self._ip()
			limit = frappe.get_system_settings("rate_limit_email_link_login") or 5
			statuses = [self._ask_for_link(typed, ip)[0][0] for _ in range(limit + 1)]
			self.assertEqual(statuses, [200] * limit + [429])
			self.assertEqual(_desk(path, ip=self._ip(), method="GET", email=typed)[0], 403)  # POST only

	def _manager(self) -> LoginManager:
		"""A request's login manager, in this process (as a Guest)."""
		set_request(path="/")
		frappe.local.form_dict = frappe._dict()
		frappe.local.cookie_manager = CookieManager()
		return LoginManager()

	def test_any_other_sign_in_refuses_an_editor_before_a_session(self):
		# login_as: a reset link, an email link, Frappe's social login, an invitation, impersonation
		# Before: on_session_creation alone would also leave none, but only after making and committing one.
		manager = self._manager()
		with patch.object(LoginManager, "make_session") as make_session:
			with self.assertRaises(frappe.PermissionError):
				manager.login_as(self.editor)
		self.assertEqual(make_session.call_count, 0)
		self.assertEqual(_sessions(self.editor), 0)
		self.assertEqual(frappe.db.count("Activity Log", {"user": self.editor}), 0)  # no "logged in"

		admin = self._user(ADMIN_ROLE)
		self._manager().login_as(admin)
		self.assertEqual(_sessions(admin), 1)

	def test_a_session_made_for_an_editor_anyway_is_removed(self):
		manager = self._manager()
		manager.user = self.editor
		manager.get_user_info()
		with self.assertRaises(frappe.PermissionError):
			manager.make_session()
		self.assertFalse(
			frappe.cache.hget("session", frappe.local.session_obj.sid) is not None,
			"the cached session remains",
		)
		self.assertEqual(frappe.session.user, "Guest")
		self.assertEqual(_sessions(self.editor), 0)


class TestEndEditorDeskSessions(DeskAccessTestCase):
	"""The patch: desk sessions an editor-only account opened before this change end at the migrate."""

	def test_existing_editor_desk_sessions_end(self):
		from growthx_core.patches.v1 import end_editor_desk_sessions

		editor = self._user(EDITOR_ROLE)
		admin = self._user(ADMIN_ROLE, EDITOR_ROLE)
		self._session(editor)
		self._session(admin)
		end_editor_desk_sessions.execute()
		self.assertEqual(_sessions(editor), 0)
		self.assertFalse(
			frappe.cache.hget("session", self._sids[editor]) is not None, "cached session remains"
		)
		self.assertEqual(_sessions(admin), 1)


class TestEditorCredentialsOnFrappesApi(DeskAccessTestCase):
	"""What an editor-only account may already hold (a GrowthX token, a desk cookie, an API key, an OAuth
	token) doesn't open Frappe's own API."""

	V1_ME = "/api/method/growthx_core.api.v1.auth.me"
	GET_LIST: ClassVar[dict] = {"cmd": "frappe.client.get_list", "doctype": "GX Website Post"}

	def _token(self, user: str) -> dict:
		"""The header of a GrowthX token for `user`; `_forget` deletes its record."""
		pair = tokens.issue(user)
		frappe.db.commit()
		return {"Authorization": f"Bearer {pair['accessToken']}"}

	def test_a_token_never_runs_frappes_methods_through_cmd(self):
		self._headers = self._token(self._user(EDITOR_ROLE))
		for how in ({"method": "GET"}, {}, {"as_json": True}):
			status, body, _ = _desk(
				self.V1_ME, ip=self._ip(), send_headers=self._headers, **how, **self.GET_LIST
			)
			self.assertEqual(status, 401, (how, body))
		status, body, _ = _desk(self.V1_ME, ip=self._ip(), method="GET", send_headers=self._headers)
		self.assertEqual((status, json.loads(body)["role"]), (200, "content_editor"))
		self._headers = self._token(self._user(ADMIN_ROLE))  # unchanged for everyone else
		status, _, _ = _desk(
			self.V1_ME, ip=self._ip(), method="GET", send_headers=self._headers, **self.GET_LIST
		)
		self.assertEqual(status, 200)

	def _cookie(self, user: str) -> dict:
		"""The cookie of a desk session `user` opened earlier, e.g. while they were also an admin."""
		self._session(user)
		return {"Cookie": f"sid={self._sids[user]}"}

	def _api_key(self, user: str) -> dict:
		doc = frappe.get_doc("User", user)
		doc.api_key, doc.api_secret = frappe.generate_hash(length=15), frappe.generate_hash(length=15)
		secret = doc.api_secret
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		return {"Authorization": f"token {doc.api_key}:{secret}"}

	def _oauth(self, user: str) -> dict:
		client = frappe.get_doc(
			{
				"doctype": "OAuth Client",
				"app_name": f"gx-desk {uuid.uuid4().hex[:8]}",
				"scopes": "all openid",
				"redirect_uris": "https://example.com/cb",
				"default_redirect_uri": "https://example.com/cb",
				"grant_type": "Authorization Code",
				"response_type": "Code",
			}
		).insert(ignore_permissions=True)
		token = frappe.generate_hash(length=30)
		frappe.get_doc(
			{
				"doctype": "OAuth Bearer Token",
				"client": client.name,
				"user": user,
				"scopes": "all openid",
				"access_token": token,
				"refresh_token": frappe.generate_hash(length=30),
				"expiration_time": frappe.utils.add_to_date(None, hours=1),
				"expires_in": 3600,
				"status": "Active",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.oauth_clients.append(client.name)
		return {"Authorization": f"Bearer {token}"}

	def _who(self, **kwargs):
		"""(status, the user Frappe says is signed in, or None)."""
		status, body, cookies = _desk(
			"/api/method/frappe.auth.get_logged_user",
			ip=self._ip(),
			method="GET",
			send_headers=self._headers,
			**kwargs,
		)
		self._cookies = cookies
		return status, json.loads(body).get("message")

	def test_credentials_an_editor_already_has_are_refused(self):
		for make in (self._cookie, self._api_key, self._oauth):
			with self.subTest(credential=make.__name__):
				admin = self._user(ADMIN_ROLE)  # first: the credential itself works
				self._headers = make(admin)
				self.assertEqual(self._who(), (200, admin))
				self._headers = make(self._user(EDITOR_ROLE))
				self.assertEqual(self._who(), (401, None))
				# nor on a GrowthX API path: only a GrowthX token counts there
				self.assertEqual(
					_desk(self.V1_ME, ip=self._ip(), method="GET", send_headers=self._headers)[0], 401
				)

	def test_a_role_change_in_desk_ends_the_old_cookie(self):
		user = self._user(ADMIN_ROLE, EDITOR_ROLE)
		self._headers = self._cookie(user)
		self.assertEqual(self._who(), (200, user))
		frappe.get_doc("User", user).remove_roles(ADMIN_ROLE)
		frappe.db.commit()
		self.assertEqual(self._who(), (401, None))
		self.assertIn(("sid", ""), self._cookies)  # the browser drops it, so its next request is a guest's

	def test_an_old_cookie_can_still_log_out(self):
		editor = self._user(EDITOR_ROLE)
		for path, fields in (
			("/api/method/logout", {}),
			("/api/v2/method/logout", {}),
			("/", {"cmd": "logout"}),
		):
			with self.subTest(path=path):
				self._headers = self._cookie(editor)
				# logout's path doesn't open anything else: Frappe runs `cmd` first
				status = _desk(path, ip=self._ip(), send_headers=self._headers, **self.GET_LIST)[0]
				self.assertEqual(status, 401)
				self.assertEqual(_desk(path, ip=self._ip(), send_headers=self._headers, **fields)[0], 200)
				self.assertEqual(_sessions(editor), 0)

	def test_the_check_is_one_role_lookup_and_none_for_guest_or_administrator(self):
		admin, editor = self._user(ADMIN_ROLE), self._user(EDITOR_ROLE)
		frappe.local.request = None
		with patch.object(frappe, "get_roles", wraps=frappe.get_roles) as get_roles:
			for user, lookups in (("Guest", 0), ("Administrator", 0), (admin, 1)):
				frappe.set_user(user)
				get_roles.reset_mock()
				desk_access.refuse_frappe_access()
				self.assertEqual(get_roles.call_count, lookups, user)
			frappe.get_roles(admin)  # cached from here on: no database query at all
			with self.assertQueryCount(0):
				desk_access.refuse_frappe_access()
			frappe.set_user(editor)
			frappe.local.gx_token = "test-token"
			get_roles.reset_mock()
			desk_access.refuse_frappe_access()  # signed in by a GrowthX token: nothing to look up
			self.assertEqual(get_roles.call_count, 0)
		frappe.local.gx_token = None


class TestStaffChangesEndDeskSessions(DeskAccessTestCase):
	def _update(self, user: str, **change):
		frappe.set_user(self.boss)
		with (
			patch.object(_core, "_require_auth"),
			patch.object(_core, "_idempotency_key", return_value=None),
		):
			status, _ = _call(admin_api.update_staff, id=user, **change)
		self.assertEqual(status, 200)

	def test_becoming_editor_only_ends_desk_sessions(self):
		self.boss = self._user(ADMIN_ROLE)
		demoted, customer = self._user(ADMIN_ROLE), self._user(ADMIN_ROLE, "GrowthX Customer")
		for user in (demoted, customer):
			self._session(user)
			self._update(user, role="content_editor")
		self.assertEqual(_sessions(demoted), 0)
		self.assertFalse(
			frappe.cache.hget("session", self._sids[demoted]) is not None, "cached session remains"
		)
		self.assertEqual(_sessions(customer), 1)  # a customer too: not editor-only

	def test_disabling_an_editor_ends_desk_sessions(self):
		self.boss = self._user(ADMIN_ROLE)
		editor = self._user(EDITOR_ROLE)
		self._session(editor)
		self._update(editor, enabled=False)
		self.assertEqual(_sessions(editor), 0)


class TestDeskAccessNames(IntegrationTestCase):
	def test_frappes_originals_have_no_second_name_here(self):
		"""Frappe serves any whitelisted function by its dotted path, so an original imported by name could be
		called as growthx_core.desk_access.<name>, round its override."""
		borrowed = [
			name
			for name, value in vars(desk_access).items()
			if callable(value) and value in frappe.whitelisted and value.__module__ != desk_access.__name__
		]
		self.assertEqual(borrowed, [])
