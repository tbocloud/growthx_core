"""Product-site page text for the /content portal (admin.page_texts, admin.page_text,
admin.save_page_text_draft, admin.publish_page_text, admin.page_text_versions,
admin.restore_page_text_version, admin.discard_page_text_draft, admin.page_text_preview_link). Re-exported
from admin.py, so the paths are `growthx_core.api.v1.admin.*`.

For the `admin` and `content_editor` roles. Each page (or `_shared`, text on every page) has one
GX Page Text with a draft and the published text. Every write takes `expectedDraftUpdatedAt`, the
`draftUpdatedAt` the editor loaded (none for a page they saw with no draft), and answers 409
edit_conflict if the draft changed since. Publish keeps a GX Page Text Version and asks the site to
refresh the page; restore and discard change only the draft. Preview signs a short-lived link to the
page on its site, which opens it in draft mode (guide §5.17).
"""

import re
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import frappe
from frappe.utils import get_fullname, now_datetime

from growthx_core import page_text as pt
from growthx_core import website_content as wc
from growthx_core import website_refresh
from growthx_core.api.v1._core import (
	ApiError,
	audit,
	body,
	endpoint,
	get_choice,
	get_str,
	iso,
	not_found,
	page_meta,
	page_params,
	query,
	validation_error,
)
from growthx_core.api.v1.admin_content import _utc_second

CONTENT_ROLES = ("admin", "content_editor")
NOTE_MAX = 200
PREVIEW_SECONDS = 600
# What the site redirects to: "/" or segments that each start with a letter or digit. No empty, "." or ".."
# segments (they resolve to //host) and no %, : or \ (%2e is a dot; : could re-split the signed message).
PREVIEW_PATH_RE = re.compile(r"/|(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+")
# GX Page Text field -> the contract's field, for the controller's own errors.
API_FIELDS = {"site": "site", "path": "path", "draft": "values", "published": "values"}
_COLUMNS = [
	"site",
	"path",
	"draft",
	"published",
	"draft_updated_at",
	"draft_updated_by",
	"published_at",
	"published_by",
]


# ---------------------------------------------------------------- reading


@endpoint(roles=CONTENT_ROLES)
def page_texts():
	site = get_choice(query(), "site", pt.SITES, required=True)
	rows = frappe.get_all(pt.PAGE_TEXT, {"site": site}, _COLUMNS)
	return {"items": [_summary(r) for r in sorted(rows, key=lambda r: r.path)]}


@endpoint(roles=CONTENT_ROLES)
def page_text():
	site, path = _site_path(query())
	name = pt.record_name(site, path)
	return _full(frappe.get_doc(pt.PAGE_TEXT, name) if name else frappe._dict(site=site, path=path))


@endpoint(roles=CONTENT_ROLES)
def page_text_versions():
	data = query()
	site, path = _site_path(data)
	page, page_size = page_params(data)
	filters = {"site": site, "path": path}
	rows = frappe.get_all(
		pt.VERSION,
		filters,
		["name", "published_at", "published_by", "note"],
		order_by="published_at desc, creation desc",
		offset=(page - 1) * page_size,
		limit=page_size,
	)
	return page_meta(page, page_size, frappe.db.count(pt.VERSION, filters), [_version(r) for r in rows])


@endpoint(roles=CONTENT_ROLES)
def page_text_preview_link():
	"""A link to the page on its site, signed with the site's refresh secret, valid for 10 minutes. The site's
	/api/preview checks it, turns on draft mode and redirects to `path`. "preview:" keeps the signature apart
	from the refresh one, whose message starts with a digit. Writes nothing."""
	site, path = _site_path(query())
	if path == pt.SHARED:
		raise validation_error({"path": "Preview a page: _shared text is on every page."})
	if not PREVIEW_PATH_RE.fullmatch(path):
		raise validation_error({"path": "Preview needs a plain page path, like /about."})
	key = website_refresh.secret(site)
	if not key:
		raise ApiError(409, "preview_unavailable", "Preview isn't set up for this site yet.")
	exp = int(time.time()) + PREVIEW_SECONDS
	sig = website_refresh.sign(key, f"preview:{exp}:{path}")
	return {
		"url": f"{wc.SITE_BASE_URLS[site]}/api/preview?" + urlencode({"path": path, "exp": exp, "sig": sig}),
		"expiresAt": datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
	}


# ---------------------------------------------------------------- writing


@endpoint(methods=("POST",), roles=CONTENT_ROLES)
def save_page_text_draft():
	data = body()
	site, path = _site_path(data)
	values = data.get("values")
	problem = pt.values_problem(values)
	if problem:
		raise validation_error({"values": problem})
	expected = _expected(data)

	doc = _locked(site, path)
	_check_draft(doc, expected)
	if doc is None:
		doc = frappe.new_doc(pt.PAGE_TEXT)
		doc.update({"site": site, "path": path})
	doc.draft = pt.dumps(values)
	_save_draft(doc)
	audit("content.page_text_saved", pt.PAGE_TEXT, doc.name, details=f"{doc.site} {doc.path}")
	return _full(doc)


