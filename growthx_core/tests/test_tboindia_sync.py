"""Recording payments in tboindia: the switch, one queue row per payment inside the payment's transaction,
a failure never stopping the payment and no call to tboindia while a payment is applied; the REST client;
finding or creating the customer; the Sales Order (totals equal to Core's invoice), sent, submitted and
closed once, with retries, alerts and dry runs."""

import json
import unittest
from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import accounts
from growthx_core.billing import payments
from growthx_core.billing.tboindia import client as client_module
from growthx_core.billing.tboindia import customers, orders, sync
from growthx_core.tests import test_checkout_payu as checkout

PREFIX = "gx-tbo-test"
PRODUCT = f"{PREFIX}-product"
PLAN = f"{PREFIX}-plan"


def set_mode(value):
	frappe.db.set_single_value(sync.SETTINGS, "tboindia_sales_orders", value)


def make_fixture():
	"""A product, its ₹1,180 monthly plan (GST included) and a trialing customer account.
	Returns (plan doc, account name)."""
	frappe.get_doc(
		{"doctype": "GX Product", "slug": PRODUCT, "product_name": "Test", "availability": "available"}
	).insert()
	plan = frappe.get_doc(
		{
			"doctype": "GX Plan",
			"plan_id": PLAN,
			"product": PRODUCT,
			"plan_name": "Test Growth",
			"billing_interval": "month",
			"price": 1180,
			"gst_included": 1,
			"gst_rate": 18,
			"is_active": 1,
		}
	).insert()
	user, _ = accounts.create_customer_account(
		email=f"{PREFIX}-cust@example.com",
		full_name="Cust Omer",
		company="Customer tbo",
		password="Long-Enough-Pass-91",
	)
	account = frappe.db.get_value("GX Account", {"user": user})
	frappe.get_doc(
		{
			"doctype": "GX Subscription",
			"account": account,
			"plan": PLAN,
			"product": PRODUCT,
			"status": "trialing",
			"price": 1180,
			"gst_included": 1,
			"gst_rate": 18,
		}
	).insert(ignore_permissions=True)
	return plan, account


class TestTboindiaSync(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.plan, self.account = make_fixture()
		self.before = set(frappe.get_all(sync.DOCTYPE, pluck="name"))
		self.enqueue = patch("frappe.enqueue")
		self.enqueue_mock = self.enqueue.start()

	def tearDown(self):
		self.enqueue.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _pay(self, reference="UTR-1", sales_invoice=None):
		account = frappe.get_doc("GX Account", self.account)
		return payments.apply_payment(
			account, self.plan, reference, date.today(), "manual", amount=1180, sales_invoice=sales_invoice
		)

	def _rows(self):
		return [
			r
			for r in frappe.get_all(sync.DOCTYPE, {"account": self.account}, ["*"])
			if r.name not in self.before
		]

	def test_mode_reads_the_setting_and_anything_else_is_off(self):
		for value in ("off", "dry_run", "on"):
			set_mode(value)
			self.assertEqual(sync.mode(), value)
		set_mode("")
		self.assertEqual(sync.mode(), "off")

	def test_off_queues_nothing(self):
		set_mode("off")
		self._pay()
		self.assertEqual(self._rows(), [])
		self.enqueue_mock.assert_not_called()

	def test_on_queues_one_row_in_the_payment_transaction(self):
		set_mode("on")
		sub, _details, _end = self._pay()
		rows = self._rows()
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(row.status, "pending")
		self.assertEqual(row.amount, 1180)
		self.assertEqual((row.gross_amount, row.gst_rate), (1180, 18))
		self.assertEqual(row.plan, PLAN)
		self.assertEqual(row.product, PRODUCT)
		self.assertEqual(row.subscription, sub.name)
		self.assertEqual(row.reference, "UTR-1")
		self.assertEqual(row.key, f"GX-PAY-{row.name}")
		self.enqueue_mock.assert_not_called()  # only once the payment commits
		frappe.db.after_commit.run()
		self.enqueue_mock.assert_called_once_with(
			"growthx_core.billing.tboindia.sync.process", row_name=row.name, queue="short"
		)
		# Part of the payment's transaction: undone with it.
		frappe.db.rollback()
		self.assertFalse(frappe.db.exists(sync.DOCTYPE, row.name))

	def test_the_invoice_name_is_the_key_and_a_repeat_adds_no_second_row(self):
		set_mode("dry_run")
		account = frappe.get_doc("GX Account", self.account)
		invoice = f"{PREFIX}-SINV-1"
		sub = frappe.db.get_value("GX Subscription", {"account": self.account})
		# No real Sales Invoice in this test: skip the link check on it.
		with patch.object(frappe.model.document.Document, "_validate_links"):
			first = sync.queue_payment(account, sub, self.plan, "R", date.today(), "manual", 1180, invoice)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, first, "key"), invoice)
		again = sync.queue_payment(account, sub, self.plan, "R", date.today(), "manual", 1180, invoice)
		self.assertEqual(again, first)

	def test_queue_failure_never_blocks_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		with patch.object(sync, "mode", side_effect=[RuntimeError("boom")]):
			self._pay()
		self.assertEqual(self._rows(), [])
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)
		self.assertEqual(frappe.db.get_value("GX Account", self.account, "status"), "active")
		logged = frappe.get_all(
			"Error Log", {"method": sync.ALERT, "creation": (">=", started)}, pluck="name"
		)
		self.assertEqual(len(logged), 1)

	def test_payment_never_calls_tboindia(self):
		set_mode("on")

		def fail(*args, **kwargs):
			raise AssertionError("a payment must not call tboindia")

		with patch("requests.Session.request", side_effect=fail):
			self._pay()
		self.assertEqual(len(self._rows()), 1)

	def test_a_bad_plan_price_never_blocks_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		account = frappe.get_doc("GX Account", self.account)
		with patch("growthx_core.partners.commissions.plan_gross_paise", side_effect=ValueError("bad price")):
			payments.apply_payment(account, self.plan, "UTR-2", date.today(), "manual", sales_invoice=None)
		self.assertEqual(
			frappe.db.get_value("GX Subscription", {"account": self.account}, "status"), "active"
		)
		self.assertEqual(self._rows(), [])
		self.assertEqual(
			len(frappe.get_all("Error Log", {"method": sync.ALERT, "creation": (">=", started)})), 1
		)

	def test_mode_lets_any_other_read_error_through(self):
		"""Only the not-migrated case reads as off: with the switch on, another failure to read it must
		not silently skip queueing."""
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with patch.object(frappe.db, "get_single_value", side_effect=clash):
			with self.assertRaises(frappe.QueryDeadlockError):
				sync.mode()
		with patch.object(frappe.db, "get_single_value", side_effect=RuntimeError("boom")):
			with self.assertRaises(RuntimeError):
				sync.mode()

	def test_mode_is_off_until_migrated(self):
		"""Deployed but not migrated yet: the setting doesn't exist. Payments queue nothing and log nothing."""
		real = frappe.db.get_single_value
		started = frappe.utils.now_datetime()

		def not_migrated(doctype, fieldname, *args, **kwargs):
			if fieldname == "tboindia_sales_orders":
				raise frappe.ValidationError(
					"Field tboindia_sales_orders does not exist on GX Billing Settings"
				)
			return real(doctype, fieldname, *args, **kwargs)

		with patch.object(frappe.db, "get_single_value", side_effect=not_migrated):
			self.assertEqual(sync.mode(), "off")
			self._pay()
		self.assertEqual(self._rows(), [])
		self.assertEqual(frappe.get_all("Error Log", {"method": sync.ALERT, "creation": (">=", started)}), [])

	def test_an_enqueue_failure_at_commit_never_fails_the_payment(self):
		set_mode("on")
		started = frappe.utils.now_datetime()
		self.enqueue_mock.side_effect = ConnectionError("redis down")
		self._pay()
		frappe.db.after_commit.run()  # what the payment's commit does; must not raise
		rows = self._rows()
		self.assertEqual([r.status for r in rows], ["pending"])
		self.assertEqual(
			len(frappe.get_all("Error Log", {"method": sync.ALERT, "creation": (">=", started)})), 1
		)


class FakeResponse:
	def __init__(self, status=200, body=None):
		self.status_code = status
		self._body = body if body is not None else {}

	def json(self):
		return self._body


class TestTboindiaClient(IntegrationTestCase):
	def client(self):
		return client_module.Client("https://erp.example.com/", "KEY123", "SECRET456")

	def test_not_configured(self):
		with patch.object(frappe, "conf", frappe._dict()):
			with self.assertRaises(client_module.TboindiaError) as cm:
				client_module.Client.from_config()
		self.assertEqual(cm.exception.kind, "not_configured")

	def test_http_url_refused(self):
		conf = frappe._dict(
			growthx_tboindia_sync={"url": "http://erp.example.com", "api_key": "k", "api_secret": "s"}
		)
		with patch.object(frappe, "conf", conf):
			with self.assertRaises(client_module.TboindiaError) as cm:
				client_module.Client.from_config()
		self.assertEqual(cm.exception.kind, "not_configured")

	def _from_config(self, url):
		conf = frappe._dict(growthx_tboindia_sync={"url": url, "api_key": "k", "api_secret": "s"})
		with patch.object(frappe, "conf", conf):
			return client_module.Client.from_config()

	def test_http_only_to_this_machine(self):
		"""A local tboindia-like test site (bench serve) is http: localhost or 127.0.0.1, any port. Every
		other http URL is refused, whatever it hides in user info, a backslash or the host name."""
		for url in ("http://localhost:8010", "http://127.0.0.1:8010/", "http://localhost"):
			with self.subTest(url=url):
				self.assertEqual(self._from_config(url).url, url.rstrip("/"))
		self.assertEqual(self._from_config("https://erp.example.com/").url, "https://erp.example.com")
		for url in (
			"http://erp.example.com",
			"http://localhost.example.com:8010",
			"http://127.0.0.1.nip.io",
			"http://localhost@erp.example.com",
			"http://erp.example.com@localhost:8010",
			"http://user:pass@localhost:8010",
			"http://erp.example.com\\@localhost:8010",
			"http://localhost:8010\\@erp.example.com",
			"http://localhost\\.erp.example.com",
			"http://localhost:8010/erp.example.com",
			"http://localhost:99999",
			"http://localhost:0",
			"http://localhost.:8010",
			"http://LOCALHOST:8010",
			"http://0.0.0.0:8010",
			"http://[::1]:8010",
			"http://localhost:8010\n",
			" http://localhost:8010",
			"ftp://localhost:8010",
			"localhost:8010",
			["http://localhost:8010"],
		):
			with self.subTest(url=url):
				with self.assertRaises(client_module.TboindiaError) as cm:
					self._from_config(url)
				self.assertEqual(cm.exception.kind, "not_configured")

	def test_find_builds_resource_query(self):
		with patch(
			"requests.Session.request", return_value=FakeResponse(200, {"data": [{"name": "C1"}]})
		) as req:
			rows = self.client().find("Customer", [["gstin", "=", "32AAA"]], ["name"], limit=3)
		self.assertEqual(rows, [{"name": "C1"}])
		args, kwargs = req.call_args
		self.assertEqual(args, ("GET", "https://erp.example.com/api/resource/Customer"))
		self.assertEqual(json.loads(kwargs["params"]["filters"]), [["gstin", "=", "32AAA"]])
		self.assertEqual(json.loads(kwargs["params"]["fields"]), ["name"])
		self.assertEqual(kwargs["params"]["limit_page_length"], 3)
		self.assertEqual(kwargs["timeout"], (10, 30))

	def test_update_puts_the_values_on_the_record(self):
		with patch(
			"requests.Session.request", return_value=FakeResponse(200, {"data": {"name": "A/1"}})
		) as req:
			self.assertEqual(
				self.client().update("Address", "A/1", {"is_primary_address": 0}), {"name": "A/1"}
			)
		args, kwargs = req.call_args
		self.assertEqual(args, ("PUT", "https://erp.example.com/api/resource/Address/A%2F1"))
		self.assertEqual(kwargs["json"], {"is_primary_address": 0})

	def test_5xx_is_unreachable_and_4xx_is_refused_with_message(self):
		c = self.client()
		with patch("requests.Session.request", return_value=FakeResponse(502)):
			with self.assertRaises(client_module.TboindiaError) as cm:
				c.get("Customer", "C1")
		self.assertEqual(cm.exception.kind, "unreachable")
		body = {
			"exc_type": "ValidationError",
			"_server_messages": json.dumps([json.dumps({"message": "x" * 500})]),
		}
		with patch("requests.Session.request", return_value=FakeResponse(417, body)):
			with self.assertRaises(client_module.TboindiaError) as cm:
				c.insert({"doctype": "Customer"})
		self.assertEqual(cm.exception.kind, "refused")
		self.assertIn("ValidationError", cm.exception.message)
		self.assertLessEqual(len(cm.exception.message), 300)

	def test_secret_never_in_error_text(self):
		import requests

		c = self.client()
		self.assertEqual(c.session.headers["Authorization"], "token KEY123:SECRET456")
		cases = [
			requests.ConnectionError("failed with Authorization: token KEY123:SECRET456"),
			FakeResponse(403, {"exc_type": "PermissionError", "_server_messages": "[]"}),
		]
		for case in cases:
			effect = {"side_effect": case} if isinstance(case, Exception) else {"return_value": case}
			with patch("requests.Session.request", **effect):
				with self.assertRaises(client_module.TboindiaError) as cm:
					c.get("Customer", "C1")
			for text in (str(cm.exception), cm.exception.message):
				self.assertNotIn("KEY123", text)
				self.assertNotIn("SECRET456", text)

	def test_submit_and_close_use_frappe_methods(self):
		c = self.client()
		calls = [
			FakeResponse(200, {"data": {"name": "SO1", "docstatus": 0}}),
			FakeResponse(200, {"message": {"docstatus": 1}}),
		]
		with patch("requests.Session.request", side_effect=calls) as req:
			c.submit("Sales Order", "SO1")
		self.assertTrue(req.call_args.args[1].endswith("/api/method/frappe.client.submit"))
		self.assertEqual(json.loads(req.call_args.kwargs["data"]["doc"])["name"], "SO1")
		with patch("requests.Session.request", return_value=FakeResponse(200, {"message": "Closed"})) as req:
			c.close_sales_order("SO1")
		self.assertEqual(req.call_args.kwargs["data"], {"status": "Closed", "name": "SO1"})

	def test_redirect_is_refused_and_never_followed(self):
		with patch("requests.Session.request", return_value=FakeResponse(302)) as req:
			with self.assertRaises(client_module.TboindiaError) as cm:
				self.client().get("Customer", "C1")
		self.assertEqual(cm.exception.kind, "refused")
		self.assertEqual(cm.exception.message, "HTTP 302: redirected")
		self.assertIs(req.call_args.kwargs["allow_redirects"], False)

	def test_408_and_429_are_transient(self):
		for status in (408, 429):
			with patch("requests.Session.request", return_value=FakeResponse(status)):
				with self.assertRaises(client_module.TboindiaError) as cm:
					self.client().get("Customer", "C1")
			self.assertEqual(cm.exception.kind, "unreachable")

	def test_context_manager_closes_the_session_and_ignores_env(self):
		with patch("requests.Session.close") as close:
			with self.client() as c:
				self.assertFalse(c.session.trust_env)
			close.assert_called_once()

	def test_names_are_url_encoded_and_insert_sends_json(self):
		c = self.client()
		with patch("requests.Session.request", return_value=FakeResponse(200, {"data": {}})) as req:
			c.get("Customer", "A/B Traders")
			self.assertEqual(
				req.call_args.args[1], "https://erp.example.com/api/resource/Customer/A%2FB%20Traders"
			)
			c.insert({"doctype": "Sales Order", "po_no": "GX/1"})
			self.assertTrue(req.call_args.args[1].endswith("/api/resource/Sales%20Order"))
			self.assertEqual(req.call_args.kwargs["json"], {"doctype": "Sales Order", "po_no": "GX/1"})


