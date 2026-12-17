"""Content editors no longer sign in to Core desk (growthx_core.desk_access). End the desk sessions they
opened before: every Frappe session of every content-editor-only user, enabled or disabled. Anyone who
also has an admin, partner or customer role keeps theirs."""

import frappe
from frappe.sessions import delete_session

from growthx_core import tokens


def execute():
	editors = frappe.get_all(
		"Has Role",
		filters={"role": tokens.CONTENT_EDITOR_ROLE, "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	sessions = frappe.qb.DocType("Sessions")
	ended = 0
	for user in editors:
		if not tokens.content_editor_only(user):
			continue
		for sid in (
			frappe.qb.from_(sessions).select(sessions.sid).where(sessions.user == user).run(pluck=True)
		):
			delete_session(sid, user=user, reason="Content editors sign in on the content portal")
			ended += 1
	print(f"Ended {ended} content editor desk session(s).")
