"""Accounts whose only GrowthX role is Content Editor (`tokens.content_editor_only`) never get a Frappe
session: they work in the /content portal only, through Core's v1 API with GrowthX tokens (Arun, 17 Dec).
The Content Editor role keeps desk access and two-factor: its authenticator secret is the portal's too.

- `before_login` (hooks.py): Frappe's password sign-in (`/api/method/login`, the desk login page, a
  `cmd=login` post to any path, so also `/api/v2/method/login`) refuses them before the password or any
  code is checked, exactly as a wrong password: the same status, body and authentication log, no
  LoginAttemptTracker count and no two-factor prompt, so it tells nothing about the password or a code.
- `on_login`: every other sign-in (Frappe's reset link, a login-by-email link, Frappe's social login, LDAP,
  an invitation, impersonation, `bench browse`) is refused before a session is made. It also refuses anyone
  whose sign-in names them by a look-alike of their address.
- `on_session_creation`: the backstop: a session made for them anyway is removed at once.
- `update_password`: Frappe's set-password page (a reset key) refuses them before anything changes.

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

from growthx_core import accounts, tokens

PORTAL_ONLY = "This account works in the GrowthX content portal only and can't sign in here."


def editor_only(user: str | None) -> bool:
	"""`user` (or a typed variant of its name that the database matches) is a content-editor-only account."""
	if not user or user in frappe.STANDARD_USERS:
		return False
	name = frappe.db.get_value("User", user, "name")  # the stored name
	return bool(name) and tokens.content_editor_only(name)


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
	# A locked address gets Frappe's lock message, as `authenticate` gives it with a wrong password.
	# Nothing is counted: no password was checked.
	get_login_attempt_tracker(frappe.local.request_ip)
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
