"""Brands: `growthx` (the default) and `tbo` (Team Back Office, the portal for ERPNext Direct customers).

Each brand has one GX Brand record (its names, links, sender and invoice settings); `settings()` reads it
with each brand's fallbacks filled in. A brand has two names: `display_name`, the company (Team Back Office:
the sender, support, invoices, the portal), and `product_name`, what the customer pays for (TBO Cloud: "Your
TBO Cloud plan ..."). An account's brand is never stored: `account_brand()` works it out from the account's
sites each time.

The switch: while the `tbo` record's `enabled` is 0 (the default), every account is `growthx`, so
everything behaves exactly as before.
"""

import frappe
from frappe.utils import cint

from growthx_core.api.v1._core import ROLE_MAP, validation_error

BRANDS = ("growthx", "tbo")
GROWTHX_PRINT_FORMAT = "GrowthX Tax Invoice"
TBO_PRINT_FORMAT = "Team Back Office Tax Invoice"

# Sales Invoice's gx_brand: the brand an invoice is issued under (payu._make_invoice). Its print format follows
# it for good (tax_invoice.print_format_for); empty, on invoices from before brands, means growthx.
INVOICE_BRAND_FIELD = {
	"fieldname": "gx_brand",
	"label": "Brand",
	"fieldtype": "Select",
	"options": "\n".join(BRANDS),
	"read_only": 1,
	"print_hide": 1,
	"insert_after": "naming_series",
	"description": "Set by Core when it issues the invoice; picks its print format. Empty: growthx.",
}

# What ensure_brands() inserts for a brand that has no record yet.
SEEDS = {
	"growthx": {"enabled": 1, "display_name": "GrowthX", "print_format": GROWTHX_PRINT_FORMAT},
	"tbo": {
		"enabled": 0,
		"display_name": "Team Back Office",
		"product_name": "TBO Cloud",
		"web_url": "https://portal.teambackoffice.com",
		"sender_email": "noreply@teambackoffice.com",
		"support_email": "support@teambackoffice.com",
		"logo_url": "https://portal.teambackoffice.com/brand/tbo-logo.png",
		"primary_color": "#17667f",
		"invoice_series": "TBO/.GXFY./.####",
		"privacy_url": "https://teambackoffice.com/privacy-policy",
		"company_url": "https://teambackoffice.com",
		"email_footer": "Team Back Office · https://teambackoffice.com",
		# Placeholders until the pages exist on teambackoffice.com.
		"terms_url": "https://teambackoffice.com/terms",
		"refund_url": "https://teambackoffice.com/refund-policy",
		# The email footer's social links (Arun, 16 Dec: Team Back Office only; GrowthX has none).
		"facebook_url": "https://www.facebook.com/teambackofficeinternational",
		"instagram_url": "https://www.instagram.com/team.backoffice/",
		"linkedin_url": "https://www.linkedin.com/company/81356413/",
	},
}

# The email footer's row of social links, in this order: (GX Brand field, the link's text). Only those set show.
SOCIAL_LINKS = (
	("facebook_url", "Facebook"),
	("instagram_url", "Instagram"),
	("linkedin_url", "LinkedIn"),
)

_TEXT_FIELDS = (
	"display_name",
	"product_name",
	"web_url",
	"sender_email",
	"support_email",
	"logo_url",
	"primary_color",
	"invoice_series",
	"print_format",
	"privacy_url",
	"company_url",
	"email_footer",
	"terms_url",
	"refund_url",
	"facebook_url",
	"instagram_url",
	"linkedin_url",
)


def normalize(value: str | None) -> str:
	"""A brand id from a request: None or "" is `growthx`; anything not in BRANDS is refused (422)."""
	if value is None or value == "":
		return "growthx"
	if isinstance(value, str) and value in BRANDS:
		return value
	raise validation_error({"brand": "Unknown brand."})


def tbo_enabled() -> bool:
	"""The switch (GX Brand `tbo` → Enabled)."""
	return bool(cint(frappe.db.get_value("GX Brand", "tbo", "enabled")))


def _brand_of(tenants) -> str:
	"""The account brand rule, for one account's GX Tenants (each with `product` and `status`). Live sites
	are those not archived. With live sites, `tbo` when every live site is Direct; with none, `tbo` when
	the account has sites and every one of them is Direct. Otherwise `growthx`."""
	from growthx_core import direct  # direct → accounts → runner → _serializers, which imports this module

	live = [t for t in tenants if t.status != "archived"]
	counted = live or tenants
	return "tbo" if counted and all(direct.is_direct_product(t.product) for t in counted) else "growthx"


def account_brand(account: str | None) -> str:
	"""The brand of a GX Account. `growthx` for no account, and always while the switch is off."""
	if not account or not tbo_enabled():
		return "growthx"
	return _brand_of(frappe.get_all("GX Tenant", {"account": account}, ["product", "status"]))


def account_brands(accounts) -> dict[str, str]:
	"""account_brand() for many accounts at once (one query, for the admin lists)."""
	names = list(dict.fromkeys(a for a in accounts if a))
	if not names or not tbo_enabled():
		return dict.fromkeys(names, "growthx")
	tenants = {name: [] for name in names}
	for t in frappe.get_all("GX Tenant", {"account": ("in", names)}, ["account", "product", "status"]):
		tenants[t.account].append(t)
	return {name: _brand_of(rows) for name, rows in tenants.items()}


