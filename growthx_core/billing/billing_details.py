"""A customer's billing details for GST tax invoices (customer.billing_details / update_billing_details).

Stored in ERPNext, where India Compliance reads them for the invoice:
- an Address of type Billing linked to the account's Customer: the billing name (address_title), the
  address, state and PIN, the country, and the GSTIN with its GST category;
- the Customer's own gstin and gst_category (Registered Regular with a GSTIN, Unregistered without),
  and its customer_name: the billing name, which ERPNext copies onto each invoice as it's made.

`billingName` null means the account's company name (account_name); it is stored as the address
title either way, and read back as null when it equals the company name.

`country` is a name from ERPNext's Country list; absent or null means India, so a request without it
is an Indian address as before. Outside India the client is invoiced for an export of services, without
GST (billing.tax_invoice): the address takes a free-text region (`state`) and postal code (`pincode`),
both optional, and no GSTIN; the Address and the Customer get GST category Overseas, and the optional
tax ID (VAT/TRN, `taxId`) goes on the Customer's standard tax_id, which ERPNext copies onto each invoice.
Back in India, the tax ID is cleared.

Billing outside India opens with the LUT: saving another country needs the LUT an export invoice needs
(GX Billing Settings' ARN for this financial year, billing.tax_invoice.lut). Without it the save is refused
(503 payment_unavailable, "Billing outside India isn't available yet."), so no overseas details exist before
go-live, whoever saves them (the customer, or the admin's add_direct_site).
"""

import re

import frappe

from growthx_core import brands
from growthx_core.api.v1._core import ApiError, validation_error

COUNTRY = "India"
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")
PINCODE_RE = re.compile(r"^[1-9][0-9]{5}$")
# Outside India: a tax ID (VAT/TRN) and a postal code are letters, digits, spaces and hyphens.
TAX_ID_RE = POSTAL_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 -]*$")
TAX_ID_MAX, POSTAL_CODE_MAX = 30, 20
MAX = 140
REGISTERED, UNREGISTERED, OVERSEAS = "Registered Regular", "Unregistered", "Overseas"


def available() -> bool:
	return "india_compliance" in frappe.get_installed_apps()


def unavailable() -> ApiError:
	frappe.log_error(
		title="GrowthX: billing details need India Compliance",
		message="india_compliance isn't installed on this site",
		defer_insert=True,
	)
	return ApiError(
		503, "payment_unavailable", "Billing details can't be saved right now. Please try again later."
	)


def states() -> dict[str, str]:
	"""State or union territory -> its GST code, as India Compliance names them (India only)."""
	from india_compliance.gst_india.constants import STATE_NUMBERS

	return {k: v for k, v in STATE_NUMBERS.items() if k not in ("Other Countries", "Other Territory")}


def address_name(customer: str | None) -> str | None:
	"""The customer's billing Address (the primary one if there are several)."""
	if not customer:
		return None
	rows = frappe.get_all(
		"Address",
		filters=[
			["Dynamic Link", "link_doctype", "=", "Customer"],
			["Dynamic Link", "link_name", "=", customer],
			["Address", "address_type", "=", "Billing"],
			["Address", "disabled", "=", 0],
		],
		fields=["name", "is_primary_address"],
		order_by="is_primary_address desc, creation asc",
		limit=1,
	)
	return rows[0].name if rows else None


def is_complete(account) -> bool:
	return bool(available() and address_name(account.customer))


def is_export(customer: str | None) -> bool:
	"""The customer's billing address is outside India: they are invoiced for an export of services."""
	name = address_name(customer)
	return bool(name) and (frappe.db.get_value("Address", name, "country") or COUNTRY) != COUNTRY


def export_customers(customers) -> set[str]:
	"""is_export for many customers at once: those of `customers` billed outside India."""
	from frappe.query_builder import DocType, Order

	customers = list({c for c in customers or () if c})
	if not customers:
		return set()
	address, link = DocType("Address"), DocType("Dynamic Link")
	rows = (
		frappe.qb.from_(address)
		.join(link)
		.on(link.parent == address.name)
		.select(link.link_name.as_("customer"), address.country)
		.where((link.parenttype == "Address") & (link.link_doctype == "Customer"))
		.where(link.link_name.isin(customers))
		.where((address.address_type == "Billing") & (address.disabled == 0))
		.orderby(address.is_primary_address, order=Order.desc)
		.orderby(address.creation)
	).run(as_dict=True)
	first = {}  # the address address_name() picks
	for row in rows:
		first.setdefault(row.customer, row.country)
	return {customer for customer, country in first.items() if (country or COUNTRY) != COUNTRY}


