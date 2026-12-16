"""The second sign-in step for content editors (the /content portal): a code from their
authenticator app, the same secret as Core desk's two-factor login.

`auth.login` checks the password and calls `start`: it returns a ticket instead of tokens, and an
editor who has never used the app gets Frappe's setup email (the QR code comes by email only;
no response ever carries the secret, a provisioning URI or a QR link). `auth.login_code` then
calls `verify` with the ticket and the code.

A ticket lives 600 seconds and works once. Only its SHA-256 is kept, in the cache under
`gx_login_code:<hash>` (holding the user), with its tries counted under
`gx_login_code_attempts:<hash>`. A ticket checks at most five codes; the fifth wrong one ends it.

An account checks at most ten codes in 24 hours from its first try, across tickets, counted under
`gx_login_code_fails:<user>` (the User's name, never the typed email); a right code starts the
count again. At ten, `start` and `verify` answer 429 until the 24 hours end. The tenth wrong code
leaves one Error Log naming the user: someone who has the password may be guessing codes.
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
MAX_CODE_TRIES = 10
CODE_TRIES_SECONDS = 24 * 60 * 60
CODE = re.compile(r"[0-9]{6}")


def _key(ticket: str) -> str:
	return f"gx_login_code:{sha256_hash(ticket)}"


def _attempts_key(ticket: str) -> str:
	"""The ticket's try counter: a plain Redis integer, so INCR counts each try atomically."""
	return frappe.cache.make_key(f"gx_login_code_attempts:{sha256_hash(ticket)}")


def _tries_key(user: str) -> str:
	"""The account's code tries across tickets: a plain Redis integer, so INCR counts each try atomically."""
	return frappe.cache.make_key(f"gx_login_code_fails:{user}")


def _keep_window(key: str):
	"""A counter without an expiry (INCR just made it, or its expiry was never set) gets one: the
	window runs from the first try and must never last forever. Later tries don't move it."""
	if frappe.cache.ttl(key) < 0:
		frappe.cache.expire(key, CODE_TRIES_SECONDS)


def _tries_used(user: str) -> int:
	key = _tries_key(user)
	used = int(frappe.cache.get(key) or 0)
	if used:
		_keep_window(key)
	return used


def _count_try(user: str) -> int:
	key = _tries_key(user)
	tries = frappe.cache.incrby(key, 1)
	_keep_window(key)
	return tries


def _log(title: str, message: str):
	"""An Error Log with this title and message and nothing else, deferred so it survives the rollback
	after the error. Written directly, not with `frappe.log_error`: that one stores the request
	(`form_dict`, with the ticket and code; the email on `auth.login`) in the log's metadata and, with
	Sentry set up, sends Sentry the raw request body, password included."""
	frappe.get_doc({"doctype": "Error Log", "method": title, "error": message}).deferred_insert()


def _expired() -> ApiError:
	return ApiError(401, "code_expired", "Your sign-in timed out. Please log in again.")


def _too_many_tries(user: str) -> ApiError:
	wait = frappe.cache.ttl(_tries_key(user))
	return ApiError(
		429,
		"rate_limited",
		"Too many wrong codes for this account. Please try again tomorrow.",
		headers={"Retry-After": max(int(wait or 0), 1)},
	)


def start(user: str) -> dict:
	"""After the password: a ticket for `verify`. Sends the setup email if the user isn't enrolled."""
	if _tries_used(user) >= MAX_CODE_TRIES:
		raise _too_many_tries(user)  # before any ticket or setup email

	secret = twofactor.get_otpsecret_for_(user)  # creates (and commits) one if the user has none
	enrolled = bool(twofactor.get_default(user + "_otplogin"))
	if not enrolled:
		_send_setup_email(user, secret)

	ticket = secrets.token_urlsafe(32)  # only once the setup email has gone
	frappe.cache.set(_attempts_key(ticket), 0, ex=TICKET_SECONDS)
	frappe.cache.set_value(_key(ticket), {"user": user}, expires_in_sec=TICKET_SECONDS)
	return {
		"codeRequired": True,
		"ticket": ticket,
		"enrolled": enrolled,
		"expiresAt": iso(now_datetime() + timedelta(seconds=TICKET_SECONDS)),
	}


