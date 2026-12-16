"""Core's appointment emails ("talk to an expert"), in the copy deck's words
(docs/superpowers/plans/2026-12-15-email-copy.md): booked, rescheduled, cancelled, a new expert and the two
reminders. One builder per catalogue id returns the layout.Email; the sender (api/v1/appointments.py _notify)
gathers the values and sends it with layout.send to the visitor, the expert in cc, replies to the support inbox.

Appointments are GrowthX only (copy deck F-SCOPE): the senders always pass "growthx" and the gallery samples are
GrowthX only. A builder takes the email's own values, already written as the deck writes them: the visitor's
name, {when} (when_label), {expert} (the expert's User full name, None for "one of our experts"; never the
email address the expert is stored as), the meeting link (None when there is none: nothing adds one after the
booking). Only the booking email has the manage link: Core keeps only a hash of its token, so the later emails
point to the booking email instead (S-APPT-CHANGE).
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from growthx_core import brands
from growthx_core.api.v1._core import web_url
from growthx_core.emails import formats
from growthx_core.emails.billing import _link
from growthx_core.emails.gallery import sample
from growthx_core.emails.layout import Button, Email

CHANGE = "To change or cancel the call, use the link in your booking email."  # S-APPT-CHANGE
NO_EXPERT = "one of our experts"  # {expert} in text when the call has no named expert


def when_label(start: datetime) -> str:
	"""{when}: Monday 21 Dec 2026, 3:30 pm IST. `start` must carry its time zone (formats.time_label)."""
	return f"{start:%A} {formats.day(start)}, {formats.time_label(start)}"


def _no_link(brand: str, line: str, meeting_url: str | None) -> str:
	"""`line`, after S-APPT-NOLINK when the call has no video-call link."""
	if meeting_url:
		return line
	return (
		"This call doesn't have a video-call link yet. For the link, or anything else about the call, write to"
		f" {brands.settings(brand).support_email}. {line}"
	)


def _join(meeting_url: str | None) -> Button | None:
	"""Join call, only when there is a link."""
	return Button("Join call", meeting_url) if meeting_url else None


def _call(
	*,
	subject: str,
	label: str,
	tone: str,
	title: str,
	name: str | None,
	intro: str,
	when: str,
	expert: str | None,
	meeting_url: str | None,
	button: Button | None,
	closing: tuple[str, ...],
) -> Email:
	"""An appointment email with the details box "Your call": When, Expert, and Meeting link when there is one."""
	return Email(
		subject=subject,
		label=label,
		tone=tone,
		title=title,
		greeting_name=name,
		intro=(intro,),
		details_heading="Your call",
		details=(
			("When", when),
			("Expert", expert or NO_EXPERT.capitalize()),
			("Meeting link", _link(meeting_url, meeting_url) if meeting_url else None),
		),
		button=button,
		closing=closing,
	)


def appt_booked(
	brand: str, *, name: str | None, when: str, expert: str | None, meeting_url: str | None, manage_url: str
) -> Email:
	"""appt-booked: the booking is confirmed. manage_url: the private link to reschedule or cancel, only here."""
	return _call(
		subject="Your GrowthX call is booked",
		label="CALL BOOKED",
		tone="success",
		title="Your call is booked",
		name=name,
		intro=f"Your call with {expert or NO_EXPERT} is booked.",
		when=when,
		expert=expert,
		meeting_url=meeting_url,
		button=Button("Manage booking", manage_url),
		closing=(
			_no_link(brand, "The calendar invite is attached.", meeting_url),
			"Need to change it? Use Manage booking to reschedule or cancel.",
		),
	)


def appt_rescheduled(
	brand: str, *, name: str | None, when: str, expert: str | None, meeting_url: str | None, by_visitor: bool
) -> Email:
	"""appt-rescheduled: the call has a new time (when), and maybe a new expert. by_visitor: the visitor moved it
	with the manage link; else the team did."""
	return _call(
		subject="Your GrowthX call has a new time",
		label="NEW TIME",
		tone="info",
		title="Your call has a new time",
		name=name,
		intro="Your call has moved to the new time you chose."
		if by_visitor
		else "We've moved your call to a new time.",
		when=when,
		expert=expert,
		meeting_url=meeting_url,
		button=_join(meeting_url),
		closing=(_no_link(brand, "The updated calendar invite is attached.", meeting_url), CHANGE),
	)


def appt_cancelled(brand: str, *, name: str | None, when: str, by_visitor: bool) -> Email:
	"""appt-cancelled: by_visitor, the visitor cancelled with the manage link; else the team did."""
	attached = "A calendar update is attached."
	if by_visitor:
		intro = f"Your call on {when} has been cancelled, as you asked."
		closing = f"You can book another call whenever you like. {attached}"
	else:
		intro = f"We're sorry, we had to cancel your call on {when}."
		closing = (
			f"Please book another time that suits you, or write to {brands.settings(brand).support_email} and"
			f" we'll help you find one. {attached}"
		)
	return Email(
		subject="Your GrowthX call is cancelled",
		label="CANCELLED",
		tone="neutral",
		title="Your call is cancelled",
		greeting_name=name,
		intro=(intro,),
		button=Button("Book another call", web_url("/talk-to-an-expert", brand)),
		closing=(closing,),
	)


def appt_assigned(
	brand: str, *, name: str | None, when: str, expert: str | None, meeting_url: str | None
) -> Email:
	"""appt-assigned: the team gave the call to another expert."""
	return _call(
		subject="Your GrowthX call has a new expert",
		label="NEW EXPERT",
		tone="info",
		title="Your call has a new expert",
		name=name,
		intro=f"Your call on {when} is now with {expert or NO_EXPERT}.",
		when=when,
		expert=expert,
		meeting_url=meeting_url,
		button=_join(meeting_url),
		closing=(_no_link(brand, "The updated calendar invite is attached.", meeting_url), CHANGE),
	)


def appt_reminder_24h(
	brand: str, *, name: str | None, when: str, expert: str | None, meeting_url: str | None
) -> Email:
	"""appt-reminder-24h: the call starts within 24 hours (not sent for a call booked less than 24 hours ahead)."""
	return _call(
		subject="Reminder: your GrowthX call is tomorrow",
		label="TOMORROW",
		tone="info",
		title="Your call is tomorrow",
		name=name,
		intro=f"This is a reminder that your call is tomorrow, {when}.",
		when=when,
		expert=expert,
		meeting_url=meeting_url,
		button=_join(meeting_url),
		closing=(_no_link(brand, CHANGE, meeting_url),),
	)


def appt_reminder_1h(
	brand: str, *, name: str | None, when: str, expert: str | None, meeting_url: str | None
) -> Email:
	"""appt-reminder-1h: the call starts within the hour."""
	return _call(
		subject="Starting soon: your GrowthX call",
		label="STARTING SOON",
		tone="attention",
		title="Your call starts soon",
		name=name,
		intro=f"Your call starts soon, at {when}.",
		when=when,
		expert=expert,
		meeting_url=meeting_url,
		button=_join(meeting_url),
		closing=(_no_link(brand, CHANGE, meeting_url),),
	)


# ---------------------------------------------------------------- gallery samples (the copy deck's values)

_NAME = "Rohan Kurian"
_EXPERT = "Anjali Menon"
_MEET = "https://meet.google.com/abc-defg-hij"
_TOKEN = "q7Lk2vX9rT4mN8pW1sZ5bC3d"  # a sample manage token
_KOLKATA = ZoneInfo("Asia/Kolkata")
_WHEN = when_label(datetime(2026, 12, 21, 15, 30, tzinfo=_KOLKATA))  # Monday 21 Dec 2026, 3:30 pm IST
_NEW_WHEN = when_label(datetime(2026, 12, 22, 11, 0, tzinfo=_KOLKATA))  # Tuesday 22 Dec 2026, 11:00 am IST


def _booked(brand: str, *, expert: str | None = _EXPERT, meeting_url: str | None = _MEET) -> Email:
	return appt_booked(
		brand,
		name=_NAME,
		when=_WHEN,
		expert=expert,
		meeting_url=meeting_url,
		manage_url=web_url(f"/appointments/manage?token={_TOKEN}", brand),
	)


@sample("appt-booked", growthx_only=True)
def _appt_booked(brand: str) -> Email:
	return _booked(brand)


@sample("appt-booked-no-link", growthx_only=True)
def _appt_booked_no_link(brand: str) -> Email:
	return _booked(brand, meeting_url=None)


@sample("appt-booked-no-expert", growthx_only=True)
def _appt_booked_no_expert(brand: str) -> Email:
	return _booked(brand, expert=None)


@sample("appt-rescheduled", growthx_only=True)
def _appt_rescheduled(brand: str) -> Email:
	return appt_rescheduled(
		brand, name=_NAME, when=_NEW_WHEN, expert=_EXPERT, meeting_url=_MEET, by_visitor=False
	)


@sample("appt-rescheduled-by-visitor", growthx_only=True)
def _appt_rescheduled_by_visitor(brand: str) -> Email:
	return appt_rescheduled(
		brand, name=_NAME, when=_NEW_WHEN, expert=_EXPERT, meeting_url=_MEET, by_visitor=True
	)


@sample("appt-cancelled", growthx_only=True)
def _appt_cancelled(brand: str) -> Email:
	return appt_cancelled(brand, name=_NAME, when=_WHEN, by_visitor=False)


@sample("appt-cancelled-by-visitor", growthx_only=True)
def _appt_cancelled_by_visitor(brand: str) -> Email:
	return appt_cancelled(brand, name=_NAME, when=_WHEN, by_visitor=True)


@sample("appt-assigned", growthx_only=True)
def _appt_assigned(brand: str) -> Email:
	return appt_assigned(brand, name=_NAME, when=_WHEN, expert="Vikram Rao", meeting_url=_MEET)


@sample("appt-reminder-24h", growthx_only=True)
def _appt_reminder_24h(brand: str) -> Email:
	return appt_reminder_24h(brand, name=_NAME, when=_WHEN, expert=_EXPERT, meeting_url=None)


@sample("appt-reminder-1h", growthx_only=True)
def _appt_reminder_1h(brand: str) -> Email:
	return appt_reminder_1h(brand, name=_NAME, when=_WHEN, expert=_EXPERT, meeting_url=_MEET)
