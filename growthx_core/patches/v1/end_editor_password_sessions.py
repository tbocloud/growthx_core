"""Content editors now sign in to the /content portal with a password and an authenticator-app code.
End the portal sessions a password alone opened: revoke the active tokens of every content-editor-only
user, enabled or disabled. Anyone who also has an admin, partner or customer role keeps theirs."""

import frappe

from growthx_core import tokens


def execute():
	editors = frappe.get_all(
		"Has Role",
		filters={"role": tokens.CONTENT_EDITOR_ROLE, "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	revoked = sum(tokens.revoke_all(user) for user in editors if tokens.content_editor_only(user))
	print(f"Revoked {revoked} content editor token(s).")