# Holding any of these makes a user `growthx`, even one who also owns a tbo account: the portal never
# signs in staff, partners or content editors.
_NOT_PORTAL_ROLES = frozenset(name for role, name in ROLE_MAP.items() if role != "customer")


def user_brand(user: str) -> str:
	"""The brand of the customer's GX Account. Staff, partners and content editors are `growthx`, even
	if they are customers too. Everyone is `growthx` while the switch is off (nothing else is looked up)."""
	if not tbo_enabled():
		return "growthx"
	roles = set(frappe.get_roles(user))
	if ROLE_MAP["customer"] not in roles or roles & _NOT_PORTAL_ROLES:
		return "growthx"
	return account_brand(frappe.db.get_value("GX Account", {"user": user}, "name"))


def settings(brand: str) -> frappe._dict:
	"""The brand's GX Brand record with its fallbacks resolved. Empty fields are None. The social links
	(SOCIAL_LINKS) are the record's own for both brands, with no fallback: tbo is seeded with them, GrowthX has
	none."""
	brand = normalize(brand)
	row = frappe.db.get_value("GX Brand", brand, ["enabled", *_TEXT_FIELDS], as_dict=True) or frappe._dict()
	values = frappe._dict({field: (row.get(field) or "").strip() or None for field in _TEXT_FIELDS})
	values.brand = brand
	values.enabled = bool(cint(row.get("enabled")))
	values.display_name = values.display_name or SEEDS[brand]["display_name"]
	if brand == "growthx":
		values.product_name = "GrowthX"  # GrowthX's emails as before: the record's field isn't used
		# support.py imports this module, so its constant is imported here, at call time.
		from growthx_core.support import SUPPORT_EMAIL

		values.web_url = values.web_url or frappe.conf.get("growthx_web_url") or frappe.utils.get_url()
		values.sender = None  # the default outgoing Email Account
		# Exactly support.support_inbox("growthx"), where GrowthX's support mail goes (the record's field isn't
		# used). That function never calls settings(), and this never calls it.
		values.support_email = frappe.conf.get("growthx_support_email") or SUPPORT_EMAIL
		values.print_format = values.print_format or GROWTHX_PRINT_FORMAT
		# The email footer's company link and line, as GrowthX's emails have always ended (portal R1); the
		# record's fields aren't used.
		values.company_url = "https://tbogrowthx.com"
		values.email_footer = "TBO GrowthX · https://tbogrowthx.com"
	else:
		values.product_name = values.product_name or SEEDS[brand]["product_name"]
		values.sender = f"{values.display_name} <{values.sender_email}>" if values.sender_email else None
		values.print_format = values.print_format or TBO_PRINT_FORMAT
		values.company_url = values.company_url or SEEDS[brand]["company_url"]
		values.email_footer = values.email_footer or SEEDS[brand]["email_footer"]
	if values.web_url:
		values.web_url = values.web_url.rstrip("/")
	return values


def sender(brand: str) -> str | None:
	"""The `sender` for frappe.sendmail: "Name <address>" for tbo; None for growthx, whose mail goes
	through the default outgoing Email Account as before."""
	return settings(brand).sender


def mail_kwargs(brand: str) -> dict:
	"""What frappe.sendmail needs, on top of today's arguments, for an email to a customer of the brand:
	nothing for growthx (the default outgoing Email Account, as before); for tbo, its sender and replies to its
	support inbox (support.support_inbox("tbo") is this same field)."""
	brand = normalize(brand)
	if brand == "growthx":
		return {}
	values = settings(brand)
	return {"sender": values.sender, "reply_to": values.support_email}


def ensure_brands() -> None:
	"""Insert the GX Brand records that are missing (install and every migrate). An existing record is
	never changed, so edits made in the desk stay; only tbo's print format is filled in while it is empty.
	Then Sales Invoice's gx_brand field, and each brand's invoice series as a naming-series option. Running
	it again changes nothing."""
	for brand in BRANDS:
		if not frappe.db.exists("GX Brand", brand):
			frappe.get_doc({"doctype": "GX Brand", "brand": brand, **SEEDS[brand]}).insert(
				ignore_permissions=True
			)
	if not frappe.db.get_value("GX Brand", "tbo", "print_format") and frappe.db.exists(
		"Print Format", TBO_PRINT_FORMAT
	):
		frappe.db.set_value("GX Brand", "tbo", "print_format", TBO_PRINT_FORMAT)
	ensure_invoice_brand_field()
	for brand in BRANDS:
		ensure_series(settings(brand).invoice_series)


def ensure_invoice_brand_field() -> None:
	"""Sales Invoice's gx_brand custom field (INVOICE_BRAND_FIELD). Left alone when it is already so."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields({"Sales Invoice": [INVOICE_BRAND_FIELD]})


def ensure_series(series: str | None) -> None:
	"""Make `series` one of Sales Invoice's naming-series options, added after the others, so Core can name
	invoices with it. The default (GX/.GXFY./.####, setup.gst) and the other options never change, and a
	series that is already an option changes nothing. Options are only ever added: after a brand's series
	changes, the old one stays, as do the invoices numbered with it."""
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	series = (series or "").strip()
	if not series:
		return
	options = frappe.get_meta("Sales Invoice").get_field("naming_series").options or ""
	if series in (option.strip() for option in options.split("\n")):
		return
	kept = options.rstrip("\n")  # every option as it is, in its order
	value = f"{kept}\n{series}" if kept.strip() else series
	make_property_setter("Sales Invoice", "naming_series", "options", value, "Text")
	frappe.clear_cache(doctype="Sales Invoice")
