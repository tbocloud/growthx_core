"""Tell a product website to refresh its cached pages after a content change (guide §5.17).

The site checks a signed POST to <base>/api/revalidate: the body is {"site": …, "paths": […]} and
X-GrowthX-Signature is "sha256=" + hex HMAC-SHA256 of "<timestamp>.<raw body>" with the site's secret.
The secret is site_config growthx_revalidate_secrets[<site>]; no secret means no call. A refresh never
fails the request that caused it: it is queued after commit, tried once, and any failure is logged
without the secret or the body. A scheduled post going live has no request: refresh_newly_live_posts
notices it within a minute.
"""

import functools
import hashlib
import hmac
import json
import re
import time

import frappe
import requests
from frappe.utils import now_datetime

from growthx_core import website_content as wc

SECRETS_KEY = "growthx_revalidate_secrets"
SECRET_MIN = 32
# The site's own body check: 1-100 paths, each /… without whitespace, at most 200 characters.
PATH_RE = re.compile(r"/[^\s]*")
PATH_MAX = 200
MAX_PATHS = 100
TIMEOUT_SECONDS = 5


def secret(site: str) -> str | None:
	secrets = frappe.conf.get(SECRETS_KEY)
	if not isinstance(secrets, dict):
		return None
	value = secrets.get(site)
	return value if isinstance(value, str) and len(value) >= SECRET_MIN else None


def clean_paths(paths) -> list[str]:
	"""The paths the site accepts, deduplicated in order; ["/"] if none (`_shared` text is on every page)."""
	kept = []
	for path in paths or ():
		if isinstance(path, str) and len(path) <= PATH_MAX and PATH_RE.fullmatch(path) and path not in kept:
			kept.append(path)
			if len(kept) == MAX_PATHS:
				break
	return kept or ["/"]


def sign(secret: str, message: str) -> str:
	return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def request_refresh(site: str, paths: list[str]) -> None:
	"""Queue send_refresh once the transaction commits (dropped on rollback). Never raises."""
	try:
		if not secret(site):
			return
		frappe.db.after_commit.add(functools.partial(_enqueue_refresh, site, clean_paths(paths)))
	except Exception as e:
		frappe.log_error(title="Website refresh not queued", message=f"{site}: {type(e).__name__}")


def _enqueue_refresh(site: str, paths: list[str]) -> None:
	"""Runs inside db.commit(), where nothing catches: an exception here would fail a request whose data
	is already saved. (So not enqueue_after_commit: its deferred Redis write runs here uncaught.) Nothing
	commits after a request's after-commit step, so the log is a deferred insert."""
	try:
		frappe.enqueue("growthx_core.website_refresh.send_refresh", queue="short", site=site, paths=paths)
	except Exception as e:
		try:
			frappe.log_error(
				title="Website refresh not queued", message=f"{site}: {type(e).__name__}", defer_insert=True
			)
		except Exception:
			pass  # deferred_insert pushes to Redis too and catches only ConnectionError


def send_refresh(site: str, paths: list[str]) -> bool:
	"""The background job: one signed POST. True on any 2xx. Never raises."""
	key = secret(site)
	base = wc.SITE_BASE_URLS.get(site)
	if not key or not base:
		return False
	# data=, not json=, so the bytes sent are the bytes signed.
	body = json.dumps({"site": site, "paths": clean_paths(paths)}, separators=(",", ":"))
	ts = str(int(time.time()))
	headers = {
		"Content-Type": "application/json",
		"X-GrowthX-Timestamp": ts,
		"X-GrowthX-Signature": "sha256=" + sign(key, f"{ts}.{body}"),
	}
	try:
		response = requests.post(
			f"{base}/api/revalidate",
			data=body.encode(),
			headers=headers,
			timeout=TIMEOUT_SECONDS,
			allow_redirects=False,
		)
	except Exception as e:  # requests.RequestException, or anything else: the job must not fail loudly
		frappe.log_error(title="Website refresh failed", message=f"{site}: {type(e).__name__}")
		return False
	status = response.status_code
	if 200 <= status < 300:
		return True
	frappe.log_error(title="Website refresh failed", message=f"{site}: HTTP {status}")
	return False


def refresh_newly_live_posts() -> None:
	"""Every minute (hooks.py): refresh /blog on each site with a secret whose live posts changed since the
	last run, which is how a scheduled post going live reaches the site. The marker is the live posts' count
	and latest published_at, as in wc.site_version; the first run for a site only stores it."""
	for site in wc.SITES:
		if not secret(site):
			continue
		live = frappe.db.sql(
			"""select count(*), max(published_at) from `tabGX Website Post`
			where site=%s and status in ('published', 'scheduled') and published_at <= %s""",
			(site, now_datetime()),
		)[0]
		marker = repr(tuple(live))
		key = f"gx:live_posts:{site}"
		stored = frappe.cache.get_value(key)
		if stored is not None and stored != marker:
			request_refresh(site, ["/blog"])
		frappe.cache.set_value(key, marker)
