"""Find or create the tboindia Customer for a GrowthX account (spec section 6, step 2).

A matched customer is never written to. Anything uncertain stops with `ambiguous_customer`. A customer we created (marked in
`customer_details`) that lost its Address or Contact to a partial failure gets them added.

A client billed outside India (Core's billing details) is created as a Company with GST category Overseas and its
tax ID, in territory Rest Of The World, with an Overseas address in its country, as in Core.

A client whose billing crossed India's border (to or from another country) needs its tboindia customer to follow:
tboindia's India Compliance refuses an export order (place of supply 96-Other Countries) for an Indian address,
and an order with GST for an Overseas one. Our own customer gets a new primary Address from Core's billing details
(the old one is kept, no longer primary) and its GST category, tax ID and territory. A matched customer that isn't
ours is never written to: the sale stops with `customer_country_mismatch`, before anything is written, for a person
to fix in tboindia. So does a sale for our own customer while Core's billing details are incomplete (the order
follows its address in tboindia). A sale for a new customer or our own one whose Core billing details crossed the
border since the payment (the sale's side is decided when the payment is queued) stops the same way, before anything
is written; then nothing in tboindia is wrong, and the person deals with the payment. A change within India (state,
GSTIN) is left as before: the order follows tboindia's address."""

from growthx_core.billing import billing_details
from growthx_core.billing.tboindia.client import TboindiaError

REGISTERED = "Registered Regular"
UNREGISTERED = "Unregistered"
OVERSEAS = "Overseas"
TERRITORY_INDIA = "India"
TERRITORY_ABROAD = "Rest Of The World"
LIMIT = 50


def _customers_by_gstin(client, gstin):
	rows = client.find("Customer", [["gstin", "=", gstin]], ["name"], limit=LIMIT)
	return {r["name"] for r in rows}


def _customers_by_address_gstin(client, gstin):
	rows = client.find(
		"Address",
		[["Address", "gstin", "=", gstin], ["Dynamic Link", "link_doctype", "=", "Customer"]],
		["name", "`tabDynamic Link`.link_name as customer"],
		limit=LIMIT,
	)
	return {r["customer"] for r in rows if r.get("customer")}


def _customers_by_field(client, field, email):
	rows = client.find("Customer", [[field, "=", email]], ["name"], limit=LIMIT)
	return {r["name"] for r in rows}


def _customers_by_contact_email(client, email):
	rows = client.find(
		"Contact",
		[["Contact", "email_id", "=", email], ["Dynamic Link", "link_doctype", "=", "Customer"]],
		["name", "`tabDynamic Link`.link_name as customer"],
		limit=LIMIT,
	)
	return {r["customer"] for r in rows if r.get("customer")}


def _customers_by_name(client, customer_name):
	rows = client.find("Customer", [["customer_name", "=", customer_name]], ["name"], limit=LIMIT)
	return {r["name"] for r in rows}


def _customer_info(client, name):
	rows = client.find(
		"Customer", [["name", "=", name]], ["name", "gstin", "customer_details", "gst_category"], limit=1
	)
	return rows[0] if rows else {}


def _linked(client, doctype, customer):
	rows = client.find(
		doctype,
		[["Dynamic Link", "link_doctype", "=", "Customer"], ["Dynamic Link", "link_name", "=", customer]],
		["name"],
		limit=1,
	)
	return bool(rows)


def _marker(account):
	return f"Created by GrowthX Core for account {account.name}"


def _one(names, what):
	if len(names) > 1:
		raise TboindiaError("ambiguous_customer", f"{what} matches {len(names)} customers")
	return next(iter(names), None)


def _by_gstin(client, gstin):
	return _one(_customers_by_gstin(client, gstin) | _customers_by_address_gstin(client, gstin), "GSTIN")


def _check_gstin(theirs, gstin):
	theirs = (theirs or "").strip().upper()
	if gstin and theirs and theirs != gstin:
		raise TboindiaError("ambiguous_customer", "the matched customer has a different GSTIN")


