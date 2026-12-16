import json
import re
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe.core.utils import html_to_plain_text
from frappe.tests import IntegrationTestCase

from growthx_core.api.v1 import _core, admin, appointments, auth
from growthx_core.emails import appointments as appointment_emails
from growthx_core.emails import gallery, layout
from growthx_core.emails.layout import Button

EMAIL_DOMAIN = "gx-appt-test.example"
# A Monday, far from real bookings. Site time (Asia/Kolkata in this app).
NOW = datetime(2030, 1, 7, 9, 0)
SETTINGS = {
	"duration_minutes": 30,
	"day_start": "10:00:00",
	"day_end": "12:00:00",
	"working_days": "Mon,Tue,Wed,Thu,Fri,Sat,Sun",
	"min_notice_hours": 0,
	"holiday_list": None,
	"experts": "",
	"meeting_url_template": "https://meet.example.com/growthx-{id}",
}


def _json(response):
	return json.loads(response.get_data())


def _call(fn, data=None):
	frappe.local.form_dict = frappe._dict(data or {})
	frappe.local.request_ip = "127.0.0.1"
	return fn()


class AppointmentTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_single("GX Appointment Settings")
		self._saved = {key: settings.get(key) for key in SETTINGS}
		self._set(SETTINGS)
		patches = [
			patch.object(appointments, "now_datetime", return_value=NOW),
			patch.object(_core, "_check_rate_limit"),
			# Reading the Idempotency-Key header needs a real HTTP request
			patch.object(_core, "_idempotency_key", return_value=None),
			patch.object(_core, "get_system_timezone", return_value="Asia/Kolkata"),
			patch.object(appointments, "get_system_timezone", return_value="Asia/Kolkata"),
			patch("frappe.sendmail"),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

	def tearDown(self):
		for name, lead, event in frappe.get_all(
			"GX Appointment",
			filters={"email": ("like", f"%@{EMAIL_DOMAIN}")},
			fields=["name", "lead", "event"],
			as_list=True,
		):
			frappe.delete_doc("GX Appointment", name, force=True, ignore_permissions=True)
			if event:
				frappe.delete_doc("Event", event, force=True, ignore_permissions=True)
			if lead:
				frappe.delete_doc("Lead", lead, force=True, ignore_permissions=True)
		self._set(self._saved)
		frappe.db.commit()

	def _set(self, values):
		settings = frappe.get_single("GX Appointment Settings")
		settings.update(values)
		settings.save(ignore_permissions=True)
		frappe.db.commit()

	def _slots(self, days=1):
		response = _call(appointments.slots, {"days": days})
		self.assertEqual(response.status_code, 200)
		return _json(response)

	def _book(self, start, who="riya", **extra):
		data = {"start": start, "name": who.title(), "email": f"{who}@{EMAIL_DOMAIN}", "phone": "9876543210"}
		data.update(extra)
		return _call(appointments.book, data)


class TestAppointments(AppointmentTestCase):
	def test_slots_follow_opening_hours_in_utc(self):
		body = self._slots()
		self.assertEqual(body["timezone"], "Asia/Kolkata")
		self.assertEqual(body["durationMinutes"], 30)
		# 10:00-12:00 IST in 30-minute calls = 04:30-06:00 UTC
		self.assertEqual(
			body["slots"],
			["2030-01-07T04:30:00Z", "2030-01-07T05:00:00Z", "2030-01-07T05:30:00Z", "2030-01-07T06:00:00Z"],
		)

	def test_minimum_notice_hides_close_slots(self):
		self._set({"min_notice_hours": 2})  # now is 09:00, so 11:00 is the first
		self.assertEqual(self._slots()["slots"], ["2030-01-07T05:30:00Z", "2030-01-07T06:00:00Z"])

	def test_closed_days_have_no_slots(self):
		self._set({"working_days": "Tue,Wed"})
		self.assertEqual(self._slots()["slots"], [])

	def test_days_out_of_range_is_422(self):
		response = _call(appointments.slots, {"days": 61})
		self.assertEqual(response.status_code, 422)
		self.assertIn("days", _json(response)["error"]["fields"])

	def test_book_then_slot_taken(self):
		response = self._book("2030-01-07T05:00:00Z", app=None, notes="Two branches")
		self.assertEqual(response.status_code, 201)
		body = _json(response)
		self.assertEqual(body["status"], "confirmed")
		self.assertEqual((body["start"], body["end"]), ("2030-01-07T05:00:00Z", "2030-01-07T05:30:00Z"))

		doc = frappe.get_doc("GX Appointment", body["id"])
		self.assertEqual(doc.start, datetime(2030, 1, 7, 10, 30))
		self.assertEqual(doc.meeting_url, f"https://meet.example.com/growthx-{doc.name}")
		self.assertTrue(doc.lead and doc.event)

		again = self._book("2030-01-07T05:00:00Z", who="second")
		self.assertEqual(again.status_code, 409)
		self.assertEqual(_json(again)["error"]["code"], "slot_taken")
		self.assertNotIn("2030-01-07T05:00:00Z", self._slots()["slots"])

	def test_each_expert_takes_one_booking_per_slot(self):
		self._set({"experts": f"a@{EMAIL_DOMAIN}\nb@{EMAIL_DOMAIN}"})
		first = self._book("2030-01-07T04:30:00Z", who="one")
		second = self._book("2030-01-07T04:30:00Z", who="two")
		third = self._book("2030-01-07T04:30:00Z", who="three")
		self.assertEqual((first.status_code, second.status_code, third.status_code), (201, 201, 409))
		experts = {frappe.db.get_value("GX Appointment", _json(r)["id"], "expert") for r in (first, second)}
		self.assertEqual(experts, {f"a@{EMAIL_DOMAIN}", f"b@{EMAIL_DOMAIN}"})

	def test_time_not_on_the_grid_is_slot_taken(self):
		self.assertEqual(self._book("2030-01-07T04:45:00Z").status_code, 409)

	def test_validation(self):
		self.assertEqual(_json(self._book("tomorrow"))["error"]["fields"].keys(), {"start"})
		self.assertEqual(
			_json(self._book("2030-01-07T04:30:00", app=None))["error"]["fields"].keys(), {"start"}
		)
		bad_phone = self._book("2030-01-07T04:30:00Z", phone="12345")
		self.assertEqual(bad_phone.status_code, 422)
		self.assertIn("phone", _json(bad_phone)["error"]["fields"])
		self.assertEqual(self._book("2030-01-07T04:30:00Z", phone="+91 98765-43210").status_code, 201)


class WorkflowTestCase(AppointmentTestCase):
	"""Two experts, the admin endpoints open, and a known manage token for each booking."""

	def setUp(self):
		super().setUp()
		self._set({"experts": f"a@{EMAIL_DOMAIN}\nb@{EMAIL_DOMAIN}"})
		for p in (
			patch.object(_core, "_require_auth"),  # admin endpoints: the caller is an admin
			patch.object(
				appointments.secrets,
				"token_urlsafe",
				side_effect=lambda n: f"tok-{frappe.generate_hash(length=8)}",
			),
		):
			p.start()
			self.addCleanup(p.stop)

	def tearDown(self):
		frappe.db.delete(
			"GX Audit Log", {"reference_doctype": "GX Appointment", "reference_name": ("in", self._ids())}
		)
		super().tearDown()

	def _ids(self):
		return frappe.get_all("GX Appointment", {"email": ("like", f"%@{EMAIL_DOMAIN}")}, pluck="name") or [
			""
		]

	def _booked(self, start="2030-01-07T05:00:00Z", who="riya"):
		with patch.object(appointments.secrets, "token_urlsafe", return_value=f"tok-{who}"):
			response = self._book(start, who=who)
		self.assertEqual(response.status_code, 201)
		frappe.db.commit()  # a real request commits when it ends; a later error response would roll back
		return _json(response)["id"], f"tok-{who}"

	def _admin(self, data):
		return _call(admin.update_appointment, data)


class TestAppointmentWorkflow(WorkflowTestCase):
	"""Visitor manage link and the admin workflow (reschedule, reassign, cancel, complete, no-show, note)."""

	def test_visitor_sees_and_reschedules_with_the_private_link(self):
		appointment_id, token = self._booked()
		view = _json(_call(appointments.manage, {"token": token}))
		self.assertEqual((view["id"], view["status"], view["canChange"]), (appointment_id, "confirmed", True))
		self.assertEqual(_call(appointments.manage, {"token": "wrong"}).status_code, 404)

		moved = _call(appointments.reschedule, {"token": token, "start": "2030-01-07T05:30:00Z"})
		self.assertEqual(moved.status_code, 200)
		self.assertEqual(_json(moved)["start"], "2030-01-07T05:30:00Z")
		doc = frappe.get_doc("GX Appointment", appointment_id)
		self.assertEqual(doc.start, datetime(2030, 1, 7, 11, 0))
		self.assertEqual(frappe.db.get_value("Event", doc.event, "starts_on"), datetime(2030, 1, 7, 11, 0))

	def test_visitor_cancels_and_the_slot_frees_up(self):
		self._set({"experts": ""})
		appointment_id, token = self._booked()
		self.assertNotIn("2030-01-07T05:00:00Z", self._slots()["slots"])
		cancelled = _json(_call(appointments.cancel, {"token": token, "reason": "Found a time conflict"}))
		self.assertEqual((cancelled["status"], cancelled["canChange"]), ("cancelled", False))
		self.assertIn("2030-01-07T05:00:00Z", self._slots()["slots"])
		self.assertEqual(frappe.db.get_value("GX Appointment", appointment_id, "cancelled_by"), "Visitor")
		self.assertEqual(_call(appointments.cancel, {"token": token}).status_code, 409)

	def test_admin_lists_and_filters(self):
		self._booked(who="riya")
		self._booked("2030-01-07T05:30:00Z", who="sam")
		listed = _json(_call(admin.appointments, {"from": "2030-01-07", "to": "2030-01-07", "q": "sam"}))
		self.assertEqual([i["name"] for i in listed["items"]], ["Sam"])
		self.assertEqual(listed["items"][0]["status"], "confirmed")
		self.assertEqual(_call(admin.appointments, {"from": "not-a-date"}).status_code, 422)

	def test_admin_reschedule_keeps_the_expert_when_free(self):
		appointment_id, _ = self._booked()
		expert = frappe.db.get_value("GX Appointment", appointment_id, "expert")
		body = _json(
			self._admin({"id": appointment_id, "action": "reschedule", "start": "2030-01-07T06:00:00Z"})
		)
		self.assertEqual((body["start"], body["expert"]), ("2030-01-07T06:00:00Z", expert))
		self.assertEqual([h["action"] for h in body["history"]], ["booked", "reschedule"])

	def test_admin_reassign_refuses_a_busy_expert(self):
		first, _ = self._booked(who="one")
		second, _ = self._booked(who="two")  # same slot, the other expert
		busy = frappe.db.get_value("GX Appointment", second, "expert")
		response = self._admin({"id": first, "action": "reassign", "expert": busy})
		self.assertEqual(response.status_code, 409)
		self.assertEqual(_json(response)["error"]["code"], "expert_busy")
		self.assertEqual(
			self._admin({"id": first, "action": "reassign", "expert": "x@nowhere.example"}).status_code, 422
		)

	def test_completed_and_no_show_only_after_the_call_starts(self):
		appointment_id, _ = self._booked()
		early = self._admin({"id": appointment_id, "action": "complete"})
		self.assertEqual(_json(early)["error"]["code"], "not_started")
		with patch.object(appointments, "now_datetime", return_value=datetime(2030, 1, 7, 10, 45)):
			done = _json(self._admin({"id": appointment_id, "action": "no_show"}))
		self.assertEqual(done["status"], "no_show")
		self.assertEqual(self._admin({"id": appointment_id, "action": "cancel"}).status_code, 409)

	def test_internal_notes_are_appended_and_never_shown_to_the_visitor(self):
		appointment_id, token = self._booked()
		self._admin({"id": appointment_id, "action": "note", "note": "Wants a Solar demo"})
		body = _json(self._admin({"id": appointment_id, "action": "note", "note": "Two branches"}))
		self.assertIn("Wants a Solar demo", body["adminNotes"])
		self.assertIn("Two branches", body["adminNotes"])
		self.assertNotIn("adminNotes", _json(_call(appointments.manage, {"token": token})))

	def test_reminders_go_out_once(self):
		appointment_id, _ = self._booked()
		# Booked at 09:00 for 10:30 the same day: only the 1-hour reminder applies.
		frappe.db.set_value("GX Appointment", appointment_id, "creation", NOW, update_modified=False)
		with (
			patch.object(appointments, "now_datetime", return_value=datetime(2030, 1, 7, 9, 45)),
			patch.object(appointments, "_notify") as notify,
		):
			appointments.send_reminders()
			appointments.send_reminders()
		self.assertEqual([c.args[1] for c in notify.call_args_list], ["reminder_1h"])


# ---------------------------------------------------------------- emails (copy deck, appointment sections)

WEB = "https://tbogrowthx.com"
INBOX = "support@tbogrowthx.com"
EXPERT = f"anjali@{EMAIL_DOMAIN}"  # a User named Anjali Menon
UNNAMED = f"b@{EMAIL_DOMAIN}"  # an expert with no User
ICS = "growthx-call.ics"
WHEN = "Monday 21 Dec 2026, 3:30 pm IST"
MEET = "https://meet.google.com/abc-defg-hij"
NOLINK = (  # S-APPT-NOLINK
	"This call doesn't have a video-call link yet. For the link, or anything else about the call, write to"
	f" {INBOX}."
)
CHANGE = "To change or cancel the call, use the link in your booking email."  # S-APPT-CHANGE


def _deck(value) -> str:
	"""A value as the deck writes it: a link inside it becomes [text](url)."""
	return re.sub(r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)", str(value))


def _as_deck(email: layout.Email) -> dict:
	"""The parts of an email, as the deck lists them."""
	return {
		"subject": email.subject,
		"label": f"{email.label} ({email.tone})",
		"title": email.title,
		"greeting": email.greeting_name,
		"intro": tuple(map(_deck, email.intro)),
		"heading": email.details_heading,
		"details": tuple((label, _deck(value)) for label, value in email.details if value is not None),
		"other parts": (email.code, email.items, email.total, email.summary_rows),
		"button": email.button,
		"closing": tuple(map(_deck, email.closing)),
	}


class TestAppointmentEmailBuilders(IntegrationTestCase):
	"""Each appointment email in the copy deck's words, with the deck's sample values and variants."""

	def setUp(self):
		self.enterContext(
			patch.dict(frappe.local.conf, {"growthx_web_url": WEB, "growthx_support_email": INBOX})
		)

	def _call_parts(self, expert="Anjali Menon", meeting_url=MEET) -> dict:
		"""The details box of every appointment email but the cancellation."""
		return {
			"heading": "Your call",
			"details": (
				("When", WHEN),
				("Expert", expert or "One of our experts"),
				*((("Meeting link", f"[{meeting_url}]({meeting_url})"),) if meeting_url else ()),
			),
		}

	def test_when_label(self):
		kolkata = ZoneInfo("Asia/Kolkata")
		self.assertEqual(appointment_emails.when_label(datetime(2026, 12, 21, 15, 30, tzinfo=kolkata)), WHEN)
		self.assertEqual(
			appointment_emails.when_label(datetime(2026, 12, 22, 12, 0, tzinfo=kolkata)),
			"Tuesday 22 Dec 2026, 12:00 pm IST",
		)
		self.assertEqual(
			appointment_emails.when_label(datetime(2027, 1, 4, 9, 5, tzinfo=kolkata)),
			"Monday 4 Jan 2027, 9:05 am IST",
		)
		with self.assertRaises(ValueError):
			appointment_emails.when_label(datetime(2026, 12, 21, 15, 30))  # no time zone

	def test_booked(self):
		manage = f"{WEB}/appointments/manage?token=tok-1"
		email = appointment_emails.appt_booked(
			"growthx",
			name="Rohan Kurian",
			when=WHEN,
			expert="Anjali Menon",
			meeting_url=MEET,
			manage_url=manage,
		)
		self.assertEqual(
			_as_deck(email),
			{
				"subject": "Your GrowthX call is booked",
				"label": "CALL BOOKED (success)",
				"title": "Your call is booked",
				"greeting": "Rohan Kurian",
				"intro": ("Your call with Anjali Menon is booked.",),
				**self._call_parts(),
				"other parts": (None, (), None, ()),
				"button": Button("Manage booking", manage),
				"closing": (
					"The calendar invite is attached.",
					"Need to change it? Use Manage booking to reschedule or cancel.",
				),
			},
		)
		# No link and no named expert
		email = appointment_emails.appt_booked(
			"growthx", name="Rohan Kurian", when=WHEN, expert=None, meeting_url=None, manage_url=manage
		)
		parts = _as_deck(email)
		self.assertEqual(parts["intro"], ("Your call with one of our experts is booked.",))
		self.assertEqual(parts["details"], self._call_parts(expert=None, meeting_url=None)["details"])
		self.assertEqual(parts["button"], Button("Manage booking", manage))
		self.assertEqual(
			parts["closing"],
			(
				f"{NOLINK} The calendar invite is attached.",
				"Need to change it? Use Manage booking to reschedule or cancel.",
			),
		)

	def _later(self, builder, **values) -> dict:
		return _as_deck(builder("growthx", name="Rohan Kurian", when=WHEN, **values))

	def test_rescheduled(self):
		common = {
			"subject": "Your GrowthX call has a new time",
			"label": "NEW TIME (info)",
			"title": "Your call has a new time",
			"greeting": "Rohan Kurian",
			"other parts": (None, (), None, ()),
		}
		self.assertEqual(
			self._later(
				appointment_emails.appt_rescheduled, expert="Anjali Menon", meeting_url=MEET, by_visitor=False
			),
			{
				**common,
				"intro": ("We've moved your call to a new time.",),
				**self._call_parts(),
				"button": Button("Join call", MEET),
				"closing": ("The updated calendar invite is attached.", CHANGE),
			},
		)
		by_visitor = self._later(
			appointment_emails.appt_rescheduled, expert="Anjali Menon", meeting_url=MEET, by_visitor=True
		)
		self.assertEqual(by_visitor["intro"], ("Your call has moved to the new time you chose.",))
		no_link = self._later(
			appointment_emails.appt_rescheduled, expert="Anjali Menon", meeting_url=None, by_visitor=False
		)
		self.assertEqual(no_link["details"], self._call_parts(meeting_url=None)["details"])
		self.assertIsNone(no_link["button"])
		self.assertEqual(no_link["closing"], (f"{NOLINK} The updated calendar invite is attached.", CHANGE))

	def test_cancelled(self):
		book = f"{WEB}/talk-to-an-expert"
		self.assertEqual(
			_as_deck(
				appointment_emails.appt_cancelled("growthx", name="Rohan Kurian", when=WHEN, by_visitor=False)
			),
			{
				"subject": "Your GrowthX call is cancelled",
				"label": "CANCELLED (neutral)",
				"title": "Your call is cancelled",
				"greeting": "Rohan Kurian",
				"intro": (f"We're sorry, we had to cancel your call on {WHEN}.",),
				"heading": None,
				"details": (),
				"other parts": (None, (), None, ()),
				"button": Button("Book another call", book),
				"closing": (
					"Please book another time that suits you, or write to support@tbogrowthx.com and we'll help"
					" you find one. A calendar update is attached.",
				),
			},
		)
		by_visitor = _as_deck(
			appointment_emails.appt_cancelled("growthx", name="Rohan Kurian", when=WHEN, by_visitor=True)
		)
		self.assertEqual(by_visitor["intro"], (f"Your call on {WHEN} has been cancelled, as you asked.",))
		self.assertEqual(
			by_visitor["closing"],
			("You can book another call whenever you like. A calendar update is attached.",),
		)
		self.assertEqual(by_visitor["button"], Button("Book another call", book))

	def test_assigned(self):
		self.assertEqual(
			self._later(appointment_emails.appt_assigned, expert="Vikram Rao", meeting_url=MEET),
			{
				"subject": "Your GrowthX call has a new expert",
				"label": "NEW EXPERT (info)",
				"title": "Your call has a new expert",
				"greeting": "Rohan Kurian",
				"intro": (f"Your call on {WHEN} is now with Vikram Rao.",),
				**self._call_parts(expert="Vikram Rao"),
				"other parts": (None, (), None, ()),
				"button": Button("Join call", MEET),
				"closing": ("The updated calendar invite is attached.", CHANGE),
			},
		)
		unnamed = self._later(appointment_emails.appt_assigned, expert=None, meeting_url=None)
		self.assertEqual(unnamed["intro"], (f"Your call on {WHEN} is now with one of our experts.",))
		self.assertEqual(unnamed["details"], self._call_parts(expert=None, meeting_url=None)["details"])
		self.assertIsNone(unnamed["button"])
		self.assertEqual(unnamed["closing"], (f"{NOLINK} The updated calendar invite is attached.", CHANGE))

	def test_reminders(self):
		for builder, subject, label, title, intro in (
			(
				appointment_emails.appt_reminder_24h,
				"Reminder: your GrowthX call is tomorrow",
				"TOMORROW (info)",
				"Your call is tomorrow",
				f"This is a reminder that your call is tomorrow, {WHEN}.",
			),
			(
				appointment_emails.appt_reminder_1h,
				"Starting soon: your GrowthX call",
				"STARTING SOON (attention)",
				"Your call starts soon",
				f"Your call starts soon, at {WHEN}.",
			),
		):
			with self.subTest(email=subject):
				self.assertEqual(
					self._later(builder, expert="Anjali Menon", meeting_url=MEET),
					{
						"subject": subject,
						"label": label,
						"title": title,
						"greeting": "Rohan Kurian",
						"intro": (intro,),
						**self._call_parts(),
						"other parts": (None, (), None, ()),
						"button": Button("Join call", MEET),
						"closing": (CHANGE,),
					},
				)
				no_link = self._later(builder, expert=None, meeting_url=None)
				self.assertEqual(
					no_link["details"], self._call_parts(expert=None, meeting_url=None)["details"]
				)
				self.assertIsNone(no_link["button"])
				self.assertEqual(no_link["closing"], (f"{NOLINK} {CHANGE}",))

	def test_samples_are_growthx_only(self):
		self.assertIn(appointment_emails.__name__, gallery.MODULES)  # gallery.build and send_demo load it
		gallery.load()
		ids = {email_id for email_id in gallery.SAMPLES if email_id.startswith("appt-")}
		for email_id in (
			"appt-booked",
			"appt-rescheduled",
			"appt-cancelled",
			"appt-assigned",
			"appt-reminder-24h",
			"appt-reminder-1h",
		):
			self.assertIn(email_id, ids)
		for email_id in ids:
			self.assertIs(gallery.SAMPLES[email_id][1], True, email_id)


class TestAppointmentEmails(WorkflowTestCase):
	"""What _notify sends for each change: the deck's email in the GrowthX layout to the visitor, the expert in cc,
	replies to the support inbox, the calendar file on all but the reminders."""

	def setUp(self):
		super().setUp()
		self.enterContext(
			patch.dict(frappe.local.conf, {"growthx_web_url": WEB, "growthx_support_email": INBOX})
		)
		self._set({"experts": f"{EXPERT}\n{UNNAMED}"})
		if not frappe.db.exists("User", EXPERT):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": EXPERT,
					"first_name": "Anjali",
					"last_name": "Menon",
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
		self.send = self.enterContext(patch.object(layout, "send", wraps=layout.send))

	def tearDown(self):
		super().tearDown()
		frappe.delete_doc("User", EXPERT, force=True, ignore_missing=True, ignore_permissions=True)
		frappe.db.commit()

	def _sent(self) -> list[dict]:
		"""Every email sent: layout.send's arguments, with what it handed to frappe.sendmail."""
		sent = []
		for call, mail in zip(self.send.call_args_list, frappe.sendmail.call_args_list, strict=True):
			brand, email, recipients = call.args
			html = mail.kwargs["message"]
			sent.append(
				{
					"brand": brand,
					"email": email,
					"recipients": recipients,
					"cc": call.kwargs.get("cc"),
					"attachments": call.kwargs.get("attachments"),
					"mail": mail.kwargs,
					"html": html,
					"text": html_to_plain_text(html),
				}
			)
		return sent

	def _ics(self, sent) -> str:
		[attachment] = sent["attachments"]
		self.assertEqual(attachment["fname"], ICS)
		return attachment["fcontent"]

	def _assert_readable(self, sent):
		"""The time as the deck writes it (IST, never Asia/Kolkata), the expert never by email address, nothing
		empty shown as None; in the subject, the HTML and the plain text."""
		for content in (sent["mail"]["subject"], sent["html"], sent["text"]):
			self.assertNotIn("Asia/Kolkata", content)
			self.assertNotIn(f"@{EMAIL_DOMAIN}", content)
			self.assertNotIn("None", content)
		self.assertIn(" am IST", sent["text"])

	def test_the_booking_email(self):
		appointment_id, token = self._booked()
		[sent] = self._sent()
		self.assertEqual(
			(sent["brand"], sent["recipients"], sent["cc"]), ("growthx", [f"riya@{EMAIL_DOMAIN}"], [EXPERT])
		)
		self.assertEqual(
			sent["email"],
			appointment_emails.appt_booked(
				"growthx",
				name="Riya",
				when="Monday 7 Jan 2030, 10:30 am IST",
				expert="Anjali Menon",
				meeting_url=f"https://meet.example.com/growthx-{appointment_id}",
				manage_url=f"{WEB}/appointments/manage?token={token}",
			),
		)
		ics = self._ics(sent)
		self.assertIn("METHOD:PUBLISH\r\n", ics)
		self.assertIn(f"DESCRIPTION:Join: https://meet.example.com/growthx-{appointment_id}\r\n", ics)
		mail = sent["mail"]
		self.assertEqual(mail["subject"], "Your GrowthX call is booked")
		self.assertEqual(mail["message"], layout.render("growthx", sent["email"]))
		self.assertEqual(mail["reply_to"], INBOX)
		self.assertNotIn("sender", mail)  # the default outgoing Email Account, as before
		self.assertIs(mail["now"], False)
		self.assertIn("Manage booking", sent["html"])
		self._assert_readable(sent)

	def test_later_emails_with_a_meeting_link(self):
		"""Join call to the meeting link; no manage link (the booking email has it); the expert by name, or "one of
		our experts" when they have no User; the calendar file on all but the reminders."""
		appointment_id, token = self._booked()
		meet = f"https://meet.example.com/growthx-{appointment_id}"
		moved = _call(appointments.reschedule, {"token": token, "start": "2030-01-07T05:30:00Z"})
		self.assertEqual(moved.status_code, 200)
		reassigned = self._admin({"id": appointment_id, "action": "reassign", "expert": UNNAMED})
		self.assertEqual(reassigned.status_code, 200)
		doc = frappe.get_doc("GX Appointment", appointment_id)
		appointments._notify(doc, "reminder_24h")
		appointments._notify(doc, "reminder_1h")
		self.assertEqual(self._admin({"id": appointment_id, "action": "cancel"}).status_code, 200)

		booked, rescheduled, assigned, reminder_24h, reminder_1h, cancelled = self._sent()
		call = {"name": "Riya", "when": "Monday 7 Jan 2030, 11:00 am IST"}
		self.assertEqual(
			rescheduled["email"],
			appointment_emails.appt_rescheduled(
				"growthx", **call, expert="Anjali Menon", meeting_url=meet, by_visitor=True
			),
		)
		self.assertEqual(rescheduled["cc"], [EXPERT])
		self.assertEqual(
			assigned["email"],
			appointment_emails.appt_assigned("growthx", **call, expert=None, meeting_url=meet),
		)
		for sent, builder in (
			(reminder_24h, appointment_emails.appt_reminder_24h),
			(reminder_1h, appointment_emails.appt_reminder_1h),
		):
			self.assertEqual(sent["email"], builder("growthx", **call, expert=None, meeting_url=meet))
			self.assertIsNone(sent["attachments"])
		self.assertEqual(
			cancelled["email"], appointment_emails.appt_cancelled("growthx", **call, by_visitor=False)
		)
		self.assertIn("METHOD:CANCEL\r\n", self._ics(cancelled))
		for sent in (assigned, reminder_24h, reminder_1h, cancelled):
			self.assertEqual(sent["cc"], [UNNAMED])
		for sent in (rescheduled, assigned):
			self.assertIn("METHOD:PUBLISH\r\n", self._ics(sent))
		for sent in (rescheduled, assigned, reminder_24h, reminder_1h):
			self.assertEqual(sent["email"].button, Button("Join call", meet))
		self.assertIn(f"token={token}", booked["html"])
		for sent in (rescheduled, assigned, reminder_24h, reminder_1h, cancelled):
			self.assertNotIn("Manage booking", sent["html"])
			self.assertNotIn("/appointments/manage", sent["html"])
			self.assertNotIn(token, sent["html"])
		for sent in (booked, rescheduled, assigned, reminder_24h, reminder_1h, cancelled):
			self.assertEqual(sent["brand"], "growthx")
			self.assertEqual(sent["mail"]["reply_to"], INBOX)
			self._assert_readable(sent)

	def test_without_a_meeting_link(self):
		"""Review Focus 2: no Meeting link row and no Join call button; the deck's no-link line, and after the
		booking the line pointing to the booking email; the calendar file says to write to the support inbox."""
		self._set({"meeting_url_template": ""})
		appointment_id, token = self._booked()
		self.assertFalse(frappe.db.get_value("GX Appointment", appointment_id, "meeting_url"))
		moved = self._admin({"id": appointment_id, "action": "reschedule", "start": "2030-01-07T06:00:00Z"})
		self.assertEqual(moved.status_code, 200)
		reassigned = self._admin({"id": appointment_id, "action": "reassign", "expert": UNNAMED})
		self.assertEqual(reassigned.status_code, 200)
		doc = frappe.get_doc("GX Appointment", appointment_id)
		appointments._notify(doc, "reminder_24h")
		appointments._notify(doc, "reminder_1h")

		booked, rescheduled, assigned, reminder_24h, reminder_1h = self._sent()
		self.assertEqual(
			booked["email"].button, Button("Manage booking", f"{WEB}/appointments/manage?token={token}")
		)
		self.assertEqual(booked["email"].closing[0], f"{NOLINK} The calendar invite is attached.")
		self.assertEqual(
			rescheduled["email"],
			appointment_emails.appt_rescheduled(
				"growthx",
				name="Riya",
				when="Monday 7 Jan 2030, 11:30 am IST",
				expert="Anjali Menon",
				meeting_url=None,
				by_visitor=False,
			),
		)
		for sent in (rescheduled, assigned):
			self.assertEqual(
				sent["email"].closing, (f"{NOLINK} The updated calendar invite is attached.", CHANGE)
			)
		for sent in (reminder_24h, reminder_1h):
			self.assertEqual(sent["email"].closing, (f"{NOLINK} {CHANGE}",))
		for sent in (booked, rescheduled, assigned, reminder_24h, reminder_1h):
			self.assertNotIn("Meeting link", sent["html"])
			self.assertNotIn("meet.example.com", sent["html"])
			self._assert_readable(sent)
		for sent in (rescheduled, assigned, reminder_24h, reminder_1h):
			self.assertIsNone(sent["email"].button)
			self.assertNotIn("Join call", sent["html"])
			self.assertIn(CHANGE, " ".join(sent["text"].split()))
		for sent in (booked, rescheduled, assigned):
			ics = self._ics(sent)
			self.assertIn(f"DESCRIPTION:No video-call link yet. Write to {INBOX} for it.\r\n", ics)
			self.assertNotIn("LOCATION:", ics)

	def test_a_failed_email_never_fails_the_booking(self):
		frappe.sendmail.side_effect = frappe.OutgoingEmailError("no outgoing account")
		with patch.object(frappe, "log_error") as log_error:
			response = self._book("2030-01-07T05:00:00Z")
		self.assertEqual(response.status_code, 201)
		self.assertIn("booked email", log_error.call_args.kwargs["title"])


class TestForgotPassword(IntegrationTestCase):
	def test_returns_202_when_email_cannot_be_sent(self):
		with (
			patch.object(_core, "_check_rate_limit"),
			patch.object(auth, "_growthx_user", return_value="Administrator"),
			patch("frappe.sendmail", side_effect=frappe.OutgoingEmailError("no outgoing account")),
		):
			response = _call(auth.forgot_password, {"email": f"someone@{EMAIL_DOMAIN}"})
		self.assertEqual(response.status_code, 202)
		self.assertEqual(_json(response), {"ok": True})