BILLING_ADDRESS = {
	"addressLine1": "1 MG Road",
	"addressLine2": None,
	"city": "Kochi",
	"state": "Kerala",
	"pincode": "682001",
	"country": "India",
}
# A client outside India (an export of services, without GST)
DUBAI_ADDRESS = {
	"addressLine1": "Office 1204, Business Bay Tower",
	"addressLine2": None,
	"city": "Dubai",
	"state": "Dubai",
	"pincode": None,
	"country": "United Arab Emirates",
}
DUBAI_DETAILS = {
	"complete": True,
	"billingName": "Acme FZ-LLC",
	"address": DUBAI_ADDRESS,
	"gstin": None,
	"gstCategory": "overseas",
	"taxId": "100123456700003",
}
# A client in India with a GSTIN, in Kerala, then in Karnataka with that state's GSTIN
KERALA_GSTIN = "32AAVFT5109L1ZQ"
KARNATAKA_GSTIN = "29AABCG1234M1ZK"
KARNATAKA_ADDRESS = {
	"addressLine1": "1 Residency Road",
	"addressLine2": None,
	"city": "Bengaluru",
	"state": "Karnataka",
	"pincode": "560025",
	"country": "India",
}
KERALA_GSTIN_DETAILS = {
	"complete": True,
	"billingName": "Acme",
	"address": BILLING_ADDRESS,
	"gstin": KERALA_GSTIN,
}
KARNATAKA_DETAILS = dict(KERALA_GSTIN_DETAILS, address=KARNATAKA_ADDRESS, gstin=KARNATAKA_GSTIN)
# BILLING_ADDRESS as tboindia holds it (an Address of the customer)
BILLING_ADDRESS_DOC = {
	"address_type": "Billing",
	"is_primary_address": 1,
	"address_line1": "1 MG Road",
	"city": "Kochi",
	"state": "Kerala",
	"pincode": "682001",
	"country": "India",
	"gst_category": "Unregistered",
}
# DUBAI_ADDRESS as tboindia holds it
DUBAI_ADDRESS_DOC = dict(
	BILLING_ADDRESS_DOC,
	address_line1="Office 1204, Business Bay Tower",
	city="Dubai",
	state="Dubai",
	pincode=None,
	country="United Arab Emirates",
	gst_category="Overseas",
)
CONTACT_C1 = {"name": "K1", "links": [{"link_doctype": "Customer", "link_name": "C1"}]}


# tboindia's user for Core's sync: the owner of what it inserts
SYNC_USER = "growthx-sync@tbogrowthx.com"


class FakeTboindia:
	"""In-memory stand-in for Client, as the sync user: records per doctype, child-table filters on Dynamic Link.
	The primary Address changes as in Frappe and ERPNext: on inserting a primary one, and on a Customer save."""

	def __init__(self, customers=(), addresses=(), contacts=()):
		self.records = {
			"Customer": [dict(c) for c in customers],
			"Address": [dict(a) for a in addresses],
			"Contact": [dict(c) for c in contacts],
		}
		self.inserted = []
		self.updated = []  # (doctype, name, values) of each update
		self.calls = []
		self.fail_on = {}  # doctype -> "before" (insert refused) or "after" (stored, response lost)

	def find(self, doctype, filters, fields, limit=5):
		self.calls.append(("find", doctype))
		rows = []
		for rec in self.records.get(doctype, []):
			if not all(self._matches(rec, f) for f in filters):
				continue
			if any("link_name as customer" in f for f in fields):
				rows += [
					{"name": rec["name"], "customer": ln["link_name"]}
					for ln in rec.get("links", [])
					if ln["link_doctype"] == "Customer"
				]
			else:
				rows.append({f: rec.get(f) for f in fields})
		return rows[:limit]

	@staticmethod
	def _matches(rec, flt):
		child, field, op, value = flt if len(flt) == 4 else (None, *flt)
		assert op in ("=",) or (op == "in" and isinstance(value, list))
		if child == "Dynamic Link":
			return any(ln.get(field) == value for ln in rec.get("links", []))
		return rec.get(field) in value if op == "in" else rec.get(field) == value

	def insert(self, doc):
		self.calls.append(("insert", doc["doctype"]))
		mode = self.fail_on.get(doc["doctype"])
		if mode == "before":
			raise client_module.TboindiaError("refused", "HTTP 417: boom")
		self.inserted.append(doc)
		records = self.records[doc["doctype"]]
		rec = dict(doc, name=f"{doc['doctype'][:4].upper()}-{len(records) + 1}", owner=SYNC_USER)
		if doc["doctype"] == "Contact":
			rec["email_id"] = doc["email_ids"][0]["email_id"]
		if doc["doctype"] == "Address" and doc.get("is_primary_address"):
			for ln in doc.get("links", []):
				if ln["link_doctype"] == "Customer":
					self._unset_first_primary(ln["link_name"])
		records.append(rec)
		if mode == "after":
			raise client_module.TboindiaError("unreachable", "ReadTimeout")
		return dict(rec)

	def update(self, doctype, name, values):
		self.calls.append(("update", doctype, name))
		self.updated.append((doctype, name, dict(values)))
		if self.fail_on.get(doctype) == "before":
			raise client_module.TboindiaError("refused", "HTTP 417: boom")
		rec = next(r for r in self.records[doctype] if r["name"] == name)
		named = self._named_address(dict(rec, **values)) if doctype == "Customer" else None
		# the ensure below saves that Address as the sync user, who can write only the Addresses it made
		if named and named.get("owner") != SYNC_USER:
			raise client_module.TboindiaError(
				"refused", "HTTP 403: PermissionError - no write permission for document Address"
			)
		rec.update(values)
		if named:
			self.mark_primary(named, name)
		return dict(rec)

	def _unset_first_primary(self, customer, keep=None):
		"""Frappe's Address.validate_preferred_address: the first enabled primary Address of the customer it finds
		(get_preferred_address) stops being primary."""
		for a in self.records["Address"]:
			linked = any(
				ln["link_doctype"] == "Customer" and ln["link_name"] == customer for ln in a.get("links", [])
			)
			if a is not keep and linked and a.get("is_primary_address") and not a.get("disabled"):
				a["is_primary_address"] = 0
				return

	def _named_address(self, customer):
		named = customer.get("customer_primary_address")
		return next((a for a in self.records["Address"] if a["name"] == named), None) if named else None

	def mark_primary(self, address, customer):
		"""ERPNext's Customer save (Customer.create_primary_address, "ensure"): the Address its
		customer_primary_address names is saved as primary, so Frappe unsets the first other primary one."""
		self._unset_first_primary(customer, keep=address)
		address["is_primary_address"] = 1

	def staff_save(self, customer):
		"""TBO's staff save the Customer in tboindia (they can write any Address): ERPNext's ensure."""
		rec = next(c for c in self.records["Customer"] if c["name"] == customer)
		named = self._named_address(rec)
		if named:
			self.mark_primary(named, customer)

	def get(self, *a):
		raise AssertionError("customers must use find, not get")

	def written(self):
		return [c for c in self.calls if c[0] != "find"]


def with_india_compliance(fake):
	"""India Compliance on tboindia (update_party_gstin_and_gst_category): inserting an Address with a GSTIN
	copies its GSTIN and GST category onto a linked Customer that is Unregistered."""
	insert = fake.insert

	def india_compliance(doc):
		stored = insert(doc)
		if doc["doctype"] == "Address" and doc.get("gstin"):
			for ln in doc["links"]:
				customer = next(c for c in fake.records["Customer"] if c["name"] == ln["link_name"])
				if customer.get("gst_category") == "Unregistered":
					customer.update(gstin=doc["gstin"], gst_category=doc["gst_category"])
		return stored

	fake.insert = india_compliance
	return fake


