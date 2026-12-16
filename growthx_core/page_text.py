"""Marketing-editable text on the product sites: one GX Page Text per site and page path (or
`_shared`, text on every page), holding the draft and the published values, plus a GX Page Text
Version for each publish. The checks and names here are shared by the doctypes and the APIs."""

import json
import re

from growthx_core import website_content as wc

SITES = ("printagx", "willpex", "billax", "phoebix", "stayvex")
SHARED = "_shared"
PAGE_TEXT = "GX Page Text"
VERSION = "GX Page Text Version"

KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
MAX_KEYS = 400
MAX_LIST_ITEMS = 50
TEXT_MAX = 2000
VALUES_MAX = 200_000


def clean_path(path: str) -> str:
	path = (path or "").strip()
	return path if path == SHARED else wc.normalise_path(path)


def path_problem(path: str) -> str | None:
	"""`path` as clean_path returns it."""
	return None if path == SHARED else wc.page_path_problem(path)


def _text_problem(key: str, text) -> str | None:
	if not isinstance(text, str):
		return f"{key}: must be text or a list of text."
	if len(text) > TEXT_MAX:
		return f"{key}: at most {TEXT_MAX:,} characters."
	if "<" in text or ">" in text:
		return f"{key}: can't contain < or >."
	return None


def values_problem(values) -> str | None:
	"""A JSON object of key -> text or list of text. None when it can be stored."""
	if not isinstance(values, dict):
		return "Must be a JSON object."
	if len(values) > MAX_KEYS:
		return f"At most {MAX_KEYS} keys."
	for key, value in values.items():
		if not isinstance(key, str) or not KEY_RE.fullmatch(key):  # match() lets "key\n" through
			return (
				f"{key}: keys use letters, digits, . _ or - (at most 100), starting with a letter or digit."
			)
		if isinstance(value, list):
			if len(value) > MAX_LIST_ITEMS:
				return f"{key}: at most {MAX_LIST_ITEMS} items."
			problem = next(filter(None, (_text_problem(key, item) for item in value)), None)
		else:
			problem = _text_problem(key, value)
		if problem:
			return problem
	if len(dumps(values)) > VALUES_MAX:
		return f"At most {VALUES_MAX:,} characters in all."
	return None


def dumps(values: dict) -> str:
	return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(raw: str | None) -> dict:
	return json.loads(raw) if raw else {}


def record_name(site: str, path: str) -> str | None:
	import frappe

	return frappe.db.get_value(PAGE_TEXT, {"site_path": f"{site}:{path}"}, "name")
