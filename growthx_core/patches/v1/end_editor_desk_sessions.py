"""Content editors no longer sign in to Core desk (growthx_core.desk_access). End the desk sessions they
opened before: every Frappe session of every content-editor-only user, enabled or disabled. Anyone who
also has an admin, partner or customer role, or is a System Manager, keeps theirs."""

import frappe

from growthx_core import desk_access, tokens


def execute():
	editors = frappe.get_all(
		"Has Role",
		filters={"role": tokens.CONTENT_EDITOR_ROLE, "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	ended = sum(desk_access.end_sessions(user) for user in editors)
	print(f"Ended {ended} content editor desk session(s).")