class TestTboindiaCustomers(IntegrationTestCase):
	def resolve(self, fake, gstin=None, complete=False, name=None, email="a@x.com", dry_run=False):
		from types import SimpleNamespace

		from growthx_core.billing.tboindia import customers

		account = SimpleNamespace(name="ACC-1", account_name="Acme", contact_email=email, customer=None)
		details = {
			"complete": complete,
			"billingName": name,
			"address": BILLING_ADDRESS if complete else None,
			"gstin": gstin,
		}
		with patch.object(customers.billing_details, "get", return_value=details):
			return customers.resolve_customer(fake, account, dry_run)

	def kind(self, fake, **kw):
		with self.assertRaises(client_module.TboindiaError) as cm:
			self.resolve(fake, **kw)
		self.assertEqual(cm.exception.kind, "ambiguous_customer")
		self.assertEqual(fake.inserted, [])

	def test_match_by_customer_gstin(self):
		fake = FakeTboindia(customers=[{"name": "C1", "gstin": "G1"}, {"name": "C2", "gstin": "G2"}])
		self.assertEqual(self.resolve(fake, gstin="G1"), ("C1", False))

	def test_match_by_address_gstin(self):
		fake = FakeTboindia(
			customers=[{"name": "C1"}],
			addresses=[
				{"name": "A1", "gstin": "G1", "links": [{"link_doctype": "Customer", "link_name": "C1"}]}
			],
		)
		self.assertEqual(self.resolve(fake, gstin="G1"), ("C1", False))

	def test_match_by_email_fields_and_contact(self):
		link = [{"link_doctype": "Customer", "link_name": "C3"}]
		fake = FakeTboindia(
			customers=[
				{"name": "C1", "email_id": "a@x.com"},
				{"name": "C2", "custom_customer_email": "b@x.com"},
				{"name": "C3"},
			],
			contacts=[{"name": "K1", "email_id": "c@x.com", "links": link}],
		)
		self.assertEqual(self.resolve(fake, email="a@x.com"), ("C1", False))
		self.assertEqual(self.resolve(fake, email="b@x.com"), ("C2", False))
		self.assertEqual(self.resolve(fake, email="c@x.com"), ("C3", False))
		# Core has a GSTIN nobody has: falls through to email
		self.assertEqual(self.resolve(fake, gstin="G9", email="a@x.com"), ("C1", False))

	def test_conflicts_never_create(self):
		link = lambda n: [{"link_doctype": "Customer", "link_name": n}]  # noqa: E731
		self.kind(
			FakeTboindia(customers=[{"name": "C1", "gstin": "G1"}, {"name": "C2", "gstin": "G1"}]), gstin="G1"
		)
		self.kind(
			FakeTboindia(
				customers=[{"name": "C1", "gstin": "G1"}],
				addresses=[{"name": "A", "gstin": "G1", "links": link("C2")}],
			),
			gstin="G1",
		)
		self.kind(FakeTboindia(customers=[{"name": "C1", "email_id": "a@x.com", "gstin": "G2"}]), gstin="G1")
		self.kind(
			FakeTboindia(
				customers=[{"name": "C1", "gstin": "G2"}],
				contacts=[{"name": "K", "email_id": "a@x.com", "links": link("C1")}],
			),
			gstin="G1",
		)
		self.kind(
			FakeTboindia(
				customers=[
					{"name": "C1", "email_id": "a@x.com"},
					{"name": "C2", "custom_customer_email": "a@x.com"},
				]
			)
		)
		self.kind(FakeTboindia(customers=[{"name": "C1", "customer_name": "Acme"}]))
		self.kind(FakeTboindia(customers=[{"name": "C1", "customer_name": "Billing Co"}]), name="Billing Co")

	def test_email_match_with_gstin_is_used_when_core_has_none(self):
		fake = FakeTboindia(customers=[{"name": "C1", "email_id": "a@x.com", "gstin": "G2"}])
		self.assertEqual(self.resolve(fake), ("C1", False))
		self.assertEqual(fake.written(), [])

	def test_create_with_and_without_billing_details(self):
		fake = FakeTboindia()
		name, created = self.resolve(fake, gstin="32AAVFT5109L1ZQ", complete=True, name="Acme Pvt")
		self.assertEqual((name, created), ("CUST-1", True))
		link = [{"link_doctype": "Customer", "link_name": "CUST-1"}]
		marker = "Created by GrowthX Core for account ACC-1"
		self.assertEqual(
			fake.inserted,
			[
				{
					"doctype": "Customer",
					"customer_name": "Acme Pvt",
					"customer_type": "Company",
					"customer_group": "Commercial",
					"territory": "India",
					"gst_category": "Registered Regular",
					"gstin": "32AAVFT5109L1ZQ",
					"customer_details": marker,
					"custom_customer_email": "a@x.com",
				},
				{
					"doctype": "Address",
					"address_type": "Billing",
					"is_primary_address": 1,
					"address_line1": "1 MG Road",
					"address_line2": None,
					"city": "Kochi",
					"state": "Kerala",
					"pincode": "682001",
					"country": "India",
					"gst_category": "Registered Regular",
					"gstin": "32AAVFT5109L1ZQ",
					"links": link,
				},
				{
					"doctype": "Contact",
					"first_name": "Acme Pvt",
					"email_ids": [{"email_id": "a@x.com", "is_primary": 1}],
					"links": link,
				},
			],
		)
		fake = FakeTboindia()
		self.assertEqual(self.resolve(fake), ("CUST-1", True))
		self.assertEqual([d["doctype"] for d in fake.inserted], ["Customer", "Contact"])
		c = fake.inserted[0]
		self.assertEqual(
			(c["customer_name"], c["customer_type"], c["gst_category"], "gstin" in c),
			("Acme", "Individual", "Unregistered", False),
		)
		fake = FakeTboindia()
		self.resolve(fake, email=None)
		self.assertEqual([d["doctype"] for d in fake.inserted], ["Customer"])
		self.assertNotIn("custom_customer_email", fake.inserted[0])

	def test_matched_customer_never_written(self):
		fake = FakeTboindia(customers=[{"name": "C1", "gstin": "G1"}])
		self.resolve(fake, gstin="G1")
		self.assertEqual(fake.written(), [])

	def test_dry_run_writes_nothing(self):
		fake = FakeTboindia()
		self.assertEqual(self.resolve(fake, dry_run=True), (None, True))
		self.assertEqual(fake.written(), [])
		fake = FakeTboindia(customers=[{"name": "C1", "gstin": "G1"}])
		self.assertEqual(self.resolve(fake, gstin="G1", dry_run=True), ("C1", False))

	def test_email_match_without_gstin_is_used_when_core_gstin_missed(self):
		fake = FakeTboindia(customers=[{"name": "C1", "email_id": "a@x.com"}])
		self.assertEqual(self.resolve(fake, gstin="G9"), ("C1", False))
		self.assertEqual(fake.written(), [])

	def test_inputs_are_normalised(self):
		fake = FakeTboindia(customers=[{"name": "C1", "gstin": "32AAVFT5109L1ZQ"}])
		self.assertEqual(self.resolve(fake, gstin=" 32aavft5109l1zq "), ("C1", False))
		fake = FakeTboindia(customers=[{"name": "C1", "email_id": "a@x.com"}])
		self.assertEqual(self.resolve(fake, email=" A@X.com "), ("C1", False))
		fake = FakeTboindia()
		self.resolve(fake, gstin=" 32aavft5109l1zq ", email="A@X.com ")
		self.assertEqual(fake.inserted[0]["gstin"], "32AAVFT5109L1ZQ")
		self.assertEqual(fake.inserted[0]["custom_customer_email"], "a@x.com")

	def test_a_failed_address_is_completed_on_retry_without_a_second_customer(self):
		for gstin, email in (("32AAVFT5109L1ZQ", "a@x.com"), (None, "a@x.com"), (None, None)):
			fake = FakeTboindia()
			fake.fail_on = {"Address": "before"}
			with self.assertRaises(client_module.TboindiaError):
				self.resolve(fake, gstin=gstin, email=email, complete=True)
			fake.fail_on = {}
			self.assertEqual(self.resolve(fake, gstin=gstin, email=email, complete=True), ("CUST-1", False))
			self.assertEqual(len(fake.records["Customer"]), 1)
			self.assertEqual(len(fake.records["Address"]), 1)
			self.assertEqual(len(fake.records["Contact"]), 1 if email else 0)
			self.assertEqual(self.resolve(fake, gstin=gstin, email=email, complete=True), ("CUST-1", False))
			self.assertEqual(len(fake.records["Address"]), 1)

	def test_a_lost_customer_response_is_found_on_retry(self):
		fake = FakeTboindia()
		fake.fail_on = {"Customer": "after"}
		with self.assertRaises(client_module.TboindiaError):
			self.resolve(fake, email=None)
		fake.fail_on = {}
		self.assertEqual(self.resolve(fake, email=None, complete=True), ("CUST-1", False))
		self.assertEqual(len(fake.records["Customer"]), 1)
		self.assertEqual(len(fake.records["Address"]), 1)

	def test_a_customer_without_our_marker_is_never_completed(self):
		fake = FakeTboindia(
			customers=[{"name": "C1", "gstin": "G1", "customer_details": "Created for account ACC-2"}]
		)
		self.assertEqual(self.resolve(fake, gstin="G1", complete=True), ("C1", False))
		self.assertEqual(fake.written(), [])
		self.kind(FakeTboindia(customers=[{"name": "C1", "customer_name": "Acme", "customer_details": "x"}]))

	def test_our_customer_is_found_by_marker_after_name_and_email_change(self):
		fake = FakeTboindia()
		self.resolve(fake, email="old@x.com", name="Old Name")
		self.assertEqual(self.resolve(fake, email="new@x.com", name="New Name"), ("CUST-1", False))
		self.assertEqual(len(fake.records["Customer"]), 1)

	def test_two_customers_with_our_marker_are_ambiguous(self):
		m = "Created by GrowthX Core for account ACC-1"
		self.kind(
			FakeTboindia(
				customers=[{"name": "C1", "customer_details": m}, {"name": "C2", "customer_details": m}]
			)
		)

	def test_same_name_with_another_accounts_marker_is_ambiguous(self):
		self.kind(
			FakeTboindia(
				customers=[
					{
						"name": "C1",
						"customer_name": "Acme",
						"customer_details": "Created by GrowthX Core for account ACC-2",
					}
				]
			)
		)

	def test_a_client_outside_india_is_created_overseas(self):
		from types import SimpleNamespace

		account = SimpleNamespace(name="ACC-1", account_name="Acme", contact_email="a@x.com", customer=None)
		details = {
			"complete": True,
			"billingName": "Acme FZ-LLC",
			"address": DUBAI_ADDRESS,
			"gstin": None,
			"gstCategory": "overseas",
			"taxId": "100123456700003",
		}
		fake = FakeTboindia()
		with patch.object(customers.billing_details, "get", return_value=details):
			self.assertEqual(customers.resolve_customer(fake, account, False), ("CUST-1", True))
		link = [{"link_doctype": "Customer", "link_name": "CUST-1"}]
		customer, address, _contact = fake.inserted
		self.assertEqual(
			customer,
			{
				"doctype": "Customer",
				"customer_name": "Acme FZ-LLC",
				"customer_type": "Company",
				"customer_group": "Commercial",
				"territory": "Rest Of The World",
				"gst_category": "Overseas",
				"customer_details": "Created by GrowthX Core for account ACC-1",
				"tax_id": "100123456700003",
				"custom_customer_email": "a@x.com",
			},
		)
		self.assertEqual(
			address,
			{
				"doctype": "Address",
				"address_type": "Billing",
				"is_primary_address": 1,
				"address_line1": "Office 1204, Business Bay Tower",
				"address_line2": None,
				"city": "Dubai",
				"state": "Dubai",
				"pincode": None,
				"country": "United Arab Emirates",
				"gst_category": "Overseas",
				"links": link,
			},
		)
		# our customer that lost its address gets an Overseas one on the next run
		fake.records["Address"], fake.inserted = [], []
		with patch.object(customers.billing_details, "get", return_value=dict(details, taxId=None)):
			self.assertEqual(customers.resolve_customer(fake, account, False), ("CUST-1", False))
		self.assertEqual(
			[(d["doctype"], d["country"], d["gst_category"]) for d in fake.inserted],
			[("Address", "United Arab Emirates", "Overseas")],
		)

	def _resolve_as(self, fake, details, export, dry_run=False):
		from types import SimpleNamespace

		account = SimpleNamespace(name="ACC-1", account_name="Acme", contact_email="a@x.com", customer=None)
		with patch.object(customers.billing_details, "get", return_value=details):
			return customers.resolve_customer(fake, account, dry_run, export)

	def _state(self, fake):
		"""Our customer's GST category, tax ID, territory, GSTIN and primary address (customer_primary_address),
		and its addresses (country, GST category, primary?)."""
		(customer,) = fake.records["Customer"]
		return (
			(
				customer["gst_category"],
				customer.get("tax_id"),
				customer["territory"],
				customer.get("gstin"),
				customer.get("customer_primary_address"),
			),
			[(a["country"], a["gst_category"], a["is_primary_address"]) for a in fake.records["Address"]],
		)

	def test_our_customer_follows_its_client_abroad(self):
		india = {"complete": True, "billingName": "Acme", "address": BILLING_ADDRESS, "gstin": None}
		fake = FakeTboindia()
		self.assertEqual(self._resolve_as(fake, india, False), ("CUST-1", True))
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, DUBAI_DETAILS, True), ("CUST-1", False))
		self.assertEqual(
			self._state(fake),
			(
				("Overseas", "100123456700003", "Rest Of The World", None, "ADDR-2"),
				[("India", "Unregistered", 0), ("United Arab Emirates", "Overseas", 1)],
			),
		)
		# the new primary Address only: Frappe makes the old one not primary (no update of an Address)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		# done: the next export payment writes nothing
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, DUBAI_DETAILS, True), ("CUST-1", False))
		self.assertEqual(fake.written(), [])

	def test_our_customer_follows_its_client_back_to_india(self):
		gstin = "32AABCK1234M1ZT"
		india = {"complete": True, "billingName": "Acme", "address": BILLING_ADDRESS, "gstin": gstin}
		fake = FakeTboindia()
		self.assertEqual(self._resolve_as(fake, DUBAI_DETAILS, True), ("CUST-1", True))
		self.assertEqual(self._resolve_as(fake, india, False), ("CUST-1", False))
		self.assertEqual(
			self._state(fake),
			(
				("Registered Regular", None, "India", gstin, "ADDR-2"),
				[("United Arab Emirates", "Overseas", 0), ("India", "Registered Regular", 1)],
			),
		)
		self.assertEqual(fake.records["Address"][-1]["gstin"], gstin)
		# a partial failure (the Customer not updated) is finished on the next run
		fake = FakeTboindia()
		self._resolve_as(fake, DUBAI_DETAILS, True)
		fake.fail_on["Customer"] = "before"
		with self.assertRaises(client_module.TboindiaError):
			self._resolve_as(fake, india, False)
		self.assertEqual(self._state(fake)[0][0], "Overseas")
		del fake.fail_on["Customer"]
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, india, False), ("CUST-1", False))
		customer = self._state(fake)[0]
		self.assertEqual((customer[0], customer[4]), ("Registered Regular", "ADDR-2"))
		self.assertEqual(len(fake.records["Address"]), 2)  # no second Indian address
		self.assertEqual(fake.written(), [("update", "Customer", "CUST-1")])

	def test_a_matched_customer_on_the_other_side_of_the_border_is_never_written_to(self):
		email_match = lambda address: FakeTboindia(  # noqa: E731
			customers=[{"name": "C1", "email_id": "a@x.com"}],
			addresses=[dict(address, name="A1", links=[{"link_doctype": "Customer", "link_name": "C1"}])],
		)
		overseas = {"address_line1": "x", "country": "United Arab Emirates", "gst_category": "Overseas"}
		india = {"complete": True, "billingName": "Acme", "address": BILLING_ADDRESS, "gstin": None}
		cases = (
			(
				BILLING_ADDRESS_DOC,
				DUBAI_DETAILS,
				True,
				"has an address in India; Core bills Acme FZ-LLC outside India",
			),
			(overseas, india, False, "has an address in another country; Core bills Acme in India"),
		)
		for address, details, export, message in cases:
			with self.subTest(export=export):
				fake = email_match(address)
				with self.assertRaises(client_module.TboindiaError) as cm:
					self._resolve_as(fake, details, export)
				self.assertEqual(
					(cm.exception.kind, cm.exception.message),
					("customer_country_mismatch", f"C1 in tboindia {message}"),
				)
				self.assertEqual(fake.written(), [])
				# on the same side, it is used as it is
				self.assertEqual(self._resolve_as(fake, details, not export), ("C1", False))

	def _customer(self, fake):
		(customer,) = fake.records["Customer"]
		return customer

	def _primaries(self, fake):
		"""The customer's enabled primary addresses."""
		return [
			a["name"] for a in fake.records["Address"] if a["is_primary_address"] and not a.get("disabled")
		]

	def test_our_customer_follows_a_gstin_change_inside_india(self):
		fake = FakeTboindia()
		self.assertEqual(self._resolve_as(fake, KERALA_GSTIN_DETAILS, False), ("CUST-1", True))
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, KARNATAKA_DETAILS, False), ("CUST-1", False))
		# a new primary Address only: Frappe makes the old one not primary (no update of an Address)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		old, new = fake.records["Address"]
		self.assertEqual(
			(new["name"], new["state"], new["gstin"], new["gst_category"], new["is_primary_address"]),
			("ADDR-2", "Karnataka", KARNATAKA_GSTIN, "Registered Regular", 1),
		)
		self.assertEqual((old["gstin"], old["is_primary_address"]), (KERALA_GSTIN, 0))
		self.assertEqual(
			self._state(fake)[0], ("Registered Regular", None, "India", KARNATAKA_GSTIN, "ADDR-2")
		)
		# done: the next payment writes nothing
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, KARNATAKA_DETAILS, False), ("CUST-1", False))
		self.assertEqual(fake.written(), [])

	def test_our_customer_follows_a_gstin_added_and_removed(self):
		unregistered = dict(KERALA_GSTIN_DETAILS, gstin=None)
		fake = FakeTboindia()
		self._resolve_as(fake, unregistered, False)
		self.assertEqual(self._state(fake)[0], ("Unregistered", None, "India", None, None))
		# added
		fake.calls = []
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		self.assertEqual(self._state(fake)[0], ("Registered Regular", None, "India", KERALA_GSTIN, "ADDR-2"))
		self.assertEqual(
			(fake.records["Address"][-1]["gstin"], fake.records["Address"][-1]["gst_category"]),
			(KERALA_GSTIN, "Registered Regular"),
		)
		self.assertEqual(self._primaries(fake), ["ADDR-2"])
		# removed: the GSTIN is cleared
		fake.calls = []
		self._resolve_as(fake, unregistered, False)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		self.assertEqual(self._state(fake)[0], ("Unregistered", None, "India", None, "ADDR-3"))
		self.assertEqual(
			(fake.records["Address"][-1].get("gstin"), fake.records["Address"][-1]["gst_category"]),
			(None, "Unregistered"),
		)
		self.assertEqual(self._customer(fake)["gstin"], None)  # sent as None: tboindia clears it
		self.assertEqual(self._primaries(fake), ["ADDR-3"])

	def test_our_customer_is_told_its_new_primary_address_when_india_compliance_already_set_its_gstin(self):
		"""India Compliance copies a new Address's GSTIN and GST category onto an Unregistered customer when the
		Address is saved: the Customer then matches Core, but the Customer step still runs, so that
		customer_primary_address names the new primary address."""
		fake = FakeTboindia()
		self._resolve_as(fake, dict(KERALA_GSTIN_DETAILS, gstin=None), False)
		with_india_compliance(fake)
		fake.calls = []
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		self.assertEqual(self._state(fake)[0], ("Registered Regular", None, "India", KERALA_GSTIN, "ADDR-2"))

	def test_a_stale_primary_address_is_named_again_on_the_retry_after_india_compliance_copied_the_gstin(
		self,
	):
		"""The GSTIN is removed (customer_primary_address ADDR-2), then added again: the run that inserts ADDR-3
		fails at the Customer update, after India Compliance copied the GSTIN onto the Customer. The retry finds
		the address and the Customer matching Core, but the Customer still names ADDR-2: it names ADDR-3 again,
		else the next save of the Customer in tboindia would make ADDR-2 (no GSTIN) the primary one again."""
		fake = with_india_compliance(FakeTboindia())
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self._resolve_as(fake, dict(KERALA_GSTIN_DETAILS, gstin=None), False)
		self.assertEqual(self._state(fake)[0][4], "ADDR-2")
		fake.fail_on["Customer"] = "before"
		with self.assertRaises(client_module.TboindiaError):
			self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		# India Compliance's copy; the field still names ADDR-2
		self.assertEqual(self._state(fake)[0], ("Registered Regular", None, "India", KERALA_GSTIN, "ADDR-2"))
		self.assertEqual(self._primaries(fake), ["ADDR-3"])
		del fake.fail_on["Customer"]
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, KERALA_GSTIN_DETAILS, False), ("CUST-1", False))
		self.assertEqual(fake.written(), [("update", "Customer", "CUST-1")])
		self.assertEqual(fake.updated[-1][2]["customer_primary_address"], "ADDR-3")
		fake.staff_save("CUST-1")
		self.assertEqual(self._primaries(fake), ["ADDR-3"])
		# done: the next payment writes nothing
		fake.calls = []
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self.assertEqual(fake.written(), [])

	def test_a_dry_run_of_a_gstin_change_writes_nothing_and_returns_our_customer(self):
		fake = FakeTboindia()
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		fake.calls, before = [], json.loads(json.dumps(fake.records))
		self.assertEqual(self._resolve_as(fake, KARNATAKA_DETAILS, False, dry_run=True), ("CUST-1", False))
		self.assertEqual(fake.written(), [])
		self.assertEqual(fake.records, before)

	def test_a_primary_address_tbo_made_is_never_named_by_the_customer_update(self):
		"""TBO's staff gave our customer a new primary Address with the client's new GSTIN (theirs: the sync user
		can't write it). The Customer still follows Core's GSTIN, but its customer_primary_address isn't set to
		that address: ERPNext's ensure would save it as the sync user, refused on every retry. A field naming an
		address is cleared (naming our older address, the ensure would make that one primary again), an empty
		one left out."""
		staff = {
			"name": "A-STAFF",
			"owner": "Administrator",
			"country": "India",
			"state": "Karnataka",
			"gstin": KARNATAKA_GSTIN,
			"gst_category": "Registered Regular",
			"is_primary_address": 1,
			"links": [{"link_doctype": "Customer", "link_name": "CUST-1"}],
		}
		for named in (None, "ADDR-1", "A-STAFF"):
			with self.subTest(named=named):
				fake = FakeTboindia()
				self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
				fake.records["Address"][0]["is_primary_address"] = 0
				fake.records["Address"].append(dict(staff))
				self._customer(fake)["customer_primary_address"] = named
				fake.calls = []
				self.assertEqual(self._resolve_as(fake, KARNATAKA_DETAILS, False), ("CUST-1", False))
				self.assertEqual(fake.written(), [("update", "Customer", "CUST-1")])
				values = fake.updated[-1][2]
				if named:
					self.assertIsNone(values["customer_primary_address"])
				else:
					self.assertNotIn("customer_primary_address", values)
				self.assertEqual(
					self._state(fake)[0], ("Registered Regular", None, "India", KARNATAKA_GSTIN, None)
				)
				self.assertEqual(self._primaries(fake), ["A-STAFF"])

	def test_a_stale_primary_address_alone_updates_only_that_field(self):
		"""Nothing Core owns changed (same GSTIN, same side), but customer_primary_address names an older address
		(TBO's staff made another one primary): the update carries that field alone, so what TBO set on the
		Customer (an SEZ category, its own territory) is kept. The field names our primary address, or is
		cleared when TBO made it."""
		for owner, expected in ((SYNC_USER, "A-NEW"), ("Administrator", None)):
			with self.subTest(owner=owner):
				fake = FakeTboindia()
				self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
				old = fake.records["Address"][0]
				fake.records["Address"].append(dict(old, name="A-NEW", owner=owner))
				old["is_primary_address"] = 0
				self._customer(fake).update(
					gst_category="SEZ", territory="South India", customer_primary_address=old["name"]
				)
				fake.calls = []
				self.assertEqual(self._resolve_as(fake, KERALA_GSTIN_DETAILS, False), ("CUST-1", False))
				self.assertEqual(fake.written(), [("update", "Customer", "CUST-1")])
				self.assertEqual(fake.updated[-1][2], {"customer_primary_address": expected})
				customer = self._customer(fake)
				self.assertEqual(
					(customer["gst_category"], customer["territory"], customer["gstin"]),
					("SEZ", "South India", KERALA_GSTIN),
				)
				self.assertEqual(self._primaries(fake), ["A-NEW"])
				fake.calls = []
				self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
				self.assertEqual(fake.written(), [])

	def test_our_customer_whose_addresses_are_all_disabled_gets_one_from_core(self):
		fake = FakeTboindia()
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		fake.records["Address"][0]["disabled"] = 1
		fake.calls = []
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self.assertEqual(fake.written(), [("insert", "Address"), ("update", "Customer", "CUST-1")])
		self.assertEqual(self._primaries(fake), ["ADDR-2"])
		self.assertEqual(self._state(fake)[0], ("Registered Regular", None, "India", KERALA_GSTIN, "ADDR-2"))
		fake.calls = []
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		self.assertEqual(fake.written(), [])

	def test_a_gstin_another_customer_has_stops_our_customer_before_anything_is_written(self):
		link = [{"link_doctype": "Customer", "link_name": "C9"}]
		others = {
			"on the Customer": ([{"name": "C9", "gstin": KARNATAKA_GSTIN}], []),
			"on an Address": ([{"name": "C9"}], [{"name": "A9", "gstin": KARNATAKA_GSTIN, "links": link}]),
		}
		for where, (theirs, addresses) in others.items():
			for dry_run in (False, True):
				with self.subTest(where, dry_run=dry_run):
					fake = FakeTboindia(customers=theirs, addresses=addresses)
					ours, _ = self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
					fake.calls, before = [], json.loads(json.dumps(fake.records))
					with self.assertRaises(client_module.TboindiaError) as cm:
						self._resolve_as(fake, KARNATAKA_DETAILS, False, dry_run=dry_run)
					self.assertEqual(
						(cm.exception.kind, cm.exception.message),
						(
							"ambiguous_customer",
							f"Core bills Acme with GSTIN {KARNATAKA_GSTIN}, which tboindia already has on C9;"
							f" {ours} in tboindia, this account's customer, left as it is",
						),
					)
					self.assertEqual(fake.written(), [])
					self.assertEqual(fake.records, before)

	def test_our_customer_with_another_gstin_and_incomplete_details_is_ambiguous_and_untouched(self):
		fake = FakeTboindia()
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		fake.calls = []
		incomplete = {"complete": False, "billingName": None, "address": None, "gstin": KARNATAKA_GSTIN}
		with self.assertRaises(client_module.TboindiaError) as cm:
			self._resolve_as(fake, incomplete, None)
		self.assertEqual(
			(cm.exception.kind, cm.exception.message),
			("ambiguous_customer", "the matched customer has a different GSTIN"),
		)
		self.assertEqual(fake.written(), [])

	def test_a_gstin_change_whose_customer_update_failed_is_finished_on_the_next_run(self):
		fake = FakeTboindia()
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		fake.fail_on["Customer"] = "before"
		with self.assertRaises(client_module.TboindiaError):
			self._resolve_as(fake, KARNATAKA_DETAILS, False)
		self.assertEqual(self._primaries(fake), ["ADDR-2"])  # the Address was inserted
		self.assertEqual(self._customer(fake)["gstin"], KERALA_GSTIN)
		del fake.fail_on["Customer"]
		fake.calls = []
		# its new GSTIN is now on our own Address: not another customer's
		self.assertEqual(self._resolve_as(fake, KARNATAKA_DETAILS, False), ("CUST-1", False))
		self.assertEqual(fake.written(), [("update", "Customer", "CUST-1")])  # no second Address
		self.assertEqual(len(fake.records["Address"]), 2)
		self.assertEqual(
			self._state(fake)[0], ("Registered Regular", None, "India", KARNATAKA_GSTIN, "ADDR-2")
		)

	def test_same_gstin_on_the_same_side_writes_nothing(self):
		fake = FakeTboindia()
		self._resolve_as(fake, KERALA_GSTIN_DETAILS, False)
		fake.calls = []
		self.assertEqual(self._resolve_as(fake, KERALA_GSTIN_DETAILS, False), ("CUST-1", False))
		# a GSTIN typed in another case or with spaces is the same GSTIN
		lower = dict(KERALA_GSTIN_DETAILS, gstin=f" {KERALA_GSTIN.lower()} ")
		self.assertEqual(self._resolve_as(fake, lower, False), ("CUST-1", False))
		self.assertEqual(fake.written(), [])
		# a change of state within India without a GSTIN change is left as before (the order follows
		# tboindia's address)
		fake = FakeTboindia()
		unregistered = dict(KERALA_GSTIN_DETAILS, gstin=None)
		self._resolve_as(fake, unregistered, False)
		fake.calls = []
		moved = dict(unregistered, address=KARNATAKA_ADDRESS)
		self.assertEqual(self._resolve_as(fake, moved, False), ("CUST-1", False))
		self.assertEqual(fake.written(), [])


