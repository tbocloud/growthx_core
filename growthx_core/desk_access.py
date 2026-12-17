"""Accounts whose only GrowthX role is Content Editor never get a Frappe
session: they work in the /content portal only, through Core's v1 API with GrowthX tokens (Arun, 17 Dec).
A System Manager is the exception (`_portal_only`): locking one out of desk would be worse. They keep desk,
with the role's two-factor, and sign in to the portal like any editor.
The Content Editor role keeps desk access and two-factor: its authenticator secret is the portal's too.

- `before_login` (hooks.py): Frappe's password sign-in (`/api/method/login`, the desk login page, a
  `cmd=login` post to any path, so also `/api/v2/method/login`) refuses them before the password or any
  code is checked, exactly as a wrong password: the same status, body, authentication log and
  LoginAttemptTracker counts, and no two-factor prompt, so it tells nothing about the password or a code.
- `on_login`: every other sign-in (Frappe's reset link, a login-by-email link, Frappe's social login, LDAP,
  an invitation, impersonation, `bench browse`) is refused before a session is made. It also refuses anyone
  whose sign-in names them by a look-alike of their address.
- `on_session_creation`: the backstop: a session made for them anyway is removed at once.
- `update_password`: Frappe's set-password page (a reset key) refuses them before anything changes.
- `send_login_link`: Frappe's "Login with email link" sends them none. For everyone else the link goes to
  the account's own address, not the one typed.
- `refuse_frappe_access` (`auth_hooks`, on every request): what they may hold already is refused too: a desk
  cookie from before a role change, an API key or an OAuth token. `end_sessions` ends those cookies' sessions
  when Core itself changes the role (admin.update_staff).

Core's portal sign-in (`auth.login` -> `auth.login_code` -> tokens) never makes a Frappe session and is
unaffected, as is everyone else's desk sign-in.
"""

import frappe
from frappe import _
from frappe.auth import MAX_PASSWORD_SIZE, get_login_attempt_tracker
from frappe.core.doctype.user.user import User
from frappe.core.doctype.user.user import update_password as frappe_update_password
from frappe.sessions import delete_session
from frappe.twofactor import get_cached_user_pass
from frappe.utils import cint, sha256_hash
from frappe.www.login import send_login_link as frappe_send_login_link

from growthx_core import accounts, tokens

PORTAL_ONLY = "This account works in the GrowthX content portal only and can't sign in here."


# How Frappe's own clients log out: by path, or by `cmd` (which Frappe runs first, whatever the path).
LOGOUT_METHODS = ("logout", "web_logout")
LOGOUT_PATHS = {
	"/logout",
	*(f"/api{version}/method/{name}" for version in ("", "/v1", "/v2") for name in LOGOUT_METHODS),
}


def editor_only(user: str | None) -> bool:
	"""`user` (or a typed variant of its name that the database matches) is a content-editor-only account."""
	if not user or user in frappe.STANDARD_USERS:
		return False
	name = frappe.db.get_value("User", user, "name")  # the stored name
	return bool(name) and _portal_only(name)


def _portal_only(user: str) -> bool:
	"""`tokens.content_editor_only`, but never a System Manager. One (cached) role lookup."""
	roles = set(frappe.get_roles(user))
	return tokens.CONTENT_EDITOR_ROLE in roles and not (roles & {*tokens.FULL_ROLES, "System Manager"})


def before_login(login_manager):
	"""Frappe's password sign-in (`LoginManager.login` runs this first). For a content editor it fails as
	`LoginManager.authenticate` fails a wrong password: `fail("Invalid login credentials")` with the
	account's name. Anything Frappe answers before it looks the account up is left to Frappe."""
	if cint(frappe.get_system_settings("disable_user_pass_login")):
		return  # Frappe refuses every password sign-in itself
	# The user and password as `login` and `authenticate` read them: a second step's cached pair first.
	usr, pwd = get_cached_user_pass()
	if not (usr and pwd):
		usr, pwd = frappe.form_dict.get("usr"), frappe.form_dict.get("pwd")
	if not (usr and pwd) or len(pwd) > MAX_PASSWORD_SIZE:
		return  # "Incomplete login details" or the size error, the same for every account
	found = User.find_by_credentials(usr, pwd, validate_password=False)
	if not found or not editor_only(found.name):
		return
	# Counted as `authenticate` counts a wrong password, for the address and the account, so the lock and its
	# message come at the same try. A right password counts too, and never starts the count again.
	trackers = [get_login_attempt_tracker(key) for key in (frappe.local.request_ip, found.name)]
	for tracker in trackers:
		tracker.add_failure_attempt()
	login_manager.fail("Invalid login credentials", user=found.name)


