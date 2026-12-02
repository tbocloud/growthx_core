"""Find or create the tboindia Customer for a GrowthX account (spec section 6, step 2).

A matched customer is never written to. Anything uncertain stops with `ambiguous_customer`."""

from growthx_core.billing import billing_details
from growthx_core.billing.tboindia.client import TboindiaError

REGISTERED = "Registered Regular"
UNREGISTERED = "Unregistered"


def _customers_by_gstin(client, gstin):
	rows = client.find("Customer", [["gstin", "=", gstin]], ["name", "gstin"])
	return {r["name"]: r.get("gstin") for r in rows}


def _customers_by_address_gstin(client, gstin):
	rows = client.find(
		"Address",
		[["Address", "gstin", "=", gstin], ["Dynamic Link", "link_doctype", "=", "Customer"]],
		["name", "`tabDynamic Link`.link_name as customer"],
	)
	return {r["customer"] for r in rows if r.get("customer")}


def _customers_by_field(client, field, email):
	rows = client.find("Customer", [[field, "=", email]], ["name", "gstin"])
	return {r["name"]: r.get("gstin") for r in rows}


def _customers_by_contact_email(client, email):
	rows = client.find(
		"Contact",
		[["Contact", "email_id", "=", email], ["Dynamic Link", "link_doctype", "=", "Customer"]],
		["name", "`tabDynamic Link`.link_name as customer"],
	)
	return {r["customer"] for r in rows if r.get("customer")}


def _customers_by_name(client, customer_name):
	rows = client.find("Customer", [["customer_name", "=", customer_name]], ["name"])
	return {r["name"] for r in rows}


def _gstin_of(client, name):
	rows = client.find("Customer", [["name", "=", name]], ["name", "gstin"], limit=1)
	return rows[0].get("gstin") if rows else None


def _one(names, what):
	if len(names) > 1:
		raise TboindiaError("ambiguous_customer", f"{what} matches {len(names)} customers")
	return next(iter(names), None)


def _by_gstin(client, gstin):
	names = set(_customers_by_gstin(client, gstin)) | _customers_by_address_gstin(client, gstin)
	return _one(names, "GSTIN")


def _by_email(client, email, gstin):
	known = {}
	for field in ("email_id", "custom_customer_email"):
		known.update(_customers_by_field(client, field, email))
	names = set(known) | _customers_by_contact_email(client, email)
	name = _one(names, "email")
	if name is None:
		return None
	theirs = known[name] if name in known else _gstin_of(client, name)
	if gstin and theirs and theirs.strip().upper() != gstin.strip().upper():
		raise TboindiaError("ambiguous_customer", "email matches a customer with a different GSTIN")
	return name


def _create(client, label, email, details):
	gstin = details.get("gstin")
	category = REGISTERED if gstin else UNREGISTERED
	customer = {
		"doctype": "Customer",
		"customer_name": label,
		"customer_type": "Company" if gstin else "Individual",
		"customer_group": "Commercial",
		"territory": "India",
		"gst_category": category,
	}
	if gstin:
		customer["gstin"] = gstin
	name = client.insert(customer)["name"]
	link = [{"link_doctype": "Customer", "link_name": name}]
	if details.get("complete"):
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
			"country": "India",
			"gst_category": category,
			"links": link,
		}
		if gstin:
			address["gstin"] = gstin
		client.insert(address)
	if email:
		client.insert(
			{
				"doctype": "Contact",
				"first_name": label,
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": link,
			}
		)
	return name


def resolve_customer(client, account, dry_run):
	"""(tboindia Customer name, created?). In a dry run, (None, True) where it would create."""
	details = billing_details.get(account)
	label = details.get("billingName") or account.account_name
	gstin = details.get("gstin")
	email = account.contact_email

	name = _by_gstin(client, gstin) if gstin else None
	if name is None and email:
		name = _by_email(client, email, gstin)
	if name:
		return name, False
	for candidate in {label, account.account_name}:
		if _customers_by_name(client, candidate):
			raise TboindiaError("ambiguous_customer", f"a customer is already named {candidate!r}")
	if dry_run:
		return None, True
	return _create(client, label, email, details), True
