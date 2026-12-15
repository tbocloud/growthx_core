"""customer.billing_details / update_billing_details: the address and GSTIN on GST tax invoices."""

import unittest
import uuid

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts, brands
from growthx_core.api.v1 import customer
from growthx_core.billing import billing_details
from growthx_core.tests.test_checkout_payu import IC, _call, ensure_erpnext_company, lut_year, set_lut

KERALA_GSTIN = "32AABCK1234M1ZT"
SELLER_GSTIN = "32AAVFT5109L1ZQ"
KARNATAKA_GSTIN = "29AABCG1234M1ZK"
DIRECT = "erpnext-direct-test"  # a Direct product: an account whose only site is one is Team Back Office's


def _details(**over):
	data = {
		"billingName": None,
		"addressLine1": "2nd Floor, Lulu Cyber Tower",
		"addressLine2": "Infopark",
		"city": "Kochi",
		"state": "Kerala",
		"pincode": "682042",
		"gstin": None,
	}
	data.update(over)
	return data


# A client outside India: an export of services, invoiced without GST
DUBAI = {
	"country": "United Arab Emirates",
	"addressLine1": "Office 1204, Business Bay Tower",
	"addressLine2": None,
	"city": "Dubai",
	"state": "Dubai",
	"pincode": None,
	"gstin": None,
	"taxId": "100123456700003",
}


