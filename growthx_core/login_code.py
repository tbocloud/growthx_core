"""The second sign-in step for content editors (the /content portal): a code from their
authenticator app, the same secret as Core desk's two-factor login.

`auth.login` checks the password and calls `start`: it returns a ticket instead of tokens, and an
editor who has never used the app gets Frappe's setup email (the QR code comes by email only;
no response ever carries the secret, a provisioning URI or a QR link). `auth.login_code` then
calls `verify` with the ticket and the code.

A ticket lives 600 seconds and works once. Only its SHA-256 is kept, in the cache under
`gx_login_code:<hash>`, holding {user, attempts}. Five wrong codes delete it.
"""

import re
import secrets
from datetime import timedelta

import frappe
import pyotp
from frappe import twofactor
from frappe.utils import now_datetime, sha256_hash

from growthx_core.api.v1._core import ApiError, iso, validation_error

TICKET_SECONDS = 600
MAX_ATTEMPTS = 5
CODE = re.compile(r"[0-9]{6}")


def _key(ticket: str) -> str:
	return f"gx_login_code:{sha256_hash(ticket)}"


def _expired() -> ApiError:
	return ApiError(401, "code_expired", "Your sign-in timed out. Please log in again.")


def start(user: str) -> dict:
	"""After the password: a ticket for `verify`. Sends the setup email if the user isn't enrolled."""
	secret = twofactor.get_otpsecret_for_(user)  # creates (and commits) one if the user has none
	enrolled = bool(twofactor.get_default(user + "_otplogin"))
	if not enrolled:
		issuer = frappe.get_system_settings("otp_issuer_name")
		token = int(pyotp.TOTP(secret).now())
		twofactor.process_2fa_for_email(user, token, secret, issuer, method="OTP App")

	ticket = secrets.token_urlsafe(32)
	frappe.cache.set_value(_key(ticket), {"user": user, "attempts": 0}, expires_in_sec=TICKET_SECONDS)
	return {
		"codeRequired": True,
		"ticket": ticket,
		"enrolled": enrolled,
		"expiresAt": iso(now_datetime() + timedelta(seconds=TICKET_SECONDS)),
	}


def verify(ticket: str, code: str) -> str:
	"""The ticket's user, once `code` is right; the ticket is then used up and the user enrolled.
	A malformed code is `422 fields.code` and costs no attempt."""
	if not isinstance(code, str) or not CODE.fullmatch(code):
		raise validation_error({"code": "Enter the 6-digit code from your authenticator app."})

	key = _key(ticket)
	entry = frappe.cache.get_value(key, expires=True, use_local_cache=False)
	if not entry:
		raise _expired()
	user = entry["user"]

	# valid_window=1: ±30 s of phone clock drift (desk allows none).
	if not pyotp.TOTP(twofactor.get_otpsecret_for_(user)).verify(code, valid_window=1):
		entry["attempts"] += 1
		if entry["attempts"] >= MAX_ATTEMPTS:
			frappe.cache.delete_value(key)
		else:
			_keep(key, entry)
		raise ApiError(
			401, "invalid_code", "That code isn't right. Check your authenticator app and try again."
		)

	if not _claim(key):
		raise _expired()

	if not twofactor.get_default(user + "_otplogin"):
		# As desk does after the first good code: the QR code was shown once.
		twofactor.set_default(user + "_otplogin", 1)
		twofactor.delete_qrimage(user)
	return user


def _claim(key: str) -> bool:
	"""Delete the ticket; False if it was already gone. Of two requests with the same ticket, only
	one deletes it."""
	raw_key = frappe.cache.make_key(key)
	frappe.local.cache.pop(raw_key, None)
	return bool(frappe.cache.delete(raw_key))


def _keep(key: str, entry: dict):
	"""Write the entry back with the ticket's remaining lifetime (none left: it's gone)."""
	remaining = frappe.cache.ttl(frappe.cache.make_key(key))
	if remaining and remaining > 0:
		frappe.cache.set_value(key, entry, expires_in_sec=remaining)
