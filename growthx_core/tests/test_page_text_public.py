"""Page text for the product sites' servers: content.page_texts (published, guest) and
content.page_texts_draft (previews), which only the product server's own key opens. That key
(`growthx_product_web_key`) lifts the content.* limit and is never the website's key."""

import ipaddress
import json
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from growthx_core import page_text as pt
from growthx_core.api.v1 import _core, content, referral
from growthx_core.tests.test_page_text_store import EXACT

WEB_KEY = "w" * 40
PRODUCT_KEY = "p" * 40
SERVER_IP = "10.0.0.1"
VERSION_RE = r"^[0-9a-f]{16}$"

D = {"about.title": "Draft about", "about.points": ["One", "Two"]}
P = {"about.title": "Published about"}
D2 = {"pricing.title": "Draft pricing"}
# `&`, double quotes, an apostrophe, ₹, an emoji and Malayalam (EXACT), plus a pair of single quotes.
EXACT_VALUES = {**EXACT, "q": "'single' & \"double\""}


def _keys():
	return patch.dict(frappe.conf, {"growthx_web_key": WEB_KEY, "growthx_product_web_key": PRODUCT_KEY})


@contextmanager
def _server_request(key=None, client_ip=None, request_ip=SERVER_IP):
	"""A request from a site's server, as in test_referral_clicks (a real request, so the keys count)."""
	headers = {}
	if key is not None:
		headers["X-GrowthX-Web-Key"] = key
	if client_ip is not None:
		headers["X-GrowthX-Client-IP"] = client_ip
	frappe.local.request = MagicMock()
	frappe.local.request_ip = request_ip
	with patch(
		"frappe.get_request_header", side_effect=lambda name, default=None: headers.get(name, default)
	):
		yield


def _call_as_server(fn, key=None, client_ip=None, request_ip=SERVER_IP, **data):
	frappe.local.form_dict = frappe._dict(data)
	with _server_request(key, client_ip, request_ip), patch.object(frappe.db, "rollback"):
		response = fn()  # (rollback patched: an error response would drop the test's records)
	return response.status_code, json.loads(response.get_data())


def _error(result):
	status, body = result
	return status, body.get("error", {}).get("code")


def _record(path, site="stayvex", draft=None, published=None, **fields):
	return frappe.get_doc(
		{
			"doctype": pt.PAGE_TEXT,
			"site": site,
			"path": path,
			"draft": pt.dumps(draft) if draft is not None else None,
			"published": pt.dumps(published) if published is not None else None,
			**fields,
		}
	).insert(ignore_permissions=True)


def _fresh_ip() -> str:
	"""Rate-limit counters live in Redis for a minute and outlast the test's rollback."""
	return str(ipaddress.IPv6Address(uuid.uuid4().int))


