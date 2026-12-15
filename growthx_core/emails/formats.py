"""How emails write dates, times, the reader's name and the reset-link lifetime (email redesign spec: 6.6
items 5 and 16, layout point 5)."""

from datetime import date, datetime

import frappe
from frappe.utils import cint, getdate


def day(value: date | datetime | str) -> str:
	"""26 Dec 2026: the day without a leading zero, the short month, the year."""
	value = getdate(value)
	return f"{value.day} {value:%b %Y}"


def time_label(value: datetime) -> str:
	"""3:30 pm IST: a 12-hour clock without a leading zero, lowercase am/pm, then the zone's abbreviation, or
	GMT+4 where the zone has none (Asia/Dubai); never a zone name such as Asia/Kolkata. `value` must carry its
	time zone."""
	if value.utcoffset() is None:
		raise ValueError("time_label needs a datetime with a time zone")
	hour = value.hour % 12 or 12
	return f"{hour}:{value.minute:02d} {'am' if value.hour < 12 else 'pm'} {_zone(value)}"


def _zone(value: datetime) -> str:
	name = value.tzname()
	if name and name.isalpha():  # IST, GMT, UTC
		return name
	minutes = int(value.utcoffset().total_seconds() // 60)  # zoneinfo calls Dubai "+04"
	if not minutes:
		return "GMT"
	hours, rest = divmod(abs(minutes), 60)
	return f"GMT{'+' if minutes > 0 else '-'}{hours}" + (f":{rest:02d}" if rest else "")


def greeting_name(email: str | None, fallback: str | None) -> str | None:
	"""Who "Hello {name}," greets: the User's full name when it is set and isn't the email address itself;
	otherwise `fallback` (e.g. the account name). None when there is neither: the email then has no greeting."""
	full_name = (frappe.db.get_value("User", email, "full_name") or "").strip() if email else ""
	if full_name and full_name.lower() != email.strip().lower():
		return full_name
	return (fallback or "").strip() or None


def link_seconds() -> int:
	"""How many seconds a reset or set-password link works (copy deck F-LINK-LIFE), as auth.reset_password
	checks it: System Settings reset_password_link_expiry_duration, or 24 hours when that is 0."""
	return cint(frappe.get_system_settings("reset_password_link_expiry_duration")) or 24 * 3600


def link_lifetime() -> str:
	"""link_seconds as an email writes it: whole hours when the seconds divide by 3600 (1 hour, 24 hours),
	else whole minutes (1 minute, 20 minutes)."""
	seconds = link_seconds()
	if seconds % 3600 == 0:
		hours = seconds // 3600
		return "1 hour" if hours == 1 else f"{hours} hours"
	minutes = max(1, seconds // 60)
	return "1 minute" if minutes == 1 else f"{minutes} minutes"
