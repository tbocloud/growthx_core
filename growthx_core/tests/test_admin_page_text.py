"""Product-site page text in the /content portal: admin.page_texts / page_text / save_page_text_draft /
publish_page_text / page_text_versions / restore_page_text_version / discard_page_text_draft /
page_text_preview_link."""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import page_text as pt
from growthx_core.api.v1 import admin, admin_page_text
from growthx_core.tests.test_page_text_store import EXACT

EDITOR_ROLE = "GrowthX Content Editor"
V1 = EXACT
V2 = {"t": "Second"}
CONFLICT = (409, "edit_conflict")
SECRET = "preview-test-secret-0123456789abcdef"  # at least 32 characters, as website_refresh.secret needs
NOW = 1765790000
# GXT-{#####} counts in tabSeries under "": frappe parses a format autoname's braced part on its own.
SERIES_KEY = ""


def _series() -> int:
	return frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name`=%s", (SERIES_KEY,))[0][0]


def _set_series(current: int):
	frappe.db.sql("UPDATE `tabSeries` SET `current`=%s WHERE `name`=%s", (current, SERIES_KEY))


def _call(fn, **data):
	frappe.local.form_dict = frappe._dict(data)
	frappe.local.request = None
	with patch.object(frappe.db, "rollback"):  # an error response would drop the test's setup
		response = fn()
	return response.status_code, json.loads(response.get_data())


def _error(result):
	status, body = result
	return status, body.get("error", {}).get("code")


class TestAdminPageText(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.delete(pt.VERSION)  # all rolled back in tearDown
		frappe.db.delete(pt.PAGE_TEXT)
		frappe.db.delete("GX Audit Log", {"reference_doctype": pt.PAGE_TEXT})
		self.editor = self._user(EDITOR_ROLE, "Sree")
		frappe.set_user(self.editor)
		frappe.local.gx_token = "test-token"
		patcher = patch("growthx_core.website_refresh.request_refresh")
		self.refresh = patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.db.rollback()

	def _user(self, role, first_name):
		"""A new user with `role`; the caller stays who it was."""
		current = frappe.session.user
		frappe.set_user("Administrator")
		email = f"gx-{uuid.uuid4().hex[:8]}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": first_name, "send_welcome_email": 0}
		).insert(ignore_permissions=True).add_roles(role)
		frappe.set_user(current)
		return email

	def _save(self, path, values, expected=None, site="stayvex"):
		return _call(
			admin.save_page_text_draft, site=site, path=path, values=values, expectedDraftUpdatedAt=expected
		)

	def _publish(self, path, expected, note=None, site="stayvex"):
		return _call(
			admin.publish_page_text, site=site, path=path, expectedDraftUpdatedAt=expected, note=note
		)

	def _read(self, path, site="stayvex"):
		return _call(admin.page_text, site=site, path=path)[1]

	def _preview(self, path="/about", site="stayvex", secret=SECRET):
		"""admin.page_text_preview_link at NOW, with `secret` as stayvex's (only)."""
		secrets = {"stayvex": secret} if secret else {}
		with (
			patch.dict(frappe.conf, {"growthx_revalidate_secrets": secrets}),
			patch.object(admin_page_text.time, "time", return_value=NOW),
		):
			return _call(admin.page_text_preview_link, site=site, path=path)

	def _audited(self, action, path="/about", details=None):
		filters = {"action": action, "reference_name": pt.record_name("stayvex", path)}
		if details is not None:
			filters["details"] = details
		return frappe.db.exists("GX Audit Log", filters)

	# ------------------------------------------------------------ reading

	def test_new_page_reads_empty(self):
		status, body = _call(admin.page_text, site="stayvex", path="/about")
		self.assertEqual(status, 200, body)
		self.assertEqual(
			(body["site"], body["path"], body["draft"], body["published"], body["draftUpdatedAt"]),
			("stayvex", "/about", {}, {}, None),
		)
		self.assertIs(body["hasDraft"], False)
		self.assertEqual(
			(body["draftUpdatedBy"], body["publishedAt"], body["publishedBy"]), (None, None, None)
		)

	def test_pages_list_summaries_sorted_by_path(self):
		self._save("/pricing", V1)
		self._save(pt.SHARED, V2)
		about = self._save("/about", V2)[1]
		self._publish("/about", about["draftUpdatedAt"])
		self._save("/about", V2, site="willpex")  # another site's page
		status, body = _call(admin.page_texts, site="stayvex")
		self.assertEqual(status, 200, body)
		items = body["items"]
		self.assertEqual([i["path"] for i in items], ["/about", "/pricing", pt.SHARED])
		self.assertEqual(
			set(items[0]),
			{"path", "hasDraft", "draftUpdatedAt", "draftUpdatedBy", "publishedAt", "publishedBy"},
		)
		self.assertEqual([i["hasDraft"] for i in items], [False, True, True])
		self.assertEqual((items[0]["publishedBy"], items[1]["publishedAt"]), ("Sree", None))

	# ------------------------------------------------------------ save and publish

	def test_save_then_publish_keeps_a_version_and_refreshes(self):
		status, saved = self._save("/about", V1)
		self.assertEqual(status, 200, saved)
		self.assertEqual(saved["draft"], V1)  # exact text (Review Focus 1)
		self.assertEqual((saved["published"], saved["hasDraft"], saved["draftUpdatedBy"]), ({}, True, "Sree"))
		self.assertEqual(self._read("/about")["draft"], V1)  # and as stored

		status, body = self._publish("/about", saved["draftUpdatedAt"], note="Hero copy")
		self.assertEqual(status, 200, body)
		page, version = body["page"], body["version"]
		self.assertEqual(page["published"], V1)
		self.assertFalse(page["hasDraft"])
		self.assertEqual((page["publishedBy"], page["draftUpdatedAt"]), ("Sree", saved["draftUpdatedAt"]))
		self.assertEqual(
			(version["note"], version["publishedBy"], version["publishedAt"]),
			("Hero copy", "Sree", page["publishedAt"]),
		)
		self.assertEqual(self._read("/about")["published"], V1)

		versions = _call(admin.page_text_versions, site="stayvex", path="/about")[1]
		self.assertEqual((versions["total"], versions["items"]), (1, [version]))
		self.refresh.assert_called_once_with("stayvex", ["/about"])
		self.assertTrue(self._audited("content.page_text_saved", details="stayvex /about"))
		self.assertTrue(
			self._audited(
				"content.page_text_published", details=f"stayvex /about ({version['id']}): Hero copy"
			)
		)

	def test_shared_publish_refreshes_home(self):
		saved = self._save(pt.SHARED, V2)[1]
		self.assertEqual(self._publish(pt.SHARED, saved["draftUpdatedAt"])[0], 200)
		self.refresh.assert_called_once_with("stayvex", ["/"])

	def test_back_to_original(self):
		saved = self._save("/pricing", {})[1]
		status, body = self._publish("/pricing", saved["draftUpdatedAt"])
		self.assertEqual(status, 200, body)
		self.assertEqual((body["page"]["published"], body["page"]["hasDraft"]), ({}, False))
		saved = self._save("/about", V1)[1]
		self._publish("/about", saved["draftUpdatedAt"])
		saved = self._save("/about", {}, saved["draftUpdatedAt"])[1]
		body = self._publish("/about", saved["draftUpdatedAt"])[1]
		self.assertEqual((body["page"]["published"], body["page"]["hasDraft"]), ({}, False))

	# ------------------------------------------------------------ edit conflicts

	def test_stale_draft_conflicts(self):
		saved = self._save("/about", V1)[1]
		name = pt.record_name("stayvex", "/about")
		later = frappe.utils.now_datetime() + timedelta(minutes=1)
		frappe.db.set_value(pt.PAGE_TEXT, name, "draft_updated_at", later, update_modified=False)
		stale = saved["draftUpdatedAt"]
		self.assertEqual(_error(self._save("/about", V2, stale)), CONFLICT)
		self.assertEqual(_error(self._publish("/about", stale)), CONFLICT)
		self.assertEqual(_error(self._save("/about", V2)), CONFLICT)  # "I saw no draft"
		self.assertEqual(_error(self._save("/about", V2, "not-a-date")), CONFLICT)
		self.assertEqual(
			_error(
				_call(
					admin.discard_page_text_draft, site="stayvex", path="/about", expectedDraftUpdatedAt=stale
				)
			),
			CONFLICT,
		)
		# A record with a draft but no draft time (as desk can leave it): an unreadable value still fails.
		frappe.db.set_value(pt.PAGE_TEXT, name, "draft_updated_at", None, update_modified=False)
		self.assertEqual(_error(self._save("/about", V2, "not-a-date")), CONFLICT)
		self.assertEqual((self._read("/about")["draft"], self._read("/about")["published"]), (V1, {}))
		self.refresh.assert_not_called()

	def test_second_first_save_conflicts(self):
		self.assertEqual(self._save("/about", V1)[0], 200)
		frappe.set_user(self._user(EDITOR_ROLE, "Anu"))
		self.assertEqual(_error(self._save("/about", V2)), CONFLICT)
		# Both opened the page before either saved: B's lookup misses A's record and the unique site_path
		# stops the second insert (Review Focus 2).
		with patch.object(pt, "record_name", return_value=None):
			self.assertEqual(_error(self._save("/about", V2)), CONFLICT)
		self.assertEqual(frappe.db.count(pt.PAGE_TEXT, {"site_path": "stayvex:/about"}), 1)
		self.assertEqual(self._read("/about")["draft"], V1)

	def test_series_behind_is_an_error_not_a_conflict(self):
		"""A name clash means the counter is behind the records (say after a restore), not a race. As
		edit_conflict it would refuse every new page's first save for ever, with nothing logged."""
		self.assertEqual(self._save("/about", V1)[0], 200)
		current = _series()  # the counter this test winds back
		self.assertEqual(pt.record_name("stayvex", "/about"), f"GXT-{current:05d}")
		self.addCleanup(_set_series, current)  # never leave it behind
		_set_series(current - 1)  # the next name is the one /about already has
		status, body = self._save("/pricing", V2)
		self.assertEqual((status, body.get("error", {}).get("code")), (500, "internal_error"), body)
		self.assertTrue(frappe.db.exists("Error Log", body["error"]["reference"]))
		self.assertIsNone(pt.record_name("stayvex", "/pricing"))

	# ------------------------------------------------------------ history, restore and discard

	def test_restore_copies_into_draft_only(self):
		saved = self._save("/about", V1)[1]
		v1 = self._publish("/about", saved["draftUpdatedAt"])[1]["version"]["id"]
		saved = self._save("/about", V2, saved["draftUpdatedAt"])[1]
		v2 = self._publish("/about", saved["draftUpdatedAt"])[1]["version"]["id"]
		versions = _call(admin.page_text_versions, site="stayvex", path="/about")[1]
		self.assertEqual([v["id"] for v in versions["items"]], [v2, v1])  # newest first
		second = _call(admin.page_text_versions, site="stayvex", path="/about", page=2, pageSize=1)[1]
		self.assertEqual(([v["id"] for v in second["items"]], second["total"]), ([v1], 2))
		self.refresh.reset_mock()

		status, body = _call(
			admin.restore_page_text_version,
			site="stayvex",
			path="/about",
			version=v1,
			expectedDraftUpdatedAt=saved["draftUpdatedAt"],
		)
		self.assertEqual(status, 200, body)
		self.assertEqual((body["draft"], body["published"], body["hasDraft"]), (V1, V2, True))
		self.refresh.assert_not_called()
		self.assertTrue(self._audited("content.page_text_restored", details=f"stayvex /about ({v1})"))

	def test_restore_refuses_other_pages_versions(self):
		saved = self._save("/pricing", V2)[1]
		pricing = self._publish("/pricing", saved["draftUpdatedAt"])[1]["version"]["id"]
		saved = self._save("/about", V2, site="willpex")[1]
		other_site = self._publish("/about", saved["draftUpdatedAt"], site="willpex")[1]["version"]["id"]
		saved = self._save("/about", V1)[1]
		for version in (pricing, other_site, "GXV-99999"):
			result = _call(
				admin.restore_page_text_version,
				site="stayvex",
				path="/about",
				version=version,
				expectedDraftUpdatedAt=saved["draftUpdatedAt"],
			)
			self.assertEqual(_error(result), (404, "not_found"), version)
		self.assertEqual(self._read("/about")["draft"], V1)

	def test_discard_resets_draft_to_published(self):
		saved = self._save("/about", V1)[1]
		self._publish("/about", saved["draftUpdatedAt"])
		saved = self._save("/about", V2, saved["draftUpdatedAt"])[1]
		status, body = _call(
			admin.discard_page_text_draft,
			site="stayvex",
			path="/about",
			expectedDraftUpdatedAt=saved["draftUpdatedAt"],
		)
		self.assertEqual(status, 200, body)
		self.assertEqual((body["draft"], body["hasDraft"]), (V1, False))
		self.assertTrue(self._audited("content.page_text_discarded", details="stayvex /about"))

	# ------------------------------------------------------------ input, roles and audit

	def test_input_checks(self):
		cases = [
			(admin.save_page_text_draft, {"site": "growthx", "path": "/about", "values": V2}, "site"),
			(admin.page_text, {"site": "growthx", "path": "/about"}, "site"),
			(admin.save_page_text_draft, {"site": "stayvex", "path": "/blog/x", "values": V2}, "path"),
			(admin.save_page_text_draft, {"site": "stayvex", "path": "/about", "values": ["a"]}, "values"),
			(
				admin.save_page_text_draft,
				{"site": "stayvex", "path": "/about", "values": {"h": "<b>"}},
				"values",
			),
			(admin.save_page_text_draft, {"site": "stayvex", "path": "/about"}, "values"),
			(admin.publish_page_text, {"site": "stayvex", "path": "/about", "note": "x" * 201}, "note"),
		]
		for fn, data, field in cases:
			status, body = _call(fn, **data)
			self.assertEqual(status, 422, (fn.__name__, data, body))
			self.assertIn(field, body["error"].get("fields", {}), (fn.__name__, data, body))
		self.assertEqual(_error(self._publish("/about", None)), (404, "not_found"))
		self.assertEqual(frappe.db.count(pt.PAGE_TEXT), 0)

	def test_roles(self):
		endpoints = (
			admin.page_texts,
			admin.page_text,
			admin.save_page_text_draft,
			admin.publish_page_text,
			admin.page_text_versions,
			admin.restore_page_text_version,
			admin.discard_page_text_draft,
		)
		frappe.set_user("Guest")
		frappe.local.gx_token = None
		for fn in endpoints:
			self.assertEqual(_call(fn, site="stayvex", path="/about")[0], 401, fn.__name__)
		frappe.local.gx_token = "test-token"
		frappe.set_user(self._user("GrowthX Customer", "Cu"))
		for fn in endpoints:
			self.assertEqual(_call(fn, site="stayvex", path="/about")[0], 403, fn.__name__)
		frappe.set_user(self._user("GrowthX Admin", "Ad"))
		self.assertEqual(self._save("/about", V1)[0], 200)

	# ------------------------------------------------------------ preview links

	def test_preview_link_is_signed_and_expires(self):
		audits = frappe.db.count("GX Audit Log")
		status, body = self._preview("/about/")
		self.assertEqual(status, 200, body)
		self.assertEqual(set(body), {"url", "expiresAt"})
		url = urlsplit(body["url"])
		self.assertEqual((url.scheme, url.netloc, url.path), ("https", "stayvex.in", "/api/preview"))
		params = parse_qs(url.query)
		self.assertEqual(set(params), {"path", "exp", "sig"})
		self.assertEqual((params["path"], params["exp"]), (["/about"], ["1765790600"]))
		self.assertEqual(
			params["sig"],
			[hmac.new(SECRET.encode(), b"preview:1765790600:/about", hashlib.sha256).hexdigest()],
		)
		self.assertEqual(
			body["expiresAt"],
			datetime.fromtimestamp(1765790600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
		)
		# It writes nothing.
		self.assertEqual((frappe.db.count("GX Audit Log"), frappe.db.count(pt.PAGE_TEXT)), (audits, 0))

	def test_preview_refuses_bad_paths(self):
		# Review Focus 3: the site redirects to `path`, so it must stay on the site's own domain. Paths that
		# resolve to //host (dot segments, %2e) or that re-split the signed message (:) are refused too.
		paths = (
			"//evil.example",
			"/\\evil.example",
			"https://evil.example",
			"_shared",
			"/blog/x",
			"/a/..//evil.example",
			"/%2e%2e//evil.example",
			"/x:/about",
			"/a/./b",
			"/a/..",
			"/.hidden",
		)
		for path in paths:
			status, body = self._preview(path)
			self.assertEqual(status, 422, (path, body))
			self.assertIn("path", body["error"].get("fields", {}), (path, body))

	def test_preview_plain_paths(self):
		status, body = self._preview("/")
		self.assertEqual(status, 200, body)
		params = parse_qs(urlsplit(body["url"]).query)
		self.assertEqual(params["path"], ["/"])
		self.assertEqual(
			params["sig"], [hmac.new(SECRET.encode(), b"preview:1765790600:/", hashlib.sha256).hexdigest()]
		)
		status, body = self._preview("/features/channel-manager")
		self.assertEqual(status, 200, body)
		self.assertEqual(parse_qs(urlsplit(body["url"]).query)["path"], ["/features/channel-manager"])

	def test_preview_without_secret(self):
		self.assertEqual(_error(self._preview(secret=None)), (409, "preview_unavailable"))
		self.assertEqual(_error(self._preview(site="willpex")), (409, "preview_unavailable"))  # per site

	def test_preview_roles(self):
		self.assertEqual(self._preview()[0], 200)  # the editor
		frappe.set_user(self._user("GrowthX Customer", "Cu"))
		self.assertEqual(self._preview()[0], 403)

	def test_audit_log_lists_page_text(self):
		self._save("/about", V1)
		frappe.set_user(self._user("GrowthX Admin", "Ad"))
		rows = _call(admin.audit_log, entityType="content")[1]["items"]
		self.assertIn(
			("page_text_saved", "content", "/about"),
			{(r["action"], r["entityType"], r["entityLabel"]) for r in rows},
		)