@endpoint(methods=("POST",), roles=CONTENT_ROLES)
def publish_page_text():
	data = body()
	site, path = _site_path(data)
	note = get_str(data, "note", max_length=NOTE_MAX, label="Note")
	expected = _expected(data)

	doc = _locked(site, path)
	if doc is None:
		raise not_found()
	_check_draft(doc, expected)
	now, user = now_datetime(), frappe.session.user
	doc.update({"published": doc.draft, "published_at": now, "published_by": user})
	_save(doc)
	version = frappe.get_doc(
		{
			"doctype": pt.VERSION,
			"site": doc.site,
			"path": doc.path,
			"values": doc.draft,
			"published_at": now,
			"published_by": user,
			"note": note,
		}
	).insert(ignore_permissions=True)
	details = f"{doc.site} {doc.path} ({version.name})" + (f": {note}" if note else "")
	audit("content.page_text_published", pt.PAGE_TEXT, doc.name, details=details)
	# `_shared` text is on every page; the home page stands for it.
	website_refresh.request_refresh(doc.site, ["/" if doc.path == pt.SHARED else doc.path])
	return {"page": _full(doc), "version": _version(version)}


@endpoint(methods=("POST",), roles=CONTENT_ROLES)
def restore_page_text_version():
	"""Copies an earlier publish into the draft. The live page changes only on the next publish."""
	data = body()
	site, path = _site_path(data)
	version_id = get_str(data, "version", required=True, label="Version")
	expected = _expected(data)

	doc = _locked(site, path)
	if doc is None:
		raise not_found()
	version = frappe.db.get_value(pt.VERSION, version_id, ["name", "site", "path", "values"], as_dict=True)
	if not version or (version.site, version.path) != (doc.site, doc.path):  # only this page's history
		raise not_found()
	_check_draft(doc, expected)
	doc.draft = version["values"]  # (`version.values` is the dict method)
	_save_draft(doc)
	audit(
		"content.page_text_restored",
		pt.PAGE_TEXT,
		doc.name,
		details=f"{doc.site} {doc.path} ({version.name})",
	)
	return _full(doc)


@endpoint(methods=("POST",), roles=CONTENT_ROLES)
def discard_page_text_draft():
	"""The draft goes back to the published text (empty if never published)."""
	data = body()
	site, path = _site_path(data)
	expected = _expected(data)

	doc = _locked(site, path)
	if doc is None:
		raise not_found()
	_check_draft(doc, expected)
	doc.draft = doc.published
	_save_draft(doc)
	audit("content.page_text_discarded", pt.PAGE_TEXT, doc.name, details=f"{doc.site} {doc.path}")
	return _full(doc)


# ---------------------------------------------------------------- helpers


def _site_path(data: dict) -> tuple[str, str]:
	site = get_choice(data, "site", pt.SITES, required=True)
	path = pt.clean_path(get_str(data, "path", required=True, max_length=wc.PAGE_PATH_MAX, label="Path"))
	problem = pt.path_problem(path)
	if problem:
		raise validation_error({"path": problem})
	return site, path


def _expected(data: dict) -> str | None:
	return get_str(data, "expectedDraftUpdatedAt", max_length=40)


def _locked(site: str, path: str):
	"""The page's record, locked until the request ends so two writes can't both pass the check; or None."""
	name = pt.record_name(site, path)
	return frappe.get_doc(pt.PAGE_TEXT, name, for_update=True) if name else None


def _conflict() -> ApiError:
	return ApiError(
		409, "edit_conflict", "Someone else changed this page's draft. Reload it to see their changes."
	)


def _check_draft(doc, expected: str | None):
	"""Strict: no `expected` means "I saw no draft", so it conflicts with an existing record."""
	seen = _utc_second(expected) if expected else None
	current = iso(doc.draft_updated_at) if doc else None
	if seen != current or (doc and expected and not seen):  # an unreadable value never matches a record
		raise _conflict()


def _save_draft(doc):
	doc.draft_updated_at = now_datetime()
	doc.draft_updated_by = frappe.session.user
	_save(doc)


def _save(doc):
	try:
		doc.save(ignore_permissions=True)
	except frappe.UniqueValidationError:
		# The unique site_path: another editor's first save of this page got in first. A DuplicateEntryError
		# (a name clash; not a ValidationError) is never a race, as the series row is locked while naming: the
		# counter is behind the records (after a restore, say), so it stays a logged 500.
		raise _conflict()
	except frappe.ValidationError as e:
		field = API_FIELDS.get(doc.flags.problem_field)
		if not field:
			raise
		raise validation_error({field: str(e).strip() or "Invalid value."})


def _person(user: str | None) -> str | None:
	return get_fullname(user) if user else None


def _summary(r) -> dict:
	return {
		"path": r.path,
		"hasDraft": pt.loads(r.draft) != pt.loads(r.published),
		"draftUpdatedAt": iso(r.draft_updated_at),
		"draftUpdatedBy": _person(r.draft_updated_by),
		"publishedAt": iso(r.published_at),
		"publishedBy": _person(r.published_by),
	}


def _full(doc) -> dict:
	"""`doc` may be a bare {site, path} for a page never saved."""
	return {
		**_summary(doc),
		"site": doc.site,
		"draft": pt.loads(doc.draft),
		"published": pt.loads(doc.published),
	}


def _version(r) -> dict:
	return {
		"id": r.name,
		"publishedAt": iso(r.published_at),
		"publishedBy": _person(r.published_by),
		"note": r.note or None,
	}
