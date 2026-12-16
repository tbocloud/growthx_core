"""When Core asks a site to refresh (guide §5.17): after an SEO page save or delete, a site settings change,
a save or delete of a live post, and when a scheduled post goes live (website_refresh.refresh_newly_live_posts)."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from growthx_core import hooks
from growthx_core import website_content as wc
from growthx_core import website_refresh as wr
from growthx_core.api.v1 import _core, admin
from growthx_core.tests.test_admin_content_posts import _post
from growthx_core.tests.test_admin_content_seo import _call

EDITOR_ROLE = "GrowthX Content Editor"
SECRETS = {"growthx_revalidate_secrets": {"stayvex": "s" * 40}}
MARKER_KEY = "gx:live_posts:stayvex"
HELLO = ("stayvex", ["/blog", "/blog/hello"])


def _page(**over):
	return _call(admin.save_content_page, **{"site": "stayvex", "path": "/about", "title": "About", **over})


class TestWebsiteRefreshTriggers(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.delete("GX Content Page")  # all rolled back in tearDown
		frappe.db.delete("GX Website Post")
		frappe.db.delete("GX Content Site")
		wc.ensure_sites()
		frappe.db.after_commit.reset()
		frappe.cache.delete_value(MARKER_KEY)
		editor = f"gx-editor-{uuid.uuid4().hex[:8]}@example.com"
		frappe.get_doc(
			{"doctype": "User", "email": editor, "first_name": "Sree", "send_welcome_email": 0}
		).insert(ignore_permissions=True).add_roles(EDITOR_ROLE)
		frappe.set_user(editor)
		frappe.local.gx_token = "test-token"
		self.patcher = patch("growthx_core.website_refresh.request_refresh")
		self.refresh = self.patcher.start()
		self.addCleanup(self.patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.gx_token = None
		frappe.db.after_commit.reset()
		frappe.cache.delete_value(MARKER_KEY)
		frappe.db.rollback()

	# ------------------------------------------------------------ SEO

	def test_seo_page_save_and_delete_refresh(self):
		status, body = _page(noindex=False)
		self.assertEqual(status, 200, body)
		self.refresh.assert_called_once_with("stayvex", ["/about"])
		status, deleted = _call(admin.delete_content_page, id=body["id"])
		self.assertEqual(status, 200, deleted)
		self.assertEqual(self.refresh.call_count, 2)
		self.refresh.assert_called_with("stayvex", ["/about"])

	def test_site_settings_refresh_home(self):
		status, body = _call(admin.update_content_site, site="stayvex", defaultTitle="Hotel software")
		self.assertEqual(status, 200, body)
		self.refresh.assert_called_once_with("stayvex", ["/"])
		self.assertEqual(_call(admin.update_content_site, site="stayvex", analyticsId="UA-12345")[0], 422)
		self.refresh.assert_called_once()  # a refused change sends nothing

	# ------------------------------------------------------------ posts

	def test_live_post_save_refreshes_blog(self):
		status, body = _post(site="stayvex", slug="hello")
		self.assertEqual(status, 200, body)
		self.refresh.assert_called_once_with(*HELLO)
		self.refresh.reset_mock()
		status, body = _post(site="stayvex", slug="draft-post", status="draft")
		self.assertEqual(status, 200, body)
		self.refresh.assert_not_called()

	def test_moving_a_live_post_refreshes_its_old_page(self):
		post_id = _post(site="stayvex", slug="hello")[1]["id"]
		self.refresh.reset_mock()
		status, body = _post(id=post_id, site="stayvex", slug="hello-again")
		self.assertEqual(status, 200, body)
		self.refresh.assert_called_once_with("stayvex", ["/blog", "/blog/hello-again", "/blog/hello"])
		self.refresh.reset_mock()
		status, body = _post(id=post_id, site="willpex", slug="hello-again")
		self.assertEqual(status, 200, body)
		self.assertEqual(
			[c.args for c in self.refresh.call_args_list],
			[("willpex", ["/blog", "/blog/hello-again"]), ("stayvex", ["/blog", "/blog/hello-again"])],
		)

	def test_unpublishing_a_live_post_refreshes(self):
		post_id = _post(site="stayvex", slug="hello")[1]["id"]
		self.refresh.reset_mock()
		status, body = _post(id=post_id, site="stayvex", slug="hello", status="draft")
		self.assertEqual(status, 200, body)
		self.refresh.assert_called_once_with(*HELLO)

	def test_deleting_a_live_post_refreshes(self):
		live = _post(site="stayvex", slug="hello")[1]["id"]
		draft = _post(site="stayvex", slug="draft-post", status="draft")[1]["id"]
		self.refresh.reset_mock()
		self.assertEqual(_call(admin.delete_content_post, id=live)[0], 200)
		self.refresh.assert_called_once_with(*HELLO)
		self.refresh.reset_mock()
		self.assertEqual(_call(admin.delete_content_post, id=draft)[0], 200)
		self.refresh.assert_not_called()

	# ------------------------------------------------------------ a refresh never fails the save

	def test_failed_queue_does_not_block_save(self):
		self.patcher.stop()  # the real request_refresh
		with (
			patch.dict(frappe.conf, SECRETS),
			patch.object(frappe, "enqueue", side_effect=RuntimeError("redis down")) as enqueue,
			patch.object(frappe, "log_error") as log,
		):
			status, body = _page()
			self.assertEqual(status, 200, body)
			self.assertTrue(frappe.db.exists("GX Content Page", body["id"]))
			enqueue.assert_not_called()  # nothing is queued before the commit
			frappe.db.after_commit.run()  # the commit step: must not raise
		enqueue.assert_called_once_with(
			"growthx_core.website_refresh.send_refresh", queue="short", site="stayvex", paths=["/about"]
		)
		self.assertEqual(log.call_args.kwargs["title"], "Website refresh not queued")

	# ------------------------------------------------------------ the once-a-minute job

	def test_scheduled_post_going_live(self):
		job = "growthx_core.website_refresh.refresh_newly_live_posts"
		self.assertIn(job, hooks.scheduler_events["cron"]["* * * * *"])
		with patch.dict(frappe.conf, {"growthx_revalidate_secrets": {}}):
			wr.refresh_newly_live_posts()
		self.assertIsNone(frappe.cache.get_value(MARKER_KEY))  # no secret: the site is skipped

		with patch.dict(frappe.conf, SECRETS):
			wr.refresh_newly_live_posts()  # the first run only stores the marker
			when = _core.iso(now_datetime() + timedelta(hours=1))
			status, body = _post(site="stayvex", slug="hello", status="scheduled", publishedAt=when)
			self.assertEqual(status, 200, body)
			wr.refresh_newly_live_posts()
			self.refresh.assert_not_called()  # saved, but not live yet

			frappe.db.set_value(
				"GX Website Post", body["id"], "published_at", now_datetime() - timedelta(minutes=1)
			)
			wr.refresh_newly_live_posts()
			self.refresh.assert_called_once_with("stayvex", ["/blog"])
			wr.refresh_newly_live_posts()
			self.refresh.assert_called_once()  # nothing new went live
