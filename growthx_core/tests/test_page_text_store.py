"""GX Page Text and GX Page Text Version: the generic checks in page_text and the two controllers."""

import json

import frappe
from frappe.tests import IntegrationTestCase

from growthx_core import page_text as pt

EXACT = {"t": 'Hotels & Resorts — "best" it\'s ₹999 🙂 ഹോട്ടൽ', "l": ["a & b", "it's"]}


def _record(**kw):
	return frappe.get_doc({"doctype": pt.PAGE_TEXT, "site": "stayvex", "path": "/about", **kw})


class TestPageTextStore(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_paths(self):
		self.assertIsNone(pt.path_problem("_shared"))
		self.assertEqual(pt.clean_path(" /about/ "), "/about")
		self.assertIsNone(pt.path_problem(pt.clean_path("/about/")))
		for bad in ("about", "/blog/a-post", "//evil.example", "/a b", "/" + "a" * 200, "_Shared", "/\\evil"):
			self.assertIsNotNone(pt.path_problem(pt.clean_path(bad)), bad)

	def test_values(self):
		self.assertIsNone(
			pt.values_problem({"home.hero.title": "Hotels & *Resorts*", "faq.items": ["a", "b"], "x": ""})
		)
		self.assertEqual(pt.values_problem({"home.h": "a" * 2001}), "home.h: at most 2,000 characters.")
		self.assertEqual(pt.values_problem({"home.h": "<b>"}), "home.h: can't contain < or >.")
		for bad in (
			["a"],
			"a",
			{"l": ["a", 3]},
			{"l": ["<"]},
			{"n": {"a": "b"}},
			{"n": None},
			{f"k{i}": "v" for i in range(401)},
			{"bad key": "v"},
			{"l": ["a"] * 51},
			{f"k{i}": "a" * 2000 for i in range(101)},
		):
			self.assertIsNotNone(pt.values_problem(bad), str(bad)[:40])

	def test_text_round_trips_exactly(self):
		doc = _record(draft=json.dumps(EXACT), published=json.dumps(EXACT)).insert(ignore_permissions=True)
		doc.reload()
		self.assertEqual((pt.loads(doc.draft), pt.loads(doc.published)), (EXACT, EXACT))
		self.assertEqual(doc.site_path, "stayvex:/about")

	def test_one_record_per_site_and_path(self):
		_record().insert(ignore_permissions=True)
		with self.assertRaises((frappe.UniqueValidationError, frappe.DuplicateEntryError)):
			_record(path="/about/").insert(ignore_permissions=True)

	def test_refuses_growthx_and_bad_json(self):
		for kw, field in (
			({"site": "growthx"}, "site"),
			({"draft": "not json"}, "draft"),
			({"published": json.dumps({"h": "<b>"})}, "published"),
			({"path": "/blog/x"}, "path"),
		):
			doc = _record(**kw)
			with self.assertRaises(frappe.ValidationError):
				doc.insert(ignore_permissions=True)
			self.assertEqual(doc.flags.problem_field, field)

	def test_version_is_immutable(self):
		v = frappe.get_doc(
			{
				"doctype": pt.VERSION,
				"site": "stayvex",
				"path": "/about",
				"values": json.dumps(EXACT),
				"note": "first",
			}
		).insert(ignore_permissions=True)
		v.note = "changed"
		with self.assertRaises(frappe.ValidationError):
			v.save(ignore_permissions=True)