def _send_setup_email(user: str, secret: str):
	"""Frappe's authenticator setup email, with the link to the QR code. A failure leaves one Error Log,
	"GrowthX: editor setup email failed", whose message is only the exception's class name: no
	traceback (Frappe's frame here holds the secret's otpauth:// URI and the QR page link), and nothing
	from the request (`_log`)."""
	issuer = frappe.get_system_settings("otp_issuer_name")
	failure = None
	try:
		twofactor.process_2fa_for_email(user, int(pyotp.TOTP(secret).now()), secret, issuer, method="OTP App")
	except Exception as e:
		failure = type(e).__name__
	if failure:
		# Outside the except block, so the ApiError carries no exception context or frames.
		_log("GrowthX: editor setup email failed", failure)
		raise ApiError(
			503,
			"email_unavailable",
			"We couldn't send the setup email just now. Please try again in a few minutes.",
		)


def verify(ticket: str, code: str) -> str:
	"""The ticket's user, once `code` is right; the ticket is then used up and the user enrolled.
	A malformed code is `422 fields.code` and costs no try. Once the account has used its tries,
	`429` without checking the code, and the ticket ends."""
	if not isinstance(code, str) or not CODE.fullmatch(code):
		raise validation_error({"code": "Enter the 6-digit code from your authenticator app."})

	entry = frappe.cache.get_value(_key(ticket), expires=True, use_local_cache=False)
	if not entry:
		raise _expired()

	# Count the try before checking the code: however many requests arrive at once, a ticket checks
	# at most MAX_ATTEMPTS codes.
	attempts_key = _attempts_key(ticket)
	attempt = frappe.cache.incrby(attempts_key, 1)
	if frappe.cache.ttl(attempts_key) < 0:
		# The ticket ended since it was read, and INCR made a new counter: remove it.
		_forget(ticket)
		raise _expired()
	if attempt > MAX_ATTEMPTS:
		raise _expired()

	user = entry["user"]
	# The account's tries, across tickets, are counted the same way: before the check.
	tries = _count_try(user)
	if tries > MAX_CODE_TRIES:
		_forget(ticket)
		raise _too_many_tries(user)

	# valid_window=1: ±30 s of phone clock drift (desk allows none).
	if not pyotp.TOTP(twofactor.get_otpsecret_for_(user)).verify(code, valid_window=1):
		if tries == MAX_CODE_TRIES:
			# Once per window: only the try that made the count exactly the cap (INCR gives that
			# number to one request), and only when it was wrong. The user's name and nothing else.
			_log("Editor sign-in: too many wrong codes", user)
		if attempt == MAX_ATTEMPTS:
			_forget(ticket)
		raise ApiError(
			401, "invalid_code", "That code isn't right. Check your authenticator app and try again."
		)

	if not _claim(ticket):
		raise _expired()
	frappe.cache.delete(_tries_key(user))  # a right code: the count starts again

	if not twofactor.get_default(user + "_otplogin"):
		# As desk does after the first good code: the QR code was shown once.
		twofactor.set_default(user + "_otplogin", 1)
		twofactor.delete_qrimage(user)
	return user


def _claim(ticket: str) -> bool:
	"""Delete the ticket; False if it was already gone. Of two requests with the same ticket, only
	one deletes it."""
	raw_key = frappe.cache.make_key(_key(ticket))
	frappe.local.cache.pop(raw_key, None)
	claimed = bool(frappe.cache.delete(raw_key))
	frappe.cache.delete(_attempts_key(ticket))
	return claimed


def _forget(ticket: str):
	frappe.cache.delete_value(_key(ticket))
	frappe.cache.delete(_attempts_key(ticket))


@frappe.whitelist()
def reset_otp_secret(user: str):
	"""Desk's "Reset OTP Secret" (`frappe.twofactor.reset_otp_secret`, sent here by hooks.py), for a
	System Manager only. Frappe lets anyone reset their own secret, and a password-reset link signs
	in without two-factor, so the mailbox alone could remove an editor's authenticator: a lost phone
	is DevOps's to fix (spec §6.6)."""
	frappe.only_for("System Manager")
	return twofactor.reset_otp_secret(user)