def _ours(client, marker, gstin):
	rows = client.find("Customer", [["customer_details", "=", marker]], ["name", "gstin"], limit=LIMIT)
	if len(rows) > 1:
		raise TboindiaError("ambiguous_customer", "several customers carry this account's marker")
	if not rows:
		return None
	_check_gstin(rows[0].get("gstin"), gstin)
	return rows[0]["name"]


def _by_email(client, email, gstin):
	names = _customers_by_contact_email(client, email)
	for field in ("email_id", "custom_customer_email"):
		names |= _customers_by_field(client, field, email)
	name = _one(names, "email")
	if name is not None:
		_check_gstin(_customer_info(client, name).get("gstin"), gstin)
	return name


def _by_name(client, account, label):
	names = set()
	for candidate in {label, account.account_name}:
		names |= _customers_by_name(client, candidate)
	if names:
		raise TboindiaError("ambiguous_customer", f"a customer is already named {label!r}")


def _overseas(details) -> bool:
	"""Core bills the client outside India (an export of services, without GST)."""
	country = (details.get("address") or {}).get("country") or billing_details.COUNTRY
	return bool(details.get("complete")) and country != billing_details.COUNTRY


def _primary_address(client, customer):
	"""The customer's address an order is for, as ERPNext picks it: the primary one, else the one it has."""
	rows = client.find(
		"Address",
		[["Dynamic Link", "link_doctype", "=", "Customer"], ["Dynamic Link", "link_name", "=", customer]],
		["name", "country", "gst_category", "is_primary_address", "disabled"],
		limit=LIMIT,
	)
	rows = [r for r in rows if not r.get("disabled")]
	return next((r for r in rows if r.get("is_primary_address")), rows[0] if rows else None)


def _abroad(address) -> bool:
	"""A tboindia Address outside India (or Overseas, as India Compliance requires of one)."""
	country = address.get("country") or billing_details.COUNTRY
	return country != billing_details.COUNTRY or address.get("gst_category") == OVERSEAS


def _align(client, name, details, gstin, dry_run):
	"""Our customer, when Core bills the client on the other side of India's border than its tboindia primary
	address (or GST category) says: a new primary Address from Core's details, then the Customer's GST category,
	tax ID (none in India), GSTIN and territory. Each step is checked again on a retry after a partial failure."""
	if dry_run or not details.get("complete"):
		return
	overseas = _overseas(details)
	category = _category(details, gstin)
	address = _primary_address(client, name)
	if address and _abroad(address) != overseas:
		client.update("Address", address["name"], {"is_primary_address": 0})
		client.insert(_address_doc(name, details, category, gstin))
	if (_customer_info(client, name).get("gst_category") == OVERSEAS) != overseas:
		client.update(
			"Customer",
			name,
			{
				"gst_category": category,
				"gstin": gstin,
				"tax_id": details.get("taxId") if overseas else None,
				"territory": TERRITORY_ABROAD if overseas else TERRITORY_INDIA,
			},
		)


def _check_country(name, label, abroad, export):
	"""The sale (an export or not) and the customer's address must be on the same side of India's border:
	tboindia's India Compliance would refuse the order. `abroad`: the customer's address is outside India."""
	if export is None or abroad == export:
		return
	where = "another country" if abroad else "India"
	sale = "outside India" if export else "in India"
	raise TboindiaError(
		"customer_country_mismatch",
		f"{name} in tboindia has an address in {where}; Core bills {label} {sale}",
	)


def _check_details(label, details, export, name=None):
	"""A new customer, or our own one with complete details, follows Core's billing details, which must be on
	the side of India's border the sale was decided on when the payment was queued (`export`): else they changed
	since the payment. Checked before anything is written to tboindia. `name`: our customer, left as it is."""
	if export is None or _overseas(details) == export:
		return
	now, then = ("in India", "outside India") if export else ("outside India", "in India")
	ours = f"; {name} in tboindia left as it is" if name else ""
	raise TboindiaError(
		"customer_country_mismatch",
		f"Core's billing details for {label} changed since the payment: Core now bills {label} {now}, but"
		f" billed this payment {then}{ours}",
	)