# ---------------------------------------------------------------- orders and sync (Task 4)

ITEM_CODE = f"GX-{PRODUCT.upper()}"
IN_STATE = "Output GST In-state - TBO"
OUT_STATE = "Output GST Out-state - TBO"
# tboindia's GST templates as India Compliance makes them: GST added on top of the rate.
TEMPLATES = {
	IN_STATE: [
		{
			"idx": 1,
			"charge_type": "On Net Total",
			"account_head": "Output Tax SGST - TBO",
			"description": "SGST",
			"rate": 9,
			"cost_center": "Main - TBO",
			"included_in_print_rate": 0,
		},
		{
			"idx": 2,
			"charge_type": "On Net Total",
			"account_head": "Output Tax CGST - TBO",
			"description": "CGST",
			"rate": 9,
			"cost_center": "Main - TBO",
			"included_in_print_rate": 0,
		},
	],
	OUT_STATE: [
		{
			"idx": 1,
			"charge_type": "On Net Total",
			"account_head": "Output Tax IGST - TBO",
			"description": "IGST",
			"rate": 18,
			"cost_center": "Main - TBO",
			"included_in_print_rate": 0,
		}
	],
}
# tboindia's Item Tax Templates (India Compliance's, one per GST rate): the rate for each GST account.
ITEM_TAXES = {
	f"GST {rate:g}% - TBO": {
		"Output Tax SGST - TBO": rate / 2,
		"Output Tax CGST - TBO": rate / 2,
		"Output Tax IGST - TBO": rate,
	}
	for rate in (5, 18)
}
PAID_ON = date(2026, 11, 30)


def erpnext_totals(doc, item_taxes=ITEM_TAXES, charged=None):
	"""What ERPNext's taxes_and_totals gives a one-line order: each tax row's amount on the line's net
	amount, rounded to the paisa, at the rate the line's Item Tax Template gives that row's account
	(_get_tax_rate), else the row's. When the rows are included in the print rate, the net amount is backed
	out of the rate first, and the paisa or two left over goes into grand_total
	(adjust_grand_total_for_inclusive_tax), not into the taxes. `charged`: the Item Tax Template ERPNext
	actually uses, when the item or its group lists one other than the line's."""
	from frappe.utils import flt

	(item,) = doc["items"]
	amount = flt(item["rate"]) * flt(item["qty"])
	taxes = doc.get("taxes") or TEMPLATES[doc["taxes_and_charges"]]  # ERPNext copies the template's rows
	item_rates = item_taxes.get(charged or item.get("item_tax_template")) or {}
	rates = [flt(item_rates.get(t["account_head"], t["rate"])) for t in taxes]
	inclusive = any(t.get("included_in_print_rate") for t in taxes)
	net = amount / (1 + sum(rates) / 100) if inclusive else amount
	net_total = flt(net, 2)
	last_total = flt(net_total + sum(flt(rate / 100 * net, 2) for rate in rates), 2)
	diff = flt(amount - last_total, 2) if inclusive else 0
	diff = diff if abs(diff) <= 0.05 else 0
	grand_total = flt(last_total + diff, 2)
	return {
		"net_total": net_total,
		"total_taxes_and_charges": flt(grand_total - net_total - diff, 2),
		"grand_total": grand_total,
	}