@unittest.skipUnless(IC, "needs India Compliance (CI installs it)")
class TestBillingDetails(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_erpnext_company()  # a Fiscal Year, for the LUT's

	def setUp(self):
		frappe.set_user("Administrator")
		set_lut()  # billing outside India is open (see test_billing_outside_india_waits_for_the_lut)
		self.user, _ = accounts.create_customer_account(
			email=f"gx-billing-{uuid.uuid4().hex[:8]}@example.com",
			full_name="Billing Test",
			company="Noor Solar",
			password="Long-Enough-Pass-91",
		)
		self.account = frappe.db.get_value("GX Account", {"user": self.user})

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _get(self):
		frappe.set_user(self.user)
		try:
			return _call(customer.billing_details)
		finally:
			frappe.set_user("Administrator")

	def _save(self, **over):
		frappe.set_user(self.user)
		try:
			return _call(customer.update_billing_details, _details(**over))
		finally:
			frappe.set_user("Administrator")

	def _customer(self):
		return frappe.db.get_value("GX Account", self.account, "customer")

	def _audit(self):
		return frappe.get_all(
			"GX Audit Log",
			{"reference_name": self.account, "action": "customer.billing_details_updated"},
			pluck="details",
			order_by="creation asc",
		)

	def test_empty_until_saved(self):
		self.assertEqual(
			self._get(),
			(
				200,
				{
					"complete": False,
					"billingName": None,
					"address": None,
					"gstin": None,
					"gstCategory": None,
					"taxId": None,
				},
			),
		)

	def test_save_with_a_gstin_registers_the_customer(self):
		status, body = self._save(gstin=KERALA_GSTIN, billingName="Noor Solar Private Limited")
		self.assertEqual(status, 200, body)
		self.assertEqual(
			body,
			{
				"complete": True,
				"billingName": "Noor Solar Private Limited",
				"address": {
					"addressLine1": "2nd Floor, Lulu Cyber Tower",
					"addressLine2": "Infopark",
					"city": "Kochi",
					"state": "Kerala",
					"pincode": "682042",
					"country": "India",
				},
				"gstin": KERALA_GSTIN,
				"gstCategory": "registered",
				"taxId": None,
			},
		)
		self.assertEqual(self._get(), (200, body))
		address = frappe.get_doc("Address", billing_details.address_name(self._customer()))
		self.assertEqual(
			(address.address_type, address.address_title, address.gstin, address.gst_category),
			("Billing", "Noor Solar Private Limited", KERALA_GSTIN, "Registered Regular"),
		)
		self.assertEqual(
			[(lnk.link_doctype, lnk.link_name) for lnk in address.links], [("Customer", self._customer())]
		)
		cust = frappe.db.get_value(
			"Customer",
			self._customer(),
			["customer_name", "gstin", "gst_category", "customer_primary_address"],
			as_dict=True,
		)
		self.assertEqual(
			(cust.customer_name, cust.gstin, cust.gst_category, cust.customer_primary_address),
			("Noor Solar Private Limited", KERALA_GSTIN, "Registered Regular", address.name),
		)

	def test_saving_again_updates_the_same_address(self):
		self._save(gstin=KERALA_GSTIN)
		first = billing_details.address_name(self._customer())
		status, body = self._save(state="Karnataka", city="Bengaluru", pincode="560001", addressLine2=None)
		self.assertEqual(status, 200, body)
		self.assertEqual(billing_details.address_name(self._customer()), first)
		self.assertEqual(frappe.db.count("Address", {"address_title": "Noor Solar"}), 1)
		self.assertEqual(
			(body["billingName"], body["address"]["state"], body["address"]["addressLine2"]),
			(None, "Karnataka", None),
		)
		self.assertEqual((body["gstin"], body["gstCategory"]), (None, "unregistered"))
		self.assertEqual(
			frappe.db.get_value("Customer", self._customer(), ["customer_name", "gstin", "gst_category"]),
			("Noor Solar", None, "Unregistered"),
		)
		# null billingName is the company name on the invoice
		self.assertEqual(frappe.db.get_value("Address", first, "address_title"), "Noor Solar")

	def test_changes_are_audited_once(self):
		self._save()
		self._save()  # nothing changed
		self._save(gstin=KERALA_GSTIN)
		self.assertEqual(
			self._audit(),
			[
				"company name, Kochi, Kerala 682042, GSTIN none",
				"company name, Kochi, Kerala 682042, GSTIN 32AABCK1234M1ZT"
				" (was: company name, Kochi, Kerala 682042, GSTIN none)",
			],
		)

	def test_every_problem_is_reported_at_once(self):
		status, body = self._save(
			billingName="<b>Noor</b>",
			addressLine1=" ",
			city=None,
			state="Kerala ",
			pincode="68204",
			gstin="32aavft5109l1zq",
		)
		self.assertEqual((status, body["error"]["code"]), (422, "validation_failed"))
		self.assertEqual(
			set(body["error"]["fields"]), {"billingName", "addressLine1", "city", "state", "pincode", "gstin"}
		)
		self.assertFalse(billing_details.address_name(self._customer()))

	def test_pin_and_gstin_must_belong_to_the_state(self):
		cases = [
			({"pincode": "560001"}, "pincode", "PIN code 560001 isn't in Kerala."),
			({"gstin": KARNATAKA_GSTIN}, "gstin", "This GSTIN is registered in Karnataka, not Kerala."),
			(
				{"gstin": "32AAVFT5109L1ZA"},
				"gstin",
				"This isn't a valid GSTIN. Check it for typing mistakes.",
			),
			(
				{"gstin": SELLER_GSTIN},
				"gstin",
				"This is GrowthX's own GSTIN. Enter your company's GSTIN, or leave it empty.",
			),
			(
				{"gstin": "32 AAVFT5109L1ZQ"},
				"gstin",
				"Enter the 15-character GSTIN in capitals, without spaces.",
			),
			({"state": "Other Territory"}, "state", "Choose a state or union territory from the list."),
		]
		for over, field, message in cases:
			status, body = self._save(**over)
			self.assertEqual((status, body["error"]["fields"]), (422, {field: message}), over)
		status, body = self._save(
			state="Karnataka", city="Bengaluru", pincode="560001", gstin=KARNATAKA_GSTIN
		)
		self.assertEqual((status, body["gstCategory"]), (200, "registered"), body)

	def test_the_own_gstin_message_names_the_accounts_brand(self):
		"""Our own GSTIN is refused with the account's brand: Team Back Office for a TBO account, GrowthX (the
		text as before) for everyone else, the switch off included."""
		growthx = "This is GrowthX's own GSTIN. Enter your company's GSTIN, or leave it empty."
		tbo = "This is Team Back Office's own GSTIN. Enter your company's GSTIN, or leave it empty."
		if not frappe.db.exists("GX Product", DIRECT):
			frappe.get_doc(
				{"doctype": "GX Product", "slug": DIRECT, "product_name": DIRECT, "availability": "hidden"}
			).insert()
		frappe.get_doc(
			{
				"doctype": "GX Tenant",
				"account": self.account,
				"product": DIRECT,
				"origin": "imported",
				"subdomain": "billing-" + frappe.generate_hash(length=10),
				"status": "ready",
			}
		).insert(ignore_permissions=True)
		brands.ensure_brands()

		for enabled, brand, message in ((0, "growthx", growthx), (1, "tbo", tbo)):
			frappe.db.set_value("GX Brand", "tbo", "enabled", enabled)
			self.assertEqual(brands.account_brand(self.account), brand)
			status, body = self._save(gstin=SELLER_GSTIN)
			self.assertEqual((status, body["error"]["fields"]), (422, {"gstin": message}), brand)

	def test_customers_only(self):
		admin = f"gx-billing-admin-{uuid.uuid4().hex[:8]}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": admin, "first_name": "Ad", "send_welcome_email": 0}
		).insert(ignore_permissions=True).add_roles("GrowthX Admin")
		frappe.set_user(admin)
		for fn in (customer.billing_details, customer.update_billing_details):
			self.assertEqual(_call(fn, _details())[0], 403, fn.__name__)

	def test_an_address_outside_india_is_overseas_with_its_tax_id(self):
		frappe.db.delete("Address Template", {"country": "United Arab Emirates"})  # rolled back
		status, body = self._save(**DUBAI, billingName="Noor Solar FZ-LLC")
		self.assertEqual(status, 200, body)
		self.assertEqual(
			body,
			{
				"complete": True,
				"billingName": "Noor Solar FZ-LLC",
				"address": {
					"addressLine1": "Office 1204, Business Bay Tower",
					"addressLine2": None,
					"city": "Dubai",
					"state": "Dubai",
					"pincode": None,
					"country": "United Arab Emirates",
				},
				"gstin": None,
				"gstCategory": "overseas",
				"taxId": "100123456700003",
			},
		)
		self.assertEqual(self._get(), (200, body))
		address = frappe.get_doc("Address", billing_details.address_name(self._customer()))
		self.assertEqual(
			(address.country, address.gst_category, address.gstin, address.state, address.pincode),
			("United Arab Emirates", "Overseas", None, "Dubai", None),
		)
		self.assertEqual(
			frappe.db.get_value(
				"Customer", self._customer(), ["customer_name", "gstin", "gst_category", "tax_id"]
			),
			("Noor Solar FZ-LLC", None, "Overseas", "100123456700003"),
		)
		self.assertTrue(billing_details.is_export(self._customer()))
		self.assertEqual(billing_details.export_customers([self._customer(), "nobody"]), {self._customer()})
		# printed with Frappe's standard template, made for the country: the region, postal code and country
		self.assertEqual(frappe.db.get_value("Address Template", "United Arab Emirates", "is_default"), 0)
		from frappe.contacts.doctype.address.address import render_address

		html = render_address(address.name, check_permissions=False)
		for text in ("Business Bay Tower", "Dubai<br>", "United Arab Emirates"):
			self.assertIn(text, html)
		self.assertNotIn("PIN Code", html)
		# no empty line after the country (the standard template's, for phone, fax and email)
		self.assertTrue(html.rstrip().endswith("United Arab Emirates<br>"), html)
		self.assertEqual(
			self._audit(), ["Noor Solar FZ-LLC, Dubai, United Arab Emirates, tax ID 100123456700003"]
		)

	def test_billing_outside_india_waits_for_the_lut(self):
		"""The LUT is the go-live switch: no address outside India can be saved without the one its invoices
		need (for this financial year). An Indian address never needs it."""
		refused = (503, "payment_unavailable", "Billing outside India isn't available yet.")
		for what, arn, year in (
			("no LUT", None, None),
			("last year's", "AD3203269999999", lut_year(-1)),
			("next year's", "AD3203269999999", lut_year(1)),
		):
			with self.subTest(what):
				frappe.db.set_single_value(
					"GX Billing Settings", {"lut_arn": arn, "lut_financial_year": year}
				)
				status, body = self._save(**DUBAI)
				self.assertEqual((status, body["error"]["code"], body["error"]["message"]), refused)
				address = self._get()[1]["address"]  # nothing saved: none yet, or the Indian one as it was
				self.assertIn(address and address["country"], (None, "India"))
				status, body = self._save()  # India: unaffected
				self.assertEqual((status, body["address"]["country"]), (200, "India"), body)
		set_lut()
		status, body = self._save(**DUBAI)
		self.assertEqual((status, body["gstCategory"]), (200, "overseas"), body)
		status, body = self._save()
		self.assertEqual((status, body["gstCategory"]), (200, "unregistered"), body)

	def test_a_country_template_is_never_made_the_default_or_announced(self):
		"""On a site with no default Address Template, Frappe makes the first one the default and says so: the
		message must not reach the customer's response."""
		frappe.db.set_value("Address Template", {"is_default": 1}, "is_default", 0)  # rolled back
		frappe.db.delete("Address Template", {"country": "Oman"})
		frappe.local.message_log = []
		status, body = self._save(**{**DUBAI, "country": "Oman", "city": "Muscat", "state": None})
		self.assertEqual(status, 200, body)
		self.assertEqual(frappe.local.message_log, [])
		self.assertTrue(frappe.db.exists("Address Template", "Oman"))

	def test_export_customers_picks_the_address_address_name_picks(self):
		"""A customer with several billing addresses: the primary one, else the first made, in both."""
		self._save(**DUBAI)
		customer = self._customer()
		dubai = billing_details.address_name(customer)
		india = frappe.get_doc(
			{
				"doctype": "Address",
				"address_type": "Billing",
				"address_line1": "1 MG Road",
				"city": "Kochi",
				"state": "Kerala",
				"pincode": "682001",
				"country": "India",
				"gst_category": "Unregistered",
				"links": [{"link_doctype": "Customer", "link_name": customer}],
			}
		).insert(ignore_permissions=True)
		for primary, expected in ((dubai, dubai), (india.name, india.name), (None, dubai)):
			with self.subTest(primary=primary):
				for name in (dubai, india.name):
					frappe.db.set_value("Address", name, "is_primary_address", int(name == primary))
				self.assertEqual(billing_details.address_name(customer), expected)
				export = expected == dubai
				self.assertEqual(billing_details.is_export(customer), export)
				self.assertEqual(
					billing_details.export_customers([customer]), {customer} if export else set()
				)

	def test_country_names_are_erpnexts_and_absent_means_india(self):
		status, body = self._save(**{**DUBAI, "country": " united arab emirates ", "taxId": None})
		self.assertEqual(
			(status, body["address"]["country"], body["taxId"]), (200, "United Arab Emirates", None)
		)
		for country in (None, "India", "INDIA"):
			status, body = self._save(country=country)
			self.assertEqual(
				(status, body["address"]["country"], body["gstCategory"]), (200, "India", "unregistered")
			)
		for country in ("Atlantis", "", 91, ["India"]):
			status, body = self._save(country=country)
			self.assertEqual(
				(status, body["error"]["fields"]),
				(422, {"country": "Choose a country from the list."}),
				country,
			)

	def test_outside_india_every_problem_is_reported_at_once(self):
		status, body = self._save(
			country="Saudi Arabia",
			addressLine1=None,
			city=" ",
			state="<b>Riyadh</b>",
			pincode="12271/1",
			gstin=KERALA_GSTIN,
			taxId="3" * 31,
		)
		self.assertEqual((status, body["error"]["code"]), (422, "validation_failed"))
		self.assertEqual(
			body["error"]["fields"],
			{
				"addressLine1": "Address is required.",
				"city": "City is required.",
				"state": "Region or state can't contain < or >.",
				"pincode": "Enter the postal code with letters, digits, spaces and hyphens only, at most 20 characters.",
				"gstin": "A GSTIN is only for an address in India. Leave it empty.",
				"taxId": "Enter the tax ID with letters, digits, spaces and hyphens only, at most 30 characters.",
			},
		)
		self.assertFalse(billing_details.address_name(self._customer()))
		for tax_id in ("300-0000 0000 3", "3" * 30, "VAT GB 123 456 789"):
			status, body = self._save(country="Saudi Arabia", taxId=f" {tax_id} ", pincode="12271")
			self.assertEqual(
				(status, body["taxId"], body["address"]["pincode"]), (200, tax_id, "12271"), body
			)
		for tax_id in ("-123", "12_34", "١٢٣", 123):
			status, body = self._save(country="Saudi Arabia", taxId=tax_id)
			self.assertEqual((status, list(body["error"]["fields"])), (422, ["taxId"]), tax_id)

	def test_back_in_india_the_tax_id_is_cleared(self):
		self._save(**DUBAI)
		status, body = self._save(taxId="100123456700003")  # an Indian address with a tax ID
		self.assertEqual(
			(status, body["error"]["fields"]),
			(
				422,
				{
					"taxId": "A tax ID is only for an address outside India. Enter a GSTIN instead, or leave it empty."
				},
			),
		)
		status, body = self._save(gstin=KERALA_GSTIN)
		self.assertEqual((status, body["gstCategory"], body["taxId"]), (200, "registered", None), body)
		self.assertEqual(
			frappe.db.get_value("Customer", self._customer(), ["gst_category", "gstin", "tax_id"]),
			("Registered Regular", KERALA_GSTIN, None),
		)
		address = frappe.get_doc("Address", billing_details.address_name(self._customer()))
		self.assertEqual((address.country, address.gst_category), ("India", "Registered Regular"))
		self.assertFalse(billing_details.is_export(self._customer()))
		# a tax ID put on an Indian customer in the desk is theirs: saving their Indian address keeps it
		frappe.db.set_value("Customer", self._customer(), "tax_id", "DESK-ID")
		self.assertEqual(self._save()[0], 200)
		self.assertEqual(frappe.db.get_value("Customer", self._customer(), "tax_id"), "DESK-ID")
		self.assertIsNone(self._get()[1]["taxId"])
