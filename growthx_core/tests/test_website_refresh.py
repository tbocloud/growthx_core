"""website_refresh: the signed /api/revalidate call (guide §5.17) and its per-site secrets."""

import hashlib
import hmac
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from growthx_core import website_refresh as wr

SECRET = "s" * 40


def _conf(value):
	return patch.dict(frappe.conf, {"growthx_revalidate_secrets": value})


class TestWebsiteRefresh(IntegrationTestCase):
	def setUp(self):
		frappe.db.after_commit.reset()

	def tearDown(self):
		frappe.db.after_commit.reset()

	def test_secret_needs_a_map_entry_of_32_characters(self):
		with _conf({"stayvex": SECRET, "willpex": "short"}):
			self.assertEqual(wr.secret("stayvex"), SECRET)
			self.assertIsNone(wr.secret("willpex"))
			self.assertIsNone(wr.secret("billax"))
		with _conf("not-a-map"):
			self.assertIsNone(wr.secret("stayvex"))

	def test_clean_paths(self):
		self.assertEqual(wr.clean_paths(["/a", "/a", "_shared", "/b c", "x", "/" + "a" * 200]), ["/a"])
		self.assertEqual(wr.clean_paths(["_shared"]), ["/"])
		self.assertEqual(len(wr.clean_paths([f"/{i}" for i in range(150)])), 100)

	def test_send_signs_the_exact_body(self):
		with (
			_conf({"stayvex": SECRET}),
			patch.object(wr.time, "time", return_value=1765790000),
			patch.object(wr.requests, "post", return_value=MagicMock(status_code=200)) as post,
		):
			self.assertTrue(wr.send_refresh("stayvex", ["/about"]))
		kw = post.call_args.kwargs
		self.assertEqual(post.call_args.args[0], "https://stayvex.in/api/revalidate")
		self.assertEqual(kw["data"], b'{"site":"stayvex","paths":["/about"]}')
		self.assertEqual(kw["headers"]["X-GrowthX-Timestamp"], "1765790000")
		want = hmac.new(SECRET.encode(), b"1765790000." + kw["data"], hashlib.sha256).hexdigest()
		self.assertEqual(kw["headers"]["X-GrowthX-Signature"], "sha256=" + want)
		self.assertEqual((kw["timeout"], kw["allow_redirects"]), (5, False))

	def test_send_failures_are_logged_not_raised(self):
		for effect in (
			{"return_value": MagicMock(status_code=302)},
			{"return_value": MagicMock(status_code=500)},
			{"side_effect": requests.Timeout()},
		):
			with (
				_conf({"stayvex": SECRET}),
				patch.object(wr.requests, "post", **effect),
				patch.object(wr.frappe, "log_error") as log,
			):
				self.assertFalse(wr.send_refresh("stayvex", ["/"]))
			log.assert_called_once()
			self.assertNotIn(SECRET, str(log.call_args))

	def test_no_secret_no_call(self):
		with _conf({}), patch.object(wr.requests, "post") as post, patch.object(wr.frappe, "enqueue") as enq:
			self.assertFalse(wr.send_refresh("stayvex", ["/"]))
			wr.request_refresh("stayvex", ["/"])
			frappe.db.after_commit.run()
		post.assert_not_called()
		enq.assert_not_called()

	def test_request_refresh_queues_after_commit(self):
		with _conf({"stayvex": SECRET}), patch.object(wr.frappe, "enqueue") as enq:
			wr.request_refresh("stayvex", ["/about", "_shared"])
			enq.assert_not_called()
			frappe.db.after_commit.run()
		enq.assert_called_once_with(
			"growthx_core.website_refresh.send_refresh",
			queue="short",
			site="stayvex",
			paths=["/about"],
		)

	def test_request_refresh_is_dropped_on_rollback(self):
		with _conf({"stayvex": SECRET}), patch.object(wr.frappe, "enqueue") as enq:
			wr.request_refresh("stayvex", ["/about"])
			frappe.db.rollback()
			frappe.db.after_commit.run()
		enq.assert_not_called()

	def test_queue_failure_at_commit_is_logged_not_raised(self):
		with (
			_conf({"stayvex": SECRET}),
			patch.object(wr.frappe, "enqueue", side_effect=RuntimeError("redis down")),
			patch.object(wr.frappe, "log_error") as log,
		):
			wr.request_refresh("stayvex", ["/"])
			frappe.db.after_commit.run()
		log.assert_called_once()
		self.assertIs(log.call_args.kwargs.get("defer_insert"), True)
		self.assertNotIn(SECRET, str(log.call_args))

	def test_a_failing_error_log_at_commit_is_not_raised_either(self):
		# deferred_insert pushes to Redis and only catches ConnectionError (an OOM refusal is a ResponseError).
		with (
			_conf({"stayvex": SECRET}),
			patch.object(wr.frappe, "enqueue", side_effect=RuntimeError("redis down")),
			patch.object(wr.frappe, "log_error", side_effect=RuntimeError("redis down")) as log,
		):
			wr.request_refresh("stayvex", ["/"])
			frappe.db.after_commit.run()
		log.assert_called_once()