class FakeOrders(FakeTboindia):
	"""FakeTboindia plus Items, the GST templates, Item Tax Templates and Sales Orders (checked and totalled
	as ERPNext does). `fail` maps a step ("find", "insert", "submit", "close") to the TboindiaError it raises."""

	def __init__(
		self, items=(ITEM_CODE,), orders=(), templates=None, item_taxes=None, charged=None, **kwargs
	):
		super().__init__(**kwargs)
		self.charged = charged  # an Item Tax Template tboindia's item (group) lists: ERPNext uses it
		self.records["Item"] = [{"name": i, "item_code": i, "disabled": 0} for i in items]
		self.records["Sales Order"] = [dict(o) for o in orders]
		self.templates = templates or TEMPLATES
		self.item_taxes = ITEM_TAXES if item_taxes is None else item_taxes
		self.records["Item Tax Template"] = [{"name": n, "disabled": 0} for n in self.item_taxes]
		self.fail = {}
		self.closed = False

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		self.closed = True
		self._step("exit")  # e.g. the job's timeout firing just after the work is done

	def _step(self, step):
		if step in self.fail:
			raise self.fail[step]

	def find(self, doctype, filters, fields, limit=5):
		self._step("find")
		return super().find(doctype, filters, fields, limit)

	def get(self, doctype, name):
		self.calls.append(("get", name))
		if doctype == "Item Tax Template":
			rates = self.item_taxes[name].items()
			return {"name": name, "taxes": [{"tax_type": a, "tax_rate": r} for a, r in rates]}
		if doctype == "Sales Order":
			return json.loads(json.dumps(self._order(name)))
		assert doctype == "Sales Taxes and Charges Template", doctype
		return {"name": name, "taxes": [dict(t) for t in self.templates[name]]}

	def _validate(self, doc):
		"""ERPNext's Sales Order checks an order from Core could trip: delivery dates (validate_delivery_date),
		the PO date against them, and one order per PO number and customer (validate_po, with tboindia's
		allow_against_multiple_purchase_orders off)."""
		from frappe.utils import getdate

		def refused(message):
			raise client_module.TboindiaError("refused", f"HTTP 417: ValidationError - {message}")

		dates = [getdate(i["delivery_date"]) for i in doc["items"] if i.get("delivery_date")]
		if not dates and not doc.get("delivery_date"):
			refused("Please enter Delivery Date")
		for i, item in enumerate(doc["items"], 1):
			delivery = getdate(item.get("delivery_date") or (max(dates) if dates else doc["delivery_date"]))
			if getdate(doc["transaction_date"]) > delivery:
				refused("Expected Delivery Date should be after Sales Order Date")
			if doc.get("po_date") and getdate(doc["po_date"]) > delivery:
				refused(f"Row #{i}: Expected Delivery Date cannot be before Purchase Order Date")
		for o in self.records["Sales Order"]:
			if (o["po_no"], o.get("customer"), o.get("docstatus", 0) < 2) == (
				doc["po_no"],
				doc["customer"],
				True,
			):
				refused(
					f"Sales Order {o['name']} already exists against Customer's Purchase Order {doc['po_no']}"
				)

	def insert(self, doc):
		if doc["doctype"] != "Sales Order":
			return super().insert(doc)
		self.calls.append(("insert", "Sales Order"))
		self._step("insert")
		self._validate(doc)
		self.inserted.append(doc)
		orders = self.records["Sales Order"]
		rec = {
			**json.loads(json.dumps(doc)),
			**erpnext_totals(doc, self.item_taxes, self.charged),
			"name": f"SO-{len(orders) + 1}",
			"docstatus": 0,
			"status": "Draft",
		}
		orders.append(rec)
		return dict(rec)

	def _order(self, name):
		return next(o for o in self.records["Sales Order"] if o["name"] == name)

	def submit(self, doctype, name):
		assert doctype == "Sales Order", doctype
		self.calls.append(("submit", name))
		self._step("submit")
		self._order(name).update(docstatus=1, status="To Deliver and Bill")

	def close_sales_order(self, name):
		self.calls.append(("close", name))
		self._step("close")
		self._order(name)["status"] = "Closed"

	def written(self):
		return [c for c in self.calls if c[0] not in ("find", "get")]

	def order(self):
		(order,) = self.records["Sales Order"]
		return order