class TestPageTextPublic(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.delete(pt.PAGE_TEXT)  # all rolled back in tearDown
		now = now_datetime()
		self.about = _record(
			"/about",
			draft=D,
			published=P,
			draft_updated_at=now - timedelta(minutes=5),
			published_at=now - timedelta(hours=2),
		)
		self.pricing = _record("/pricing", draft=D2, draft_updated_at=now - timedelta(minutes=1))
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None
		frappe.db.rollback()

	def test_public_returns_published_only(self):
		frappe.set_user("Administrator")
		_record("/about", site="willpex", published={"x": "Other site"}, published_at=now_datetime())
		frappe.set_user("Guest")
		status, body = _call_as_server(content.page_texts, site="stayvex")
		self.assertEqual(status, 200, body)
		self.assertEqual(body["site"], "stayvex")
		self.assertEqual(body["pages"], {"/about": P})
		self.assertRegex(body["version"], VERSION_RE)

	def test_exact_text_comes_back_unchanged(self):
		"""Through the sites' response path, as published and as drafted (Review Focus 1)."""
		frappe.set_user("Administrator")
		now = now_datetime()
		_record("/exact", draft=EXACT_VALUES, published=EXACT_VALUES, draft_updated_at=now, published_at=now)
		frappe.set_user("Guest")
		status, body = _call_as_server(content.page_texts, site="stayvex")
		self.assertEqual(status, 200, body)
		self.assertEqual(body["pages"]["/exact"], EXACT_VALUES)
		with _keys():
			status, body = _call_as_server(content.page_texts_draft, key=PRODUCT_KEY, site="stayvex")
		self.assertEqual(status, 200, body)
		self.assertEqual(body["pages"]["/exact"], EXACT_VALUES)

	def test_version_changes_on_publish(self):
		before = _call_as_server(content.page_texts, site="stayvex")[1]["version"]
		self.assertEqual(_call_as_server(content.page_texts, site="stayvex")[1]["version"], before)
		frappe.db.set_value(
			pt.PAGE_TEXT, self.pricing.name, {"published": pt.dumps(D2), "published_at": now_datetime()}
		)
		status, body = _call_as_server(content.page_texts, site="stayvex")
		self.assertEqual(status, 200, body)
		self.assertNotEqual(body["version"], before)
		self.assertEqual(body["pages"], {"/about": P, "/pricing": D2})

	def test_draft_needs_the_product_key(self):
		frappe.set_user("Administrator")
		_record("/contact", published={"c": "Live only"}, published_at=now_datetime())  # no draft
		frappe.set_user("Guest")
		with _keys():
			for key in (None, WEB_KEY, "x" * 40):
				status, body = _call_as_server(content.page_texts_draft, key=key, site="stayvex")
				self.assertEqual(_error((status, body)), (403, "forbidden"), key)
				self.assertEqual(
					body["error"]["message"], "This endpoint is for the GrowthX website's server only."
				)
			status, body = _call_as_server(content.page_texts_draft, key=PRODUCT_KEY, site="stayvex")
		self.assertEqual(status, 200, body)
		self.assertEqual(body["site"], "stayvex")
		self.assertEqual(body["pages"], {"/about": D, "/pricing": D2})  # an empty draft is left out
		self.assertRegex(body["version"], VERSION_RE)

	def test_product_key_is_not_the_website_key(self):
		with _keys():
			with _server_request(PRODUCT_KEY, client_ip="203.0.113.9"):
				self.assertFalse(_core.has_web_key())
				self.assertTrue(_core.has_product_web_key())
				self.assertEqual(_core.client_ip(), SERVER_IP)  # the forwarded IP is not trusted
			with _server_request(WEB_KEY):
				self.assertTrue(_core.has_web_key())
				self.assertFalse(_core.has_product_web_key())
			frappe.local.request = None
			self.assertFalse(_core.has_product_web_key())  # no request: never
			result = _call_as_server(
				referral.record_click, key=PRODUCT_KEY, client_ip="203.0.113.9", code="ANY-CODE"
			)
			self.assertEqual(_error(result), (403, "forbidden"))
		with patch.dict(frappe.conf, {"growthx_product_web_key": ""}), _server_request(""):
			self.assertFalse(_core.has_product_web_key())  # not configured: nothing matches

	def test_product_key_lifts_the_limit_on_content_only(self):
		frappe.flags.gx_enforce_rate_limits = True
		try:
			with _keys():
				ip = _fresh_ip()
				for i in range(61):
					status, body = _call_as_server(
						content.site, key=PRODUCT_KEY, request_ip=ip, site="stayvex"
					)
					self.assertEqual(status, 200, (i, body))
				ip = _fresh_ip()
				for i in range(60):
					status, body = _call_as_server(content.site, request_ip=ip, site="stayvex")
					self.assertEqual(status, 200, (i, body))
				result = _call_as_server(content.site, request_ip=ip, site="stayvex")
				self.assertEqual(_error(result), (429, "rate_limited"))
		finally:
			frappe.flags.gx_enforce_rate_limits = False

	def test_unknown_site(self):
		for site in ("growthx", "nope"):
			self.assertEqual(
				_error(_call_as_server(content.page_texts, site=site)), (404, "site_not_found"), site
			)
		with _keys():
			result = _call_as_server(content.page_texts_draft, key=PRODUCT_KEY, site="growthx")
		self.assertEqual(_error(result), (404, "site_not_found"))