def _theirs_abroad(client, name) -> bool:
	address = _primary_address(client, name)
	if address:
		return _abroad(address)
	return _customer_info(client, name).get("gst_category") == OVERSEAS


def _category(details, gstin):
	if _overseas(details):
		return OVERSEAS
	return REGISTERED if gstin else UNREGISTERED


def _address_doc(customer, details, category, gstin):
	a = details["address"]
	address = {
		"doctype": "Address",
		"address_type": "Billing",
		"is_primary_address": 1,
		"address_line1": a["addressLine1"],
		"address_line2": a.get("addressLine2"),
		"city": a["city"],
		"state": a["state"],
		"pincode": a["pincode"],
		"country": a.get("country") or billing_details.COUNTRY,
		"gst_category": category,
		"links": [{"link_doctype": "Customer", "link_name": customer}],
	}
	if gstin:
		address["gstin"] = gstin
	return address


def _contact_doc(customer, label, email):
	return {
		"doctype": "Contact",
		"first_name": label,
		"email_ids": [{"email_id": email, "is_primary": 1}],
		"links": [{"link_doctype": "Customer", "link_name": customer}],
	}


def _complete(client, name, label, email, details, gstin, dry_run):
	"""Add the Address and Contact a partial create left out. Never touches the Customer."""
	if dry_run:
		return
	category = _category(details, gstin)
	if details.get("complete") and not _linked(client, "Address", name):
		client.insert(_address_doc(name, details, category, gstin))
	if email and not _linked(client, "Contact", name):
		client.insert(_contact_doc(name, label, email))


def _create(client, account, label, email, details, gstin):
	category = _category(details, gstin)
	overseas = category == OVERSEAS
	customer = {
		"doctype": "Customer",
		"customer_name": label,
		"customer_type": "Company" if gstin or overseas else "Individual",
		"customer_group": "Commercial",
		"territory": TERRITORY_ABROAD if overseas else TERRITORY_INDIA,
		"gst_category": category,
		"customer_details": _marker(account),
	}
	if gstin:
		customer["gstin"] = gstin
	if overseas and details.get("taxId"):
		customer["tax_id"] = details["taxId"]
	if email:
		customer["custom_customer_email"] = email
	name = client.insert(customer)["name"]
	_complete(client, name, label, email, details, gstin, False)
	return name


def resolve_customer(client, account, dry_run, export=None):
	"""(tboindia Customer name, created?). In a dry run, (None, True) where it would create. `export`: the sale
	is an export (no GST), or not; its customer's address must be on the same side of India's border, and so must
	Core's billing details where the customer follows them (a new one, or ours with complete details). Checked
	before anything is written (`customer_country_mismatch` otherwise). None: not checked."""
	details = billing_details.get(account)
	label = details.get("billingName") or account.account_name
	gstin = (details.get("gstin") or "").strip().upper() or None
	email = (account.contact_email or "").strip().lower() or None
	marker = _marker(account)

	name = _ours(client, marker, gstin)
	if name:  # checked first, written after
		if details.get("complete"):  # _align moves it to Core's billing details: they must match the sale
			_check_details(label, details, export, name)
		else:  # its address in tboindia, which neither _complete nor _align changes without complete details
			_check_country(name, label, _theirs_abroad(client, name), export)
		_complete(client, name, label, email, details, gstin, dry_run)
		_align(client, name, details, gstin, dry_run)
		return name, False
	name = _by_gstin(client, gstin) if gstin else None
	if name is None and email:
		name = _by_email(client, email, gstin)
	if name:
		_check_country(name, label, _theirs_abroad(client, name), export)
		return name, False
	_by_name(client, account, label)
	_check_details(label, details, export)
	if dry_run:
		return None, True
	return _create(client, account, label, email, details, gstin), True