class TestTboindiaOrders(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.started = frappe.utils.now_datetime()
		self.plan, self.account = make_fixture()
		set_mode("on")
		self.details = {"complete": False, "billingName": None, "address": None, "gstin": None}
		self.patches = [
			patch("frappe.enqueue"),
			patch.object(customers.billing_details, "get", side_effect=lambda account: self.details),
		]
		for p in self.patches:
			p.start()
		self.row = self._queue()

	def tearDown(self):
		for p in reversed(self.patches):
			p.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _queue(self, reference="NEFT-1", amount=1180):
		account = frappe.get_doc("GX Account", self.account)
		sub = frappe.db.get_value("GX Subscription", {"account": self.account})
		return sync.queue_payment(account, sub, self.plan, reference, PAID_ON, "manual", amount, None)

	def process(self, fake, row=None):
		with patch.object(client_module.Client, "from_config", return_value=fake):
			sync.process(row or self.row)

	def retry(self, fake):
		with (
			patch.object(client_module.Client, "from_config", return_value=fake),
			patch.object(frappe.db, "commit"),  # the job commits between rows: keep the test rollback-able
		):
			sync.retry_pending()

	def get_row(self, row=None):
		return frappe.db.get_value(sync.DOCTYPE, row or self.row, ["*"], as_dict=True)

	def alerts(self):
		return frappe.get_all(
			"Error Log", {"method": sync.ALERT, "creation": (">=", self.started)}, pluck="name"
		)

	def test_record_payment_without_invoice_uses_plan_price(self):
		row = self._queue(reference="NEFT-2", amount=1000)  # the admin typed less; the order follows the plan
		fake = FakeOrders()
		self.process(fake, row)
		order = fake.order()
		self.assertEqual(
			(order["po_no"], order["po_date"], order["transaction_date"], order["delivery_date"]),
			(f"GX-PAY-{row}", "2026-11-30", "2026-11-30", "2026-11-30"),
		)
		(line,) = order["items"]
		self.assertEqual((line["item_code"], line["qty"], line["rate"]), (ITEM_CODE, 1, 1180))
		self.assertEqual(
			(order["net_total"], order["total_taxes_and_charges"], order["grand_total"]), (1000, 180, 1180)
		)
		self.assertEqual(order["taxes_and_charges"], IN_STATE)

	def test_no_invoice_uses_the_price_at_payment_time(self):
		self.assertEqual(self.get_row().gross_amount, 1180)
		frappe.db.set_value("GX Plan", PLAN, "price", 2360)  # edited before the order is sent
		fake = FakeOrders()
		self.process(fake)
		order = fake.order()
		self.assertEqual((order["items"][0]["rate"], order["grand_total"]), (1180, 1180))

	def test_no_invoice_uses_the_gst_rate_at_payment_time(self):
		self.assertEqual(self.get_row().gst_rate, 18)
		frappe.db.set_value("GX Plan", PLAN, "gst_rate", 5)  # edited before the order is sent
		fake = FakeOrders()
		self.process(fake)
		order = fake.order()
		self.assertEqual(order["items"][0]["item_tax_template"], "GST 18% - TBO")
		self.assertEqual((order["total_taxes_and_charges"], self.get_row().status), (180, "done"))

	def test_an_order_tboindia_totals_differently_stays_a_draft(self):
		self.plan.db_set("gst_rate", 5)
		row = self._queue(reference="NEFT-5P")  # a 5 % plan
		fake = FakeOrders(charged="GST 18% - TBO")  # the item's group lists GST 18%: ERPNext charges that
		self.process(fake, row)
		state = self.get_row(row)
		self.assertEqual((state.status, state.tboindia_sales_order), ("failed", "SO-1"))
		self.assertTrue(state.last_error.startswith("tax_mismatch: SO-1 "), state.last_error)
		self.assertEqual(
			fake.written(), [("insert", "Customer"), ("insert", "Contact"), ("insert", "Sales Order")]
		)
		self.assertEqual((fake.order()["docstatus"], fake.order()["status"]), (0, "Draft"))
		self.assertEqual(len(self.alerts()), 1)
		# the hourly retry finds the draft by its PO number: still not submitted, no second alert
		fake.calls = []
		self.process(fake, row)
		self.assertEqual(fake.written(), [])
		self.assertEqual(len(self.alerts()), 1)
		# someone corrects the draft in tboindia: the next retry submits and closes it
		fake.order().update(erpnext_totals(fake.order()))
		self.process(fake, row)
		self.assertEqual(fake.written(), [("submit", "SO-1"), ("close", "SO-1")])
		self.assertEqual(self.get_row(row).status, "done")

	def test_a_draft_with_other_totals_found_by_po_no_is_not_submitted(self):
		made = FakeOrders()
		made.fail = {"submit": client_module.TboindiaError("unreachable", "ReadTimeout")}
		self.process(made)  # a draft with Core's totals
		draft = dict(made.order(), grand_total=1179.99)
		fake = FakeOrders(orders=[draft])
		self.process(fake)
		row = self.get_row()
		self.assertEqual(fake.written(), [])
		self.assertEqual(row.status, "failed")
		self.assertTrue(row.last_error.startswith("tax_mismatch: SO-1 "), row.last_error)

	def test_a_draft_edited_in_tboindia_is_not_submitted(self):
		"""The GST expected is always Core's rate, never what the draft now says: someone clearing the
		taxes, keeping one row, or changing the template can't get a draft submitted."""
		made = FakeOrders()
		made.fail = {"submit": client_module.TboindiaError("unreachable", "ReadTimeout")}
		self.process(made)
		good = made.order()
		sgst = [good["taxes"][0]]
		drafts = {
			"taxes cleared": dict(
				good, taxes=[], net_total=1180, total_taxes_and_charges=0, grand_total=1180
			),
			"SGST only": dict(good, taxes=sgst, **erpnext_totals(dict(good, taxes=sgst))),
			"template changed": dict(good, taxes_and_charges="Output GST Exempt - TBO"),
			"tax added on top": dict(good, taxes=[dict(t, included_in_print_rate=0) for t in good["taxes"]]),
		}
		for what, draft in drafts.items():
			with self.subTest(what):
				frappe.db.set_value(sync.DOCTYPE, self.row, {"status": "pending", "last_error": None})
				fake = FakeOrders(orders=[draft])
				self.process(fake)
				row = self.get_row()
				self.assertEqual(fake.written(), [])
				self.assertEqual(row.status, "failed")
				self.assertTrue(row.last_error.startswith("tax_mismatch: SO-1 "), row.last_error)

	def test_a_timeout_after_the_order_is_done_leaves_it_done(self):
		from rq.timeouts import JobTimeoutException

		fake = FakeOrders()
		fake.fail = {"exit": JobTimeoutException("Task exceeded maximum timeout value (300 seconds)")}
		with patch.object(frappe.db, "commit") as commit:
			with self.assertRaises(JobTimeoutException):
				self.process(fake)
		commit.assert_called_once_with()  # what was done is kept
		row = self.get_row()
		self.assertEqual(
			(row.status, row.attempts, row.last_error, row.tboindia_sales_order), ("done", 0, None, "SO-1")
		)

	def test_order_header_line_and_taxes(self):
		fake = FakeOrders()
		self.process(fake)
		order = fake.order()
		self.assertEqual(order["company"], "TBO TEAM BACK OFFICE INTERNATIONAL LLP")
		self.assertEqual((order["customer"], order["currency"]), ("CUST-1", "INR"))
		line = order["items"][0]
		self.assertEqual(line["description"], "Test · Test Growth · Monthly")
		# the plan's GST rate through tboindia's Item Tax Template for it
		self.assertEqual(line["item_tax_template"], "GST 18% - TBO")
		self.assertNotIn("item_tax_rate", line)  # ERPNext recomputes it whatever is sent
		self.assertEqual((order["delivery_date"], line["delivery_date"]), ("2026-11-30", "2026-11-30"))
		self.assertEqual(order["ignore_pricing_rule"], 1)
		self.assertNotIn("opportunity", order)
		self.assertNotIn("selling_price_list", order)
		self.assertNotIn("customer_address", order)  # the new customer has no address
		# tboindia's template rows, with GST inside the rate like Core's invoice
		self.assertEqual(
			order["taxes"],
			[
				{
					"charge_type": "On Net Total",
					"account_head": "Output Tax SGST - TBO",
					"description": "SGST",
					"rate": 9,
					"cost_center": "Main - TBO",
					"included_in_print_rate": 1,
				},
				{
					"charge_type": "On Net Total",
					"account_head": "Output Tax CGST - TBO",
					"description": "CGST",
					"rate": 9,
					"cost_center": "Main - TBO",
					"included_in_print_rate": 1,
				},
			],
		)
		for interval, label in (("one_time", "Lifetime"), ("year", "Yearly")):
			frappe.db.set_value("GX Plan", PLAN, "billing_interval", interval)
			row = frappe.db.get_value(sync.DOCTYPE, self.row, ["*"], as_dict=True)
			item_tax = {"name": "GST 18% - TBO", "rate": 18, "rates": ITEM_TAXES["GST 18% - TBO"]}
			doc = orders.build_order(row, "C1", None, IN_STATE, TEMPLATES[IN_STATE], item_tax)
			self.assertEqual(doc["items"][0]["description"], f"Test · Test Growth · {label}")

	def test_template_follows_the_customers_address_in_tboindia(self):
		email = frappe.db.get_value("GX Account", self.account, "contact_email")
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		karnataka = {"name": "A2", "state": "Karnataka", "is_primary_address": 1, "links": link}
		kerala = {"name": "A1", "state": "Kerala", "is_primary_address": 0, "links": link}
		cases = (
			([kerala, karnataka], OUT_STATE, "A2"),  # the primary address
			([kerala], IN_STATE, "A1"),  # else the one there is
			([dict(karnataka, disabled=1)], IN_STATE, None),  # a disabled one doesn't count
			([], IN_STATE, None),  # no address: in-state
			# with a GSTIN, its state code decides (Kerala is 32), whatever the state field says
			([dict(kerala, gstin="29AABCG1234M1ZK")], OUT_STATE, "A1"),
			([dict(karnataka, gstin="32AABCK1234M1ZT")], IN_STATE, "A2"),
		)
		for addresses, template, address in cases:
			frappe.db.set_value(sync.DOCTYPE, self.row, "status", "pending")
			fake = FakeOrders(customers=[{"name": "C1", "email_id": email}], addresses=addresses)
			self.process(fake)
			order = fake.order()
			self.assertEqual((order["taxes_and_charges"], order.get("customer_address")), (template, address))
		self.assertEqual(orders.template_for("Kerala"), IN_STATE)
		self.assertEqual(orders.template_for("Tamil Nadu"), OUT_STATE)
		self.assertEqual(orders.template_for(None), IN_STATE)
		self.assertEqual(orders.template_for("Kerala", " 29aabcg1234m1zk"), OUT_STATE)
		self.assertEqual(orders.template_for("Karnataka", "32AABCK1234M1ZT"), IN_STATE)
		# a customer a dry run would create: Core's GSTIN decides the same way
		set_mode("dry_run")
		frappe.db.set_value(sync.DOCTYPE, self.row, "status", "pending")
		self.details = {
			"complete": True,
			"billingName": None,
			"address": dict(BILLING_ADDRESS, state="Kerala"),
			"gstin": "29AABCG1234M1ZK",
		}
		self.process(FakeOrders())
		self.assertEqual(json.loads(self.get_row().payload)["taxes_and_charges"], OUT_STATE)

	def test_submit_then_close_and_done(self):
		fake = FakeOrders()
		self.process(fake)
		self.assertEqual(
			fake.written(),
			[
				("insert", "Customer"),
				("insert", "Contact"),
				("insert", "Sales Order"),
				("submit", "SO-1"),
				("close", "SO-1"),
			],
		)
		row = self.get_row()
		self.assertEqual(
			(row.status, row.tboindia_sales_order, row.tboindia_customer, row.attempts),
			("done", "SO-1", "CUST-1", 0),
		)
		self.assertEqual(json.loads(row.payload)["po_no"], row.key)
		self.assertEqual(fake.order()["status"], "Closed")
		self.assertTrue(fake.closed)
		fake.calls = []
		self.process(fake)  # done: never sent again
		self.assertEqual(fake.calls, [])

	def test_retry_finishes_a_half_done_order(self):
		fake = FakeOrders()
		fake.fail = {"submit": client_module.TboindiaError("unreachable", "ReadTimeout")}
		self.process(fake)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, row.tboindia_sales_order), ("pending", 1, "SO-1"))
		fake.fail, fake.calls = {}, []
		self.process(fake)
		self.assertEqual(fake.written(), [("submit", "SO-1"), ("close", "SO-1")])
		self.assertEqual(len(fake.records["Sales Order"]), 1)
		self.assertEqual((self.get_row().status, self.get_row().last_error), ("done", None))

		made = fake.order()  # the order as tboindia holds it
		for docstatus, status, expected in (
			(0, "Draft", [("submit", "SO-9"), ("close", "SO-9")]),
			(1, "To Deliver and Bill", [("close", "SO-9")]),
			(1, "Closed", []),
		):
			frappe.db.set_value(sync.DOCTYPE, self.row, "status", "pending")
			so = dict(made, name="SO-9", docstatus=docstatus, status=status, customer="C1")
			fake = FakeOrders(orders=[so])
			self.process(fake)
			self.assertEqual(fake.written(), expected)
			row = self.get_row()
			self.assertEqual(
				(row.status, row.tboindia_sales_order, row.tboindia_customer), ("done", "SO-9", "C1")
			)

	def test_row_already_done_under_lock_is_skipped(self):
		real = frappe.db.get_value
		locked = []

		def spy(doctype, *args, **kwargs):
			if doctype == sync.DOCTYPE and kwargs.get("for_update"):
				locked.append(args[0])
			return real(doctype, *args, **kwargs)

		never = patch.object(
			client_module.Client, "from_config", side_effect=AssertionError("must not call tboindia")
		)
		frappe.db.set_value(sync.DOCTYPE, self.row, "status", "done")
		with never, patch.object(frappe.db, "get_value", side_effect=spy):
			sync.process(self.row)
		self.assertEqual(locked, [self.row])  # the status is read under the row's lock
		for status, current in (("dry_run", "dry_run"), ("pending", "off")):
			frappe.db.set_value(sync.DOCTYPE, self.row, "status", status)
			set_mode(current)
			with never:
				sync.process(self.row)
			self.assertEqual((self.get_row().status, self.get_row().attempts), (status, 0))

	def test_unreachable_stays_pending_then_fails_at_cap_with_alert(self):
		fake = FakeOrders()
		fake.fail = {"find": client_module.TboindiaError("unreachable", "HTTP 502")}
		for attempt in range(1, sync.MAX_ATTEMPTS):
			self.process(fake)
			row = self.get_row()
			self.assertEqual(
				(row.status, row.attempts, row.last_error), ("pending", attempt, "unreachable: HTTP 502")
			)
		self.assertEqual(self.alerts(), [])
		self.process(fake)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts), ("failed", sync.MAX_ATTEMPTS))
		self.assertEqual(len(self.alerts()), 1)
		fake.fail, fake.calls = {}, []
		self.retry(fake)  # given up: the hourly job leaves it alone
		self.assertEqual(fake.calls, [])

	def test_an_unexpected_error_is_recorded_and_retried(self):
		with patch.object(orders, "build_order", side_effect=ValueError("boom")):
			self.process(FakeOrders())
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, row.last_error), ("pending", 1, "ValueError: boom"))
		self.assertEqual(self.alerts(), [])
		# a deadlock undid the transaction and its lock: raised, the row isn't written unlocked
		clash = frappe.QueryDeadlockError("Deadlock found when trying to get lock")
		with patch.object(customers, "resolve_customer", side_effect=clash):
			with self.assertRaises(frappe.QueryDeadlockError):
				self.process(FakeOrders())
		self.assertEqual(self.get_row().attempts, 1)

	def test_ambiguous_and_item_missing_fail_now_with_alert(self):
		name = frappe.db.get_value("GX Account", self.account, "account_name")
		fake = FakeOrders(customers=[{"name": "C1", "customer_name": name}])
		self.process(fake)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts), ("failed", 1))
		self.assertTrue(row.last_error.startswith("ambiguous_customer: "), row.last_error)
		self.assertEqual(len(self.alerts()), 1)
		self.assertEqual(fake.written(), [])

		second = self._queue(reference="NEFT-3")
		fake = FakeOrders(items=())
		self.process(fake, second)
		row = self.get_row(second)
		self.assertEqual((row.status, row.attempts), ("failed", 1))
		self.assertEqual(row.last_error, f"item_missing: {ITEM_CODE} isn't in tboindia")
		self.assertEqual(len(self.alerts()), 2)
		self.assertEqual(fake.written(), [])  # checked before any customer is made

		fake = FakeOrders()  # both fixed in tboindia: the hourly retry still takes failed rows
		self.retry(fake)
		self.assertEqual([self.get_row(r).status for r in (self.row, second)], ["done", "done"])

	def test_gst_the_order_cant_match_fails_now(self):
		# tboindia's 18 % Item Tax Template doesn't give the template's accounts 18 % in all
		wrong = {"GST 18% - TBO": {"Output Tax SGST - TBO": 2.5, "Output Tax CGST - TBO": 2.5}}
		fake = FakeOrders(item_taxes=wrong)
		self.process(fake)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts), ("failed", 1))
		self.assertTrue(row.last_error.startswith("tax_mismatch: "), row.last_error)
		self.assertEqual(len(self.alerts()), 1)
		self.assertNotIn(("insert", "Sales Order"), fake.written())
		# no Item Tax Template for the plan's rate: stopped before anything is written
		self.plan.db_set("gst_rate", 12)
		second = self._queue(reference="NEFT-12")
		fake = FakeOrders()
		self.process(fake, second)
		row = self.get_row(second)
		self.assertEqual(
			(row.status, row.last_error), ("failed", "tax_mismatch: GST 12% - TBO isn't in tboindia")
		)
		self.assertEqual(fake.written(), [])

	def test_a_row_stuck_on_one_error_alerts_once(self):
		name = frappe.db.get_value("GX Account", self.account, "account_name")
		ambiguous = FakeOrders(customers=[{"name": "C1", "customer_name": name}])
		for _ in range(3):
			self.process(ambiguous)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts), ("failed", 3))
		self.assertEqual(len(self.alerts()), 1)  # when it first failed, not every hour
		missing = FakeOrders(items=())
		self.process(missing)  # another error: alerted again
		self.assertEqual(len(self.alerts()), 2)
		for _ in range(5):
			self.process(missing)
		self.assertEqual((self.get_row().attempts, len(self.alerts())), (9, 2))
		self.process(missing)  # the 10th attempt: given up, alerted
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, len(self.alerts())), ("failed", 10, 3))

	def test_a_dry_run_failure_uses_no_attempt(self):
		set_mode("dry_run")
		down = FakeOrders()
		down.fail = {"find": client_module.TboindiaError("unreachable", "HTTP 502")}
		for _ in range(3):
			self.process(down)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, row.last_error), ("pending", 0, "unreachable: HTTP 502"))
		second = self._queue(reference="NEFT-6")
		self.process(FakeOrders(items=()), second)  # a person must act: failed and alerted, no attempt used
		row = self.get_row(second)
		self.assertEqual((row.status, row.attempts, len(self.alerts())), ("failed", 0, 1))
		set_mode("on")  # switched on: all ten tries are still there
		for attempt in range(1, sync.MAX_ATTEMPTS):
			self.process(down)
			self.assertEqual((self.get_row().status, self.get_row().attempts), ("pending", attempt))
		self.process(down)
		self.assertEqual((self.get_row().status, self.get_row().attempts), ("failed", sync.MAX_ATTEMPTS))

	def test_dry_run_stores_payload_and_writes_nothing(self):
		set_mode("dry_run")
		self.details = {
			"complete": True,
			"billingName": None,
			"address": dict(BILLING_ADDRESS, state="Karnataka"),
			"gstin": None,
		}
		fake = FakeOrders()
		self.process(fake)
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, row.tboindia_sales_order), ("dry_run", 0, None))
		payload = json.loads(row.payload)
		self.assertEqual(
			(payload["customer"], payload["po_no"], payload["items"][0]["rate"]), (None, row.key, 1180)
		)
		# a customer it would create: the state Core holds picks the template
		self.assertEqual(payload["taxes_and_charges"], OUT_STATE)
		self.assertEqual(fake.written(), [])
		self.assertIn(("get", OUT_STATE), fake.calls)
		fake.calls = []
		self.process(fake)  # still a dry run: not processed again
		self.assertEqual(fake.calls, [])

	def test_mode_on_resends_dry_run_rows(self):
		set_mode("dry_run")
		fake = FakeOrders()
		self.process(fake)
		self.assertEqual(self.get_row().status, "dry_run")
		fake.calls = []
		self.retry(fake)  # still a dry run: dry_run rows aren't taken
		self.assertEqual(fake.calls, [])
		set_mode("on")
		self.retry(fake)
		self.assertEqual(self.get_row().status, "done")
		self.assertIn(("insert", "Sales Order"), fake.written())

	def test_retry_pending_takes_the_oldest_first_and_at_most_a_batch(self):
		rows = [self.row] + [self._queue(reference=f"NEFT-R{i}") for i in range(4)]
		frappe.db.delete(sync.DOCTYPE, {"name": ("not in", rows)})  # only this test's rows
		frappe.db.set_value(sync.DOCTYPE, rows[1], "attempts", sync.MAX_ATTEMPTS)
		frappe.db.set_value(sync.DOCTYPE, rows[2], "status", "done")
		frappe.db.set_value(sync.DOCTYPE, rows[3], "status", "failed")
		seen = []
		with (
			patch.object(sync, "process", side_effect=seen.append),
			patch.object(sync, "BATCH", 2),
			patch.object(frappe.db, "commit") as commit,
		):
			sync.retry_pending()
			self.assertEqual(seen, [rows[0], rows[3]])
			self.assertGreaterEqual(commit.call_count, 2)
			seen.clear()
			set_mode("off")
			sync.retry_pending()
			self.assertEqual(seen, [])

	def test_retry_pending_goes_on_after_a_row_that_raised(self):
		second, third = self._queue(reference="NEFT-4"), self._queue(reference="NEFT-5")
		frappe.db.delete(sync.DOCTYPE, {"name": ("not in", [self.row, second, third])})
		seen = []
		raises = {self.row: RuntimeError("boom"), second: frappe.QueryTimeoutError("Lock wait timeout")}

		def process(name):
			seen.append(name)
			if name in raises:
				raise raises[name]

		with (
			patch.object(sync, "process", side_effect=process),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback") as rollback,
		):
			sync.retry_pending()
		self.assertEqual(seen, [self.row, second, third])
		self.assertEqual(rollback.call_count, 2)
		self.assertEqual(len(self.alerts()), 1)  # a row another worker holds isn't an alert

	def test_retry_pending_stops_starting_rows_after_its_time_budget(self):
		rows = [self.row] + [self._queue(reference=f"NEFT-T{i}") for i in range(2)]
		frappe.db.delete(sync.DOCTYPE, {"name": ("not in", rows)})
		seen = []
		with (
			patch.object(sync, "process", side_effect=seen.append),
			patch.object(sync, "monotonic", side_effect=[0, 10, sync.BUDGET_SECONDS + 1]),
			patch.object(frappe.db, "commit"),
		):
			sync.retry_pending()
		self.assertEqual(seen, [rows[0]])  # the rest wait for the next hour

	def test_a_job_timeout_is_recorded_then_raised(self):
		from rq.timeouts import JobTimeoutException

		timeout = JobTimeoutException("Task exceeded maximum timeout value (300 seconds)")
		with (
			patch.object(orders, "build_order", side_effect=timeout),
			patch.object(frappe.db, "commit") as commit,
		):
			for attempt in range(1, sync.MAX_ATTEMPTS + 1):
				commit.reset_mock()
				with self.assertRaises(JobTimeoutException):
					self.process(FakeOrders())
				commit.assert_called_once_with()  # kept, though the job then dies
				if attempt == 1:
					row = self.get_row()
					self.assertEqual(
						(row.status, row.attempts, row.last_error), ("pending", 1, "job timeout")
					)
		# a row that always times out still reaches the cap, with one alert
		row = self.get_row()
		self.assertEqual((row.status, row.attempts, len(self.alerts())), ("failed", sync.MAX_ATTEMPTS, 1))
		self._queue(reference="NEFT-TO")  # the hourly retry stops at a timeout too
		with (
			patch.object(sync, "process", side_effect=timeout),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback"),
		):
			with self.assertRaises(JobTimeoutException):
				sync.retry_pending()

	def _other_worker(self):
		"""A second database connection, as a job running at the same time has."""
		from frappe.database import get_db

		conf = frappe.conf
		other = get_db(
			socket=conf.db_socket,
			host=conf.db_host,
			port=conf.db_port,
			user=conf.db_user or conf.db_name,
			password=conf.db_password,
			cur_db_name=conf.db_name,
		)
		other.connect()
		self.addCleanup(other.close)
		return other

	def test_one_worker_at_a_time_per_account(self):
		"""Two rows of one account sent at the same time (the after-commit job and the hourly retry) must not
		both create the tboindia customer: the account's lock lets one worker in; the other's row waits,
		pending, with no attempt used."""
		other = self._other_worker()
		lock = sync._lock_name(self.account)
		self.assertEqual(other.sql("select get_lock(%s, 0)", (lock,))[0][0], 1)  # the other worker's
		second = self._queue(reference="NEFT-W2")
		fake = FakeOrders()
		with patch.object(sync, "LOCK_WAIT_SECONDS", 0):
			self.process(fake, second)
		row = self.get_row(second)
		self.assertEqual((row.status, row.attempts, row.last_error), ("pending", 0, None))
		self.assertEqual(fake.written(), [])
		other.sql("select release_lock(%s)", (lock,))
		self.process(fake)  # the other worker's row: it makes the customer
		self.process(fake, second)  # then this one finds it
		self.assertEqual(len(fake.records["Customer"]), 1)
		self.assertEqual([self.get_row(r).status for r in (self.row, second)], ["done", "done"])
		self.assertEqual(other.sql("select is_free_lock(%s)", (lock,))[0][0], 1)  # released after each row

	def test_the_lock_name_is_per_site_and_short_enough(self):
		"""core-test and production share a database server: a named lock is server-wide."""
		with patch.dict(frappe.local.conf, {"db_name": "_5f2a6c1e9b3d4a70"}):
			self.assertEqual(sync._lock_name("GXA-00942"), "gx_tboindia__5f2a6c1e9b3d4a70_GXA-00942")
		with patch.dict(frappe.local.conf, {"db_name": "x" * 60}):
			long_a, long_b = sync._lock_name("GXA-00001"), sync._lock_name("GXA-00002")
		self.assertLessEqual(len(long_a), 64)  # MariaDB's limit for a lock name
		self.assertTrue(long_a.startswith("gx_tboindia_"))
		self.assertNotEqual(long_a, long_b)

	def test_a_failed_lock_release_doesnt_hide_the_error(self):
		"""A job timeout mid-statement can break the connection: releasing the lock then fails, and the
		timeout must still be what's raised (the server frees the lock with the connection)."""
		from rq.timeouts import JobTimeoutException

		real = frappe.db.sql
		name = sync._lock_name(self.account)
		self.addCleanup(lambda: real("select release_lock(%s)", (name,)))

		def broken_release(query, *args, **kwargs):
			if "release_lock" in str(query):
				raise frappe.db.OperationalError(2013, "Lost connection to server during query")
			return real(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=broken_release):
			with self.assertRaises(JobTimeoutException):
				with sync._account_lock(self.account):
					raise JobTimeoutException("Task exceeded maximum timeout value (300 seconds)")

	def test_refused_and_not_configured_need_a_person(self):
		refused = client_module.TboindiaError("refused", "HTTP 417: ValidationError - Credit limit crossed")
		fake = FakeOrders()
		fake.fail = {"insert": refused}
		for attempt in (1, 2):
			self.process(fake)
			row = self.get_row()
			self.assertEqual((row.status, row.attempts), ("failed", attempt))
			self.assertEqual(len(self.alerts()), 1)  # at once, and once for the same error
		second = self._queue(reference="NEFT-NC")
		missing = client_module.TboindiaError("not_configured", "tboindia sync needs a URL, key and secret")
		with patch.object(client_module.Client, "from_config", side_effect=missing):
			sync.process(second)
		row = self.get_row(second)
		self.assertEqual((row.status, row.attempts, len(self.alerts())), ("failed", 1, 2))

	def test_done_and_dry_run_clear_the_last_error(self):
		down = FakeOrders()
		down.fail = {"find": client_module.TboindiaError("unreachable", "HTTP 502")}
		self.process(down)
		self.assertEqual(self.get_row().last_error, "unreachable: HTTP 502")
		set_mode("dry_run")
		self.process(FakeOrders())
		self.assertEqual((self.get_row().status, self.get_row().last_error), ("dry_run", None))
		set_mode("on")
		self.process(down)
		self.process(FakeOrders())
		self.assertEqual((self.get_row().status, self.get_row().last_error), ("done", None))

	def test_a_submitted_order_with_other_totals_is_not_closed(self):
		made = FakeOrders()
		made.fail = {"close": client_module.TboindiaError("unreachable", "ReadTimeout")}
		self.process(made)  # submitted, not closed
		self.assertEqual((made.order()["docstatus"], made.order()["status"]), (1, "To Deliver and Bill"))
		fake = FakeOrders(orders=[dict(made.order(), total_taxes_and_charges=0)])  # edited before closing
		self.process(fake)
		row = self.get_row()
		self.assertEqual(fake.written(), [])
		self.assertEqual(row.status, "failed")
		self.assertTrue(row.last_error.startswith("tax_mismatch: SO-1 "), row.last_error)

	def test_remark_text_exact(self):
		row = frappe._dict(gateway="payu", reference="TXN-1", sales_invoice="GX/26-27/0016")
		self.assertEqual(
			orders.remark(row),
			"GrowthX payment payu TXN-1; GST invoice GX/26-27/0016 issued by GrowthX Core. "
			"Record only: do not invoice.",
		)
		fake = FakeOrders()
		self.process(fake)
		self.assertEqual(
			fake.order()["terms"],
			"GrowthX payment manual NEFT-1; GST invoice none issued by GrowthX Core. "
			"Record only: do not invoice.",
		)

	def test_hourly_hook(self):
		from growthx_core import hooks

		self.assertIn("growthx_core.billing.tboindia.sync.retry_pending", hooks.scheduler_events["hourly"])

	def _export_row(self, reference="NEFT-EXPORT"):
		"""A payment recorded without a Core invoice while the client was billed outside India."""
		with patch.object(sync.billing_details, "is_export", return_value=True):
			return self._queue(reference=reference)

	def test_an_export_payment_without_an_invoice_has_no_gst(self):
		"""Recorded without a Core invoice for a client billed outside India: no GST, the plan's whole price.
		Decided when the payment was queued, as its commission is (is_export isn't asked again when it is sent;
		see the next test for a client billed in India again by then)."""
		row = self._export_row()
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "export"), 1)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, self.row, "export"), 0)  # queued in India
		self.details = dict(DUBAI_DETAILS)
		fake = FakeExportOrders()
		self.process(fake, row)
		order = fake.order()
		self.assertEqual(self.get_row(row).status, "done")
		self.assertEqual((order["place_of_supply"], order["taxes"]), ("96-Other Countries", []))
		self.assertEqual(order["is_export_with_gst"], 0)
		self.assertNotIn("taxes_and_charges", order)
		(line,) = order["items"]
		self.assertNotIn("item_tax_template", line)
		self.assertEqual(
			(line["rate"], order["grand_total"], order["total_taxes_and_charges"]), (1180, 1180, 0)
		)
		# no GST template or Item Tax Template is read
		self.assertEqual([c for c in fake.calls if c[0] == "get"], [])
		self.assertEqual(fake.written()[-2:], [("submit", "SO-1"), ("close", "SO-1")])

	def test_an_export_payment_is_never_sent_with_gst_after_the_client_moves_back(self):
		"""Queued as an export, but the client is billed in India by the time it is sent: the order would be
		either an export for an Indian customer or GST on an export sale. It stops for a person instead."""
		row = self._export_row()
		self.details = {"complete": True, "billingName": None, "address": BILLING_ADDRESS, "gstin": None}
		fake = FakeOrders()
		self.process(fake, row)
		state = self.get_row(row)
		name = frappe.db.get_value("GX Account", self.account, "account_name")
		self.assertEqual((state.status, state.attempts), ("failed", 1))
		self.assertEqual(
			state.last_error,
			f"customer_country_mismatch: Core's billing details for {name} changed since the payment: Core now"
			f" bills {name} in India, but billed this payment outside India",
		)
		self.assertEqual(fake.written(), [])

	def test_an_export_draft_with_gst_or_an_indian_place_of_supply_is_not_submitted(self):
		self.row = self._export_row()
		self.details = dict(DUBAI_DETAILS)
		made = FakeExportOrders()
		made.fail = {"submit": client_module.TboindiaError("unreachable", "ReadTimeout")}
		self.process(made)
		good = made.order()
		igst = dict(TEMPLATES[OUT_STATE][0], included_in_print_rate=1)
		drafts = {
			"GST added": dict(good, taxes=[igst], total_taxes_and_charges=180, net_total=1000),
			"place of supply in India": dict(good, place_of_supply="32-Kerala"),
			"export with GST": dict(good, is_export_with_gst=1),
			"another total": dict(good, grand_total=1000, net_total=1000),
		}
		for what, draft in drafts.items():
			with self.subTest(what):
				frappe.db.set_value(sync.DOCTYPE, self.row, {"status": "pending", "last_error": None})
				fake = FakeExportOrders(orders=[draft])
				self.process(fake)
				row = self.get_row()
				self.assertEqual(fake.written(), [])
				self.assertEqual(row.status, "failed")
				self.assertTrue(row.last_error.startswith("tax_mismatch: SO-1 "), row.last_error)
		# as made, it is submitted and closed
		frappe.db.set_value(sync.DOCTYPE, self.row, {"status": "pending", "last_error": None})
		fake = FakeExportOrders(orders=[good])
		self.process(fake)
		self.assertEqual(fake.written(), [("submit", "SO-1"), ("close", "SO-1")])
		self.assertEqual(self.get_row().status, "done")

	def test_our_customer_billed_abroad_now_gets_an_overseas_address_for_the_export_order(self):
		"""Our tboindia customer was made for the client in India; the client is now billed in Dubai and pays
		(an export): the customer gets an Overseas primary address, and the order is for it."""
		account = frappe.get_doc("GX Account", self.account)
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		ours = {
			"name": "C1",
			"owner": SYNC_USER,
			"customer_details": customers._marker(account),
			"gst_category": "Unregistered",
			"territory": "India",
		}
		kerala = dict(BILLING_ADDRESS_DOC, name="A1", links=link, owner=SYNC_USER)
		self.details = dict(DUBAI_DETAILS)
		row = self._export_row()
		fake = FakeExportOrders(customers=[ours], addresses=[kerala], contacts=[CONTACT_C1])
		self.process(fake, row)
		self.assertEqual(self.get_row(row).status, "done", self.get_row(row).last_error)
		new = fake.records["Address"][-1]
		self.assertEqual(
			(new["country"], new["gst_category"], new["is_primary_address"]),
			("United Arab Emirates", "Overseas", 1),
		)
		self.assertEqual(fake.records["Address"][0]["is_primary_address"], 0)  # by tboindia, not by Core
		self.assertNotIn("Address", [c[1] for c in fake.written() if c[0] == "update"])
		self.assertEqual(fake.order()["customer_address"], new["name"])
		self.assertEqual(fake.order()["place_of_supply"], "96-Other Countries")
		customer = fake.records["Customer"][0]
		self.assertEqual(
			(
				customer["gst_category"],
				customer["tax_id"],
				customer["territory"],
				customer["customer_primary_address"],
			),
			("Overseas", "100123456700003", "Rest Of The World", new["name"]),
		)

	def test_a_gstin_change_inside_india_sends_the_order_for_the_new_address_out_of_state(self):
		"""Our customer was made for the client in Kerala (32...); the client is now billed in Karnataka with a
		29... GSTIN: the customer gets a new primary Address, and the order is for it, with the Out-state
		template (IGST), not the Kerala address's In-state one."""
		account = frappe.get_doc("GX Account", self.account)
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		ours = {
			"name": "C1",
			"owner": SYNC_USER,
			"customer_details": customers._marker(account),
			"gstin": KERALA_GSTIN,
			"gst_category": "Registered Regular",
			"territory": "India",
		}
		kerala = dict(
			BILLING_ADDRESS_DOC,
			name="A1",
			links=link,
			owner=SYNC_USER,
			gstin=KERALA_GSTIN,
			gst_category="Registered Regular",
		)
		self.details = dict(KARNATAKA_DETAILS)
		fake = FakeOrders(customers=[ours], addresses=[kerala], contacts=[CONTACT_C1])
		self.process(fake)
		self.assertEqual(self.get_row().status, "done", self.get_row().last_error)
		old, new = fake.records["Address"]
		self.assertEqual(
			(new["state"], new["gstin"], new["is_primary_address"], old["is_primary_address"]),
			("Karnataka", KARNATAKA_GSTIN, 1, 0),
		)
		order = fake.order()
		self.assertEqual(
			(order["customer"], order["customer_address"], order["taxes_and_charges"]),
			("C1", new["name"], OUT_STATE),
		)
		customer = fake.records["Customer"][0]
		self.assertEqual(
			(customer["gstin"], customer["customer_primary_address"]), (KARNATAKA_GSTIN, new["name"])
		)

	def test_a_matched_customer_in_india_fails_an_export_payment_until_a_person_fixes_it(self):
		"""A matched tboindia customer that isn't ours is never written to: an export payment for a client whose
		customer there has an Indian address stops before anything is written, for a person to fix."""
		email = frappe.db.get_value("GX Account", self.account, "contact_email")
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		kerala = dict(BILLING_ADDRESS_DOC, name="A1", links=link)
		self.details = dict(DUBAI_DETAILS)
		row = self._export_row()
		fake = FakeExportOrders(customers=[{"name": "C1", "email_id": email}], addresses=[kerala])
		self.process(fake, row)
		state = self.get_row(row)
		self.assertEqual((state.status, state.attempts), ("failed", 1))
		label = DUBAI_DETAILS["billingName"]
		self.assertEqual(
			state.last_error,
			f"customer_country_mismatch: C1 in tboindia has an address in India; Core bills {label} outside India",
		)
		self.assertEqual(fake.written(), [])
		self.assertEqual(len(self.alerts()), 1)

	def _our_customer(self, abroad, address=True, contact=True):
		"""tboindia with our customer C1, its primary address in Dubai (Overseas) or Kerala, and its contact.
		`address`, `contact` False: a partial create left it without them."""
		account = frappe.get_doc("GX Account", self.account)
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		ours = {
			"name": "C1",
			"owner": SYNC_USER,
			"customer_details": customers._marker(account),
			"gst_category": "Overseas" if abroad else "Unregistered",
			"territory": "Rest Of The World" if abroad else "India",
		}
		doc = dict(
			DUBAI_ADDRESS_DOC if abroad else BILLING_ADDRESS_DOC, name="A1", links=link, owner=SYNC_USER
		)
		return FakeOrders(
			customers=[ours], addresses=[doc] if address else [], contacts=[CONTACT_C1] if contact else []
		)

	def _assert_changed_since_the_payment(self, fake, row, label, now, then, attempts=1):
		"""The row failed for a person, saying Core's billing details changed since the payment, and nothing
		was written to tboindia: our customer C1 is left as it is."""
		self.assertEqual(fake.written(), [])  # no insert or update of any kind
		state = self.get_row(row)
		self.assertEqual((state.status, state.attempts), ("failed", attempts))
		self.assertEqual(
			state.last_error,
			f"customer_country_mismatch: Core's billing details for {label} changed since the payment: Core"
			f" now bills {label} {now}, but billed this payment {then}; C1 in tboindia left as it is",
		)
		alerts = {"method": sync.ALERT, "creation": (">=", self.started), "reference_name": row}
		self.assertEqual(len(frappe.get_all("Error Log", alerts)), 1)

	def test_our_customer_is_left_abroad_when_the_client_moved_back_since_an_export_payment(self):
		"""Queued as an export (our customer in Dubai, as the client was); the client is billed in Kerala by the
		time it is sent. Our customer isn't moved to India first: the sale stops before anything is written.
		Also when a partial create left it without its Address or Contact: they aren't added first (the Address
		would be Core's Indian one, on the other side from this sale)."""
		self.details = {"complete": True, "billingName": None, "address": BILLING_ADDRESS, "gstin": None}
		label = frappe.db.get_value("GX Account", self.account, "account_name")
		for i, (address, contact) in enumerate(((True, True), (True, False), (False, False))):
			with self.subTest(address=address, contact=contact):
				row = self._export_row(reference=f"NEFT-EXPORT-{i}")
				fake = self._our_customer(abroad=True, address=address, contact=contact)
				self.process(fake, row)
				self._assert_changed_since_the_payment(fake, row, label, "in India", "outside India")

	def test_our_customer_is_left_in_india_when_the_client_moved_abroad_since_an_indian_payment(self):
		"""The reverse: queued as a sale in India (our customer in Kerala); the client is billed in Dubai by the
		time it is sent. Our customer isn't moved abroad first."""
		self.details = dict(DUBAI_DETAILS)
		fake = self._our_customer(abroad=False)
		self.process(fake)
		label = DUBAI_DETAILS["billingName"]
		self._assert_changed_since_the_payment(fake, self.row, label, "outside India", "in India")

	def test_a_dry_run_of_our_customer_after_the_client_moved_fails_the_same_and_writes_nothing(self):
		set_mode("dry_run")
		row = self._export_row()
		self.details = {"complete": True, "billingName": None, "address": BILLING_ADDRESS, "gstin": None}
		fake = self._our_customer(abroad=True)
		self.process(fake, row)
		label = frappe.db.get_value("GX Account", self.account, "account_name")
		self._assert_changed_since_the_payment(fake, row, label, "in India", "outside India", attempts=0)

	def test_our_customer_without_complete_details_on_the_other_side_fails_before_anything_is_written(self):
		"""Core's billing details are incomplete, so the order would follow our customer's address in tboindia,
		and that address is in Dubai for a sale in India. The sale stops before the missing Contact is added."""
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, self.row, "export"), 0)  # self.details: incomplete
		fake = self._our_customer(abroad=True, contact=False)
		self.process(fake)
		self.assertEqual(fake.written(), [])
		state = self.get_row()
		label = frappe.db.get_value("GX Account", self.account, "account_name")
		self.assertEqual((state.status, state.attempts), ("failed", 1))
		self.assertEqual(
			state.last_error,
			f"customer_country_mismatch: C1 in tboindia has an address in another country; Core bills {label}"
			" in India",
		)


