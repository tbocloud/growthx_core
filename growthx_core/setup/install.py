"""Site settings GrowthX Core needs, applied on install and after every migrate.

Email: Frappe adds "Sent via ERPNext" (a link to frappe.io/erpnext) under every email. It's a
white-label leak, and the outside link makes spam filters treat GrowthX mail as phishing (DevOps,
28 Oct 2026). Customer sites get the same from growthx_theme.

The footer line is the sending Email Account's own `footer`, one per account (GrowthX, Team Back Office), not
System Settings → Email Footer Address, which goes under every email whichever account sends it.
move_footer_to_email_account() moves GrowthX's line from there to the default outgoing account.
"""

import frappe
from frappe.utils import cint

from growthx_core import brands, website_content
from growthx_core.billing.doctype.gx_billing_settings import gx_billing_settings as billing_settings
from growthx_core.partners import program
from growthx_core.setup import defaults

# The GrowthX Email Account's footer line (move_footer_to_email_account).
EMAIL_FOOTER = "TBO GrowthX · https://tbogrowthx.com"


def after_install():
	apply_settings()
	# Renewal settings: their defaults stored (a patch does it on sites installed before them).
	billing_settings.fill_defaults()


def after_migrate():
	try:
		apply_settings()
	except Exception:
		# Never fail a deploy over this; the next migrate tries again.
		frappe.log_error(title="GrowthX Core settings could not be applied")


def apply_settings():
	# A Customer Group and Territory for sign-ups and partners (ERPNext's wizard may never have run).
	defaults.ensure_all()
	_set_system_setting("disable_standard_email_footer", 1)
	move_footer_to_email_account()
	_enable_two_factor()
	# SEO settings rows for the six marketing sites (website content).
	website_content.ensure_sites()
	# The published partner-program tiers, editable in GX Partner Program Settings.
	program.ensure_defaults()
	# The two GX Brand records (growthx, tbo), editable in the desk; tbo starts switched off.
	brands.ensure_brands()


def move_footer_to_email_account():
	"""GrowthX's footer line, from System Settings onto the default outgoing Email Account: the one Frappe sends
	with when no sender is given (EmailAccount.find_default_outgoing), so every GrowthX email. Frappe renders
	the account's footer and then System Settings' (email_body.get_footer), so GrowthX emails read the same,
	and a Team Back Office email no longer carries GrowthX's line.

	Only our line moves: a System Settings footer someone else set stays. An account's own footer is kept, with
	our line added under it. System Settings is cleared only once the account has the line; until a default
	outgoing account exists nothing changes. Runs from patches/v1/footer_to_email_account and after every
	migrate, so it completes on the first migrate after such an account appears. Running it again changes
	nothing."""
	if frappe.db.get_single_value("System Settings", "email_footer_address") != EMAIL_FOOTER:
		return
	account = frappe.db.get_value(
		"Email Account", {"enable_outgoing": 1, "default_outgoing": 1}, ["name", "footer"], as_dict=True
	)
	if not account:
		print(
			"GrowthX email footer: left in System Settings, as there is no default outgoing Email Account"
			" to move it to yet."
		)
		return
	footer = account.footer or ""
	if EMAIL_FOOTER not in footer:
		# A block of its own, so it is a separate line under the account's footer (which may be HTML).
		footer = f"{footer}<div>{EMAIL_FOOTER}</div>" if footer.strip() else EMAIL_FOOTER
		frappe.db.set_value("Email Account", account.name, "footer", footer)
	_set_system_setting("email_footer_address", "")
	if not cint(frappe.db.get_single_value("System Settings", "disable_standard_email_footer")):
		_set_system_setting("disable_standard_email_footer", 1)


def _enable_two_factor():
	"""Two-factor login (authenticator app) for roles with "Two Factor Authentication" ticked, which
	is only GrowthX Content Editor (role fixture). An account with no other GrowthX role never signs in
	to desk (growthx_core.desk_access); its authenticator secret is the /content portal's code
	(auth.login_code). Users without such a role sign in as before. Re-applied on every migrate."""
	_set_system_setting("enable_two_factor_auth", 1)
	_set_system_setting("two_factor_method", "OTP App")
	if not frappe.db.get_single_value("System Settings", "otp_issuer_name"):
		_set_system_setting("otp_issuer_name", "TBO GrowthX Core")


def _set_system_setting(field: str, value):
	"""Email reads these from the site's defaults, which only saving System Settings updates."""
	frappe.db.set_single_value("System Settings", field, value)
	frappe.db.set_default(field, value)