def get(account) -> dict:
	name = address_name(account.customer) if available() else None
	if not name:
		return {
			"complete": False,
			"billingName": None,
			"address": None,
			"gstin": None,
			"gstCategory": None,
			"taxId": None,
		}
	a = frappe.get_doc("Address", name)
	billing_name = a.address_title if a.address_title != account.account_name else None
	country = a.country or COUNTRY
	if country != COUNTRY:
		return {
			"complete": True,
			"billingName": billing_name,
			"address": {
				"addressLine1": a.address_line1,
				"addressLine2": a.address_line2 or None,
				"city": a.city,
				"state": a.state or None,
				"pincode": a.pincode or None,
				"country": country,
			},
			"gstin": None,
			"gstCategory": "overseas",
			"taxId": frappe.db.get_value("Customer", account.customer, "tax_id") or None,
		}
	return {
		"complete": True,
		"billingName": billing_name,
		"address": {
			"addressLine1": a.address_line1,
			"addressLine2": a.address_line2 or None,
			"city": a.city,
			"state": a.state,
			"pincode": a.pincode,
			"country": COUNTRY,
		},
		"gstin": a.gstin or None,
		"gstCategory": "registered" if a.gstin else "unregistered",
		"taxId": None,
	}


def save(account, data: dict) -> dict:
	"""Validate and store the details; returns get(). The caller ensures the Customer exists."""
	values = _validate(data, seller=_seller_name(account.name))
	billing_name = values.pop("billing_name") or account.account_name
	country = values.pop("country")
	tax_id = values.pop("tax_id")
	if country != COUNTRY:
		_require_lut()
	if country == COUNTRY:
		gst_category = REGISTERED if values["gstin"] else UNREGISTERED
	else:
		gst_category = OVERSEAS
	fields = {
		"address_title": billing_name,
		"address_type": "Billing",
		"country": country,
		"gst_category": gst_category,
		"is_primary_address": 1,
		**values,
	}
	from growthx_core.billing.payu import _as_administrator

	# ERPNext's own hooks (e.g. Customer.on_update) check the session user's permissions; customers
	# have none in ERPNext.
	with _as_administrator():
		if country != COUNTRY:
			_address_template(country)
		name = address_name(account.customer)
		if name:
			doc = frappe.get_doc("Address", name)
			doc.update(fields)
			doc.save(ignore_permissions=True)
		else:
			doc = frappe.get_doc(
				{
					"doctype": "Address",
					**fields,
					"links": [{"link_doctype": "Customer", "link_name": account.customer}],
				}
			).insert(ignore_permissions=True)

		customer = frappe.get_doc("Customer", account.customer)
		if country != COUNTRY or customer.gst_category == OVERSEAS:
			# The tax ID is the overseas client's; back in India it's cleared. (An Indian customer's own,
			# set in the desk, is left as it is.)
			customer.tax_id = tax_id
		customer.update(
			{
				"customer_name": billing_name,
				"gstin": values["gstin"],
				"gst_category": gst_category,
				"customer_primary_address": doc.name,
			}
		)
		customer.save(ignore_permissions=True)
	return get(account)


def _require_lut():
	"""Billing outside India needs the LUT its invoices need (tax_invoice.lut): 503 without it."""
	from growthx_core.billing import payu, tax_invoice

	company = frappe.conf.get("growthx_company") or frappe.defaults.get_global_default("company")
	try:
		tax_invoice.lut(company)
	except payu.Unavailable as e:
		frappe.log_error(
			title="GrowthX: billing outside India isn't available", message=str(e), defer_insert=True
		)
		raise ApiError(503, "payment_unavailable", "Billing outside India isn't available yet.") from None


def _address_template(country: str):
	"""ERPNext prints an address with its country's Address Template, else the default one, India
	Compliance's: that leaves out the region of an address outside India and calls its postal code a PIN
	code. A country without its own gets Frappe's standard template (the lines, city, region, postal code
	and country)."""
	from frappe.contacts.doctype.address_template.address_template import get_default_address_template

	if frappe.db.exists("Address Template", country):
		return
	doc = frappe.get_doc(
		{
			"doctype": "Address Template",
			"country": country,
			"is_default": 0,
			# without the standard template's empty line after the country (for phone, fax and email: none)
			"template": get_default_address_template().replace(
				"{{ country }}<br>\n<br>\n", "{{ country }}<br>\n"
			),
		}
	)
	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True  # Frappe's note when it makes a site's first template the default
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		pass  # another request made it meanwhile
	finally:
		frappe.flags.mute_messages = muted


