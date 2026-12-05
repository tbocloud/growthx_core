"""Find or create the tboindia Customer for a GrowthX account (spec section 6, step 2).

A matched customer is never written to. Anything uncertain stops with `ambiguous_customer`. A customer we created (marked in
`customer_details`) that lost its Address or Contact to a partial failure gets them added, nothing else.

A client billed outside India (Core's billing details) is created as a Company with GST category Overseas and its
tax ID, in territory Rest Of The World, with an Overseas address in its country, as in Core."""

from growthx_core.billing import billing_details
from growthx_core.billing.tboindia.client import TboindiaError

REGISTERED = "Registered Regular"
UNREGISTERED = "Unregistered"
OVERSEAS = "Overseas"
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
	rows = client.find("Customer", [["name", "=", name]], ["name", "gstin", "customer_details"], limit=1)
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
		"territory": "Rest Of The World" if overseas else "India",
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


def resolve_customer(client, account, dry_run):
	"""(tboindia Customer name, created?). In a dry run, (None, True) where it would create."""
	details = billing_details.get(account)
	label = details.get("billingName") or account.account_name
	gstin = (details.get("gstin") or "").strip().upper() or None
	email = (account.contact_email or "").strip().lower() or None
	marker = _marker(account)

	name = _ours(client, marker, gstin)
	if name:
		_complete(client, name, label, email, details, gstin, dry_run)
		return name, False
	name = _by_gstin(client, gstin) if gstin else None
	if name is None and email:
		name = _by_email(client, email, gstin)
	if name:
		return name, False
	_by_name(client, account, label)
	if dry_run:
		return None, True
	return _create(client, account, label, email, details, gstin), True