@unittest.skipUnless(checkout.IC, "GST invoices need India Compliance (CI installs it)")
class TestTboindiaOrderTotals(IntegrationTestCase):
	"""The order's totals against Core's real GST invoices (made the way checkout makes them)."""

	PRODUCT = "gx-tbo-totals"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		checkout.ensure_erpnext_company()
		checkout.ensure_gst_company()

	def setUp(self):
		frappe.set_user("Administrator")
		self.patches = [
			patch.dict(frappe.local.conf, {"growthx_company": checkout.COMPANY}),
			patch("frappe.enqueue"),
		]
		for p in self.patches:
			p.start()
		set_mode("on")
		frappe.get_doc(
			{
				"doctype": "GX Product",
				"slug": self.PRODUCT,
				"product_name": "Totals",
				"availability": "available",
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "GX-TBO-TOTALS-CORE",
				"item_name": "Totals",
				"item_group": "Services",
				"stock_uom": "Nos",
				"is_stock_item": 0,
				**checkout.item_gst(),
			}
		).insert()

	def tearDown(self):
		for p in reversed(self.patches):
			p.stop()
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _paid_invoice(self, i, price, billing, gst_rate=18, days_before=0):
		"""Core's GST invoice for a plan at `price` and the queue row for its payment, paid `days_before`
		the invoice was made (a Record payment for an earlier payment)."""
		from growthx_core.billing import billing_details, payu, tax_invoice

		plan = frappe.get_doc(
			{
				"doctype": "GX Plan",
				"plan_id": f"{self.PRODUCT}-{i}",
				"product": self.PRODUCT,
				"plan_name": f"Totals {i}",
				"billing_interval": "month",
				"price": price,
				"gst_included": 1,
				"gst_rate": gst_rate,
				"is_active": 1,
				"item": "GX-TBO-TOTALS-CORE",
			}
		).insert()
		user, _ = accounts.create_customer_account(
			email=f"{self.PRODUCT}-{i}@example.com",
			full_name="Totals Test",
			company=f"Totals Co {i}",
			password="Long-Enough-Pass-91",
		)
		account = frappe.get_doc("GX Account", frappe.db.get_value("GX Account", {"user": user}))
		sub = frappe.get_doc(
			{
				"doctype": "GX Subscription",
				"account": account.name,
				"plan": plan.name,
				"status": "trialing",
				"price": price,
			}
		).insert(ignore_permissions=True)
		payu.ensure_customer(account)
		billing_details.save(account, {**checkout.KERALA, **billing})
		account.reload()
		si = payu._make_invoice(account, plan, tax_invoice.buyer(account, checkout.COMPANY))
		paid_on = frappe.utils.add_days(si.posting_date, -days_before)
		row = sync.queue_payment(account, sub.name, plan, f"PAYU-{i}", paid_on, "payu", price, si.name)
		return si, row

	def test_order_totals_match_core_invoice(self):
		karnataka = {
			"billingName": "Karnataka Traders",
			"city": "Bengaluru",
			"state": "Karnataka",
			"pincode": "560001",
			"gstin": "29AABCG1234M1ZK",
		}
		bengaluru = {"city": "Bengaluru", "state": "Karnataka", "pincode": "560001"}
		cases = (
			(150000, {}, IN_STATE, 18),
			(15, karnataka, OUT_STATE, 18),
			(10, {}, IN_STATE, 18),  # no GSTIN; ERPNext puts a paisa into Core's grand total here
			(1999, {}, IN_STATE, 18),  # and takes one out here
			(999, {}, IN_STATE, 5),  # a 5 % plan
			(999, bengaluru, OUT_STATE, 5),
		)
		for i, (price, billing, template, gst_rate) in enumerate(cases):
			with self.subTest(price=price, gst_rate=gst_rate, template=template):
				si, row = self._paid_invoice(i, price, billing, gst_rate)
				fake = FakeOrders(items=[f"GX-{self.PRODUCT.upper()}"])
				with patch.object(client_module.Client, "from_config", return_value=fake):
					sync.process(row)
				self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "status"), "done")
				order = fake.order()
				self.assertEqual((order["po_no"], order["po_date"]), (si.name, str(si.posting_date)))
				self.assertEqual(order["taxes_and_charges"], template)
				self.assertEqual(order["items"][0]["item_tax_template"], f"GST {gst_rate}% - TBO")
				self.assertEqual(
					(order["grand_total"], order["total_taxes_and_charges"], order["net_total"]),
					(si.grand_total, si.total_taxes_and_charges, si.net_total),
				)

	def test_a_customer_in_another_state_in_tboindia_only_changes_the_split(self):
		"""Core invoiced in-state (CGST + SGST 304.94 on ₹1,999); tboindia's customer is in Karnataka: IGST,
		304.93 there. Same total; the order is still checked, against ERPNext's own computation."""
		si, row = self._paid_invoice(0, 1999, {})
		email = frappe.db.get_value(
			"GX Account", frappe.db.get_value(sync.DOCTYPE, row, "account"), "contact_email"
		)
		link = [{"link_doctype": "Customer", "link_name": "C1"}]
		fake = FakeOrders(
			items=[f"GX-{self.PRODUCT.upper()}"],
			customers=[{"name": "C1", "email_id": email}],
			addresses=[{"name": "A1", "state": "Karnataka", "is_primary_address": 1, "links": link}],
		)
		with patch.object(client_module.Client, "from_config", return_value=fake):
			sync.process(row)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "status"), "done")
		order = fake.order()
		self.assertEqual((si.grand_total, si.total_taxes_and_charges), (1999, 304.94))
		self.assertEqual(
			(order["taxes_and_charges"], order["grand_total"], order["total_taxes_and_charges"]),
			(OUT_STATE, 1999, 304.93),
		)

	def test_a_back_dated_record_payment_is_accepted(self):
		"""Core dates the invoice the day it's made, so an earlier payment recorded today has a PO date
		after the payment day. ERPNext refuses a delivery date before the PO date."""
		si, row = self._paid_invoice(0, 1180, {}, days_before=4)
		fake = FakeOrders(items=[f"GX-{self.PRODUCT.upper()}"])
		with patch.object(client_module.Client, "from_config", return_value=fake):
			sync.process(row)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "status"), "done")
		order = fake.order()
		invoiced, paid = str(si.posting_date), str(frappe.utils.add_days(si.posting_date, -4))
		self.assertEqual(
			(order["transaction_date"], order["po_date"], order["delivery_date"]), (paid, invoiced, invoiced)
		)
		self.assertEqual(order["items"][0]["delivery_date"], invoiced)

	def test_an_export_invoice_makes_an_order_without_gst(self):
		"""Core's invoice for a client outside India (an export, no GST): the order has no tax rows, place of
		supply 96-Other Countries and Core's total, and the customer it creates is Overseas."""
		from growthx_core.setup import gst

		year = gst.naming_fiscal_year(
			frappe._dict(posting_date=frappe.utils.nowdate(), company=checkout.COMPANY)
		)
		frappe.db.set_single_value(
			"GX Billing Settings", {"lut_arn": checkout.TEST_ARN, "lut_financial_year": f"20{year}"}
		)
		si, row = self._paid_invoice(0, 1999, checkout.DUBAI)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "export"), 1)  # from Core's invoice
		self.assertEqual(
			(si.place_of_supply, si.total_taxes_and_charges, si.grand_total), ("96-Other Countries", 0, 1999)
		)
		fake = FakeExportOrders(items=[f"GX-{self.PRODUCT.upper()}"])
		with patch.object(client_module.Client, "from_config", return_value=fake):
			sync.process(row)
		self.assertEqual(frappe.db.get_value(sync.DOCTYPE, row, "status"), "done")
		order = fake.order()
		self.assertEqual(
			(order["po_no"], order["place_of_supply"], order["taxes"]), (si.name, "96-Other Countries", [])
		)
		self.assertNotIn("item_tax_template", order["items"][0])
		self.assertEqual(
			(order["grand_total"], order["total_taxes_and_charges"], order["net_total"]),
			(si.grand_total, si.total_taxes_and_charges, si.net_total),
		)
		customer = fake.records["Customer"][0]
		address = fake.records["Address"][0]
		self.assertEqual(
			(customer["gst_category"], customer["customer_type"], customer["tax_id"]),
			("Overseas", "Company", checkout.DUBAI["taxId"]),
		)
		self.assertEqual(
			(address["country"], address["gst_category"], address["city"]),
			("United Arab Emirates", "Overseas", "Dubai"),
		)
		self.assertEqual(order["customer_address"], address["name"])


class FakeExportOrders(FakeOrders):
	"""FakeOrders that also totals an order without tax rows (an export payment), as ERPNext does: the line's
	amount, no GST."""

	def insert(self, doc):
		if doc["doctype"] != "Sales Order" or doc.get("taxes"):
			return super().insert(doc)
		with patch(f"{__name__}.erpnext_totals", side_effect=_untaxed_totals):
			return super().insert(doc)


def _untaxed_totals(doc, *args):
	from frappe.utils import flt

	(item,) = doc["items"]
	amount = flt(item["rate"]) * flt(item["qty"])
	return {"net_total": amount, "total_taxes_and_charges": 0, "grand_total": amount}