def _validate(data: dict, seller: str = "GrowthX") -> dict:
	"""Every field's problem at once, as 422 validation_failed with `fields`. `seller` names us in the
	message for our own GSTIN (_seller_name)."""
	errors = {}

	def text(key, label, required):
		value = data.get(key)
		if value is None or (isinstance(value, str) and not value.strip()):
			if required:
				errors[key] = f"{label} is required."
			return None
		if not isinstance(value, str):
			errors[key] = f"{label} must be text."
			return None
		value = " ".join(value.split())
		if len(value) > MAX:
			errors[key] = f"{label} must be at most {MAX} characters."
		elif any(c in value for c in "<>"):
			errors[key] = f"{label} can't contain < or >."
		return value

	country = _country(data.get("country"), errors)
	billing_name = text("billingName", "Name on invoice", False)
	line1 = text("addressLine1", "Address", True)
	line2 = text("addressLine2", "Address line 2", False)
	city = text("city", "City", True)
	common = {
		"billing_name": billing_name,
		"country": country,
		"address_line1": line1,
		"address_line2": line2,
		"city": city,
	}
	if country is None:  # not one from the list: the rest depends on it
		raise validation_error(errors)
	if country != COUNTRY:
		values = _validate_overseas(data, errors, text)
		if errors:
			raise validation_error(errors)
		return {**common, **values}

	state = data.get("state")
	gst_states = states()
	if state not in gst_states:
		errors["state"] = "Choose a state or union territory from the list."
		state = None

	pincode = data.get("pincode")
	if not isinstance(pincode, str) or not PINCODE_RE.match(pincode):
		errors["pincode"] = "Enter the 6-digit PIN code."
	elif state and not _pincode_in_state(pincode, state):
		errors["pincode"] = f"PIN code {pincode} isn't in {state}."

	gstin = data.get("gstin")
	if gstin is not None:
		if not isinstance(gstin, str) or not GSTIN_RE.match(gstin):
			errors["gstin"] = "Enter the 15-character GSTIN in capitals, without spaces."
		elif problem := _gstin_problem(gstin):
			errors["gstin"] = problem
		elif gstin == _seller_gstin():
			# India Compliance won't invoice a company's own GSTIN
			errors["gstin"] = f"This is {seller}'s own GSTIN. Enter your company's GSTIN, or leave it empty."
		elif state and gstin[:2] != gst_states[state]:
			registered_in = next((s for s, code in gst_states.items() if code == gstin[:2]), None)
			errors["gstin"] = (
				f"This GSTIN is registered in {registered_in}, not {state}."
				if registered_in
				else f"This GSTIN isn't registered in {state}."
			)

	if not _blank(data.get("taxId")):
		errors["taxId"] = (
			"A tax ID is only for an address outside India. Enter a GSTIN instead, or leave it empty."
		)

	if errors:
		raise validation_error(errors)
	return {**common, "state": state, "pincode": pincode, "gstin": gstin, "tax_id": None}


def _country(value, errors: dict) -> str | None:
	"""The country as ERPNext's Country list names it; absent or null is India. None (with the error) if it
	isn't one."""
	if value is None:
		return COUNTRY
	name = isinstance(value, str) and value.strip() and frappe.db.get_value("Country", value.strip())
	if not name:
		errors["country"] = "Choose a country from the list."
		return None
	return name


def _validate_overseas(data: dict, errors: dict, text) -> dict:
	"""An address outside India: an optional free-text region and postal code, an optional tax ID, and no
	GSTIN."""
	region = text("state", "Region or state", False)
	postal_code = _code(data, "pincode", "postal code", POSTAL_CODE_MAX, POSTAL_CODE_RE, errors)
	tax_id = _code(data, "taxId", "tax ID", TAX_ID_MAX, TAX_ID_RE, errors)
	if not _blank(data.get("gstin")):
		errors["gstin"] = "A GSTIN is only for an address in India. Leave it empty."
	return {"state": region, "pincode": postal_code, "gstin": None, "tax_id": tax_id}


def _code(data: dict, key: str, label: str, max_length: int, pattern, errors: dict) -> str | None:
	"""An optional tax ID or postal code, its spaces evened out."""
	value = data.get(key)
	if _blank(value):
		return None
	value = " ".join(value.split()) if isinstance(value, str) else None
	if not value or len(value) > max_length or not pattern.match(value):
		errors[key] = (
			f"Enter the {label} with letters, digits, spaces and hyphens only, at most {max_length} characters."
		)
		return None
	return value


def _blank(value) -> bool:
	return value is None or (isinstance(value, str) and not value.strip())


def _pincode_in_state(pincode: str, state: str) -> bool:
	from india_compliance.gst_india.constants import STATE_PINCODE_MAPPING

	ranges = STATE_PINCODE_MAPPING.get(state)
	if not ranges:
		return True
	if isinstance(ranges[0], int):
		ranges = (ranges,)
	first = int(pincode[:3])
	return any(low <= first <= high for low, high in ranges)


def _seller_name(account: str) -> str:
	"""Who we are to the account: GrowthX (the text as before), or its brand's name for a Team Back Office
	account."""
	brand = brands.account_brand(account)
	return "GrowthX" if brand == "growthx" else brands.settings(brand).display_name


def _seller_gstin() -> str:
	from growthx_core.setup import gst

	return gst.SELLER.gstin


def _gstin_problem(gstin: str) -> str | None:
	"""India Compliance's checks: the check digit, and the format of a regular registration."""
	from india_compliance.gst_india.utils import validate_gst_category, validate_gstin

	for check in (lambda: validate_gstin(gstin), lambda: validate_gst_category(REGISTERED, gstin)):
		try:
			check()
		except frappe.ValidationError:
			frappe.clear_messages()
			return "This isn't a valid GSTIN. Check it for typing mistakes."
	return None