def on_login(login_manager):
	"""Every sign-in runs this before its session is made (`LoginManager.post_login`). Besides editors it
	refuses a user named by a look-alike of their address: Frappe's email link goes to the address typed, and
	the database finds the user by a look-alike too (accounts.user_by_email), so whoever owns that address
	would get the user's session with no password or second step."""
	user = login_manager.user
	if not accounts.same_email(frappe.db.get_value("User", user, "name") or user, user):
		frappe.throw(_("This sign-in link isn't valid."), frappe.PermissionError)
	if editor_only(user):
		frappe.throw(_(PORTAL_ONLY), frappe.PermissionError)


def on_session_creation(login_manager):
	"""The backstop, once a session exists (`LoginManager.make_session`): remove it and refuse."""
	user = frappe.session.user
	if not editor_only(user):
		return
	delete_session(frappe.session.sid, user=user, reason="Content editors sign in on the content portal")
	form_dict = frappe.local.form_dict  # set_user() clears it
	frappe.set_user("Guest")
	frappe.local.form_dict = form_dict
	login_manager.user = "Guest"
	frappe.throw(_(PORTAL_ONLY), frappe.PermissionError)


def refuse_frappe_access():
	"""`auth_hooks`, after `tokens.authenticate_request`: Frappe runs these for every request, a cookie
	session's included (`frappe.auth.validate_auth`). Only a GrowthX token on a v1 path signs a content editor
	in; anything else answers 401, which also makes the browser drop the cookie. Logging out still works.
	Costs one cached role lookup; none for a guest, Administrator or a GrowthX token."""
	user = frappe.session.user
	if not user or user in frappe.STANDARD_USERS or getattr(frappe.local, "gx_token", None):
		return
	if _portal_only(user) and not _logging_out():
		raise frappe.AuthenticationError


def _logging_out() -> bool:
	cmd = (frappe.local.form_dict or {}).get("cmd")
	return cmd in LOGOUT_METHODS if cmd else (frappe.request.path or "").rstrip("/") in LOGOUT_PATHS


def end_sessions(user: str) -> int:
	"""End the user's Frappe sessions if the account is editor-only (now). Returns how many. The caller
	commits; the cached copies go after that, so no request can read a session back from the database."""
	if not editor_only(user):
		return 0
	table = frappe.qb.DocType("Sessions")
	sids = frappe.qb.from_(table).select(table.sid).where(table.user == user).run(pluck=True)
	if sids:
		frappe.db.delete("Sessions", {"user": user})
		frappe.db.after_commit.add(lambda: [frappe.cache.hdel("session", sid) for sid in sids])
	return len(sids)


NO_ONE = "no-sign-in-link@example.invalid"  # no User can have it: .invalid is reserved


@frappe.whitelist(allow_guest=True, methods=["POST"])
def send_login_link(email: str):
	"""Frappe's "Login with email link" (`frappe.www.login.send_login_link`, sent here by hooks.py). Frappe finds
	the user by what was typed and emails the link there, and a look-alike finds them too (accounts.user_by_email):
	its owner would get a link into the account. The link goes to the account's stored address instead. An
	editor-only account gets none, nor one whose stored address isn't its name (Frappe has only the name to send
	to). Frappe's own function runs either way, so its limit and answer are the same for all."""
	user = frappe.db.get_value("User", email, ["name", "email"], as_dict=True)
	send = user and accounts.same_email(user.name, user.email) and not editor_only(user.name)
	return frappe_send_login_link(user.name if send else NO_ONE)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def update_password(
	new_password: str, logout_all_sessions: int = 0, key: str | None = None, old_password: str | None = None
):
	"""Frappe's set-password page (`frappe.core.doctype.user.user.update_password`, sent here by hooks.py)
	signs the user in once the password is set. A content editor's reset key is refused first, with
	nothing changed: 410 with a message, which the page shows like an expired link. The same key works on
	the portal's reset page (`auth.reset_password`), which signs no one in to desk."""
	if key and editor_only(frappe.db.get_value("User", {"reset_password_key": sha256_hash(key)}, "name")):
		frappe.local.response.http_status_code = 410
		return _(PORTAL_ONLY)
	return frappe_update_password(
		new_password, logout_all_sessions=logout_all_sessions, key=key, old_password=old_password
	)
