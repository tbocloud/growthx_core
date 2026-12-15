"""GrowthX's email footer line moves from System Settings to the default outgoing Email Account.

System Settings → Email Footer Address goes under every email, whichever Email Account sends it, so a Team
Back Office email would carry "TBO GrowthX · https://tbogrowthx.com". Frappe also puts the sending account's
own `footer` there (email_body.get_footer), so the line moves onto the default outgoing account: GrowthX
emails read the same, and each account carries its own line (the Team Back Office account gets its own).

Only our line moves: a footer someone else set in System Settings stays. With no default outgoing account to
move it to, nothing changes. An account's own footer, if it has one, is kept."""

import frappe
from frappe.utils import cint

from growthx_core.setup.install import EMAIL_FOOTER, _set_system_setting


def execute():
	if frappe.db.get_single_value("System Settings", "email_footer_address") != EMAIL_FOOTER:
		return
	# The account Frappe sends with when no sender is given (EmailAccount.find_default_outgoing).
	account = frappe.db.get_value(
		"Email Account", {"enable_outgoing": 1, "default_outgoing": 1}, ["name", "footer"], as_dict=True
	)
	if not account:
		return
	if not (account.footer or "").strip():
		frappe.db.set_value("Email Account", account.name, "footer", EMAIL_FOOTER)
	_set_system_setting("email_footer_address", "")
	if not cint(frappe.db.get_single_value("System Settings", "disable_standard_email_footer")):
		_set_system_setting("disable_standard_email_footer", 1)
