"""A small REST client for tboindia's standard Frappe API (token auth, one session per client)."""

import json
import re
from urllib.parse import quote

import frappe
import requests

CONFIG_KEY = "growthx_tboindia_sync"
TIMEOUT = (10, 30)
MAX_MESSAGE = 300
CLOSE_METHOD = "erpnext.selling.doctype.sales_order.sales_order.update_status"
# http only to this machine (a local tboindia-like test site): exactly localhost or 127.0.0.1 and a port,
# nothing else (no user info, backslash or path), as write-tboindia-config.py allows.
LOCAL_HTTP = re.compile(r"http://(?:localhost|127\.0\.0\.1)(?::(\d{1,5}))?/?")


def allowed_url(url) -> bool:
	"""An https URL, or http to localhost or 127.0.0.1 (any port)."""
	if not isinstance(url, str):
		return False
	if url.startswith("https://"):
		return True
	local = LOCAL_HTTP.fullmatch(url)
	return bool(local) and 0 < int(local.group(1) or 80) <= 65535


class TboindiaError(Exception):
	"""kind: not_configured, unreachable, refused, ambiguous_customer, item_missing or tax_mismatch."""

	def __init__(self, kind, message=""):
		super().__init__(f"{kind}: {message}" if message else kind)
		self.kind = kind
		self.message = message


def _error_text(response):
	"""Frappe's exc_type and first server message from an error body, trimmed."""
	try:
		body = response.json()
	except Exception:
		body = {}
	if not isinstance(body, dict):
		body = {}
	parts = []
	if body.get("exc_type"):
		parts.append(str(body["exc_type"]))
	try:
		first = json.loads(body.get("_server_messages") or "[]")[0]
		try:
			first = json.loads(first).get("message", first)
		except Exception:
			pass
		parts.append(str(first))
	except Exception:
		pass
	return (" - ".join(parts) or "no detail")[:MAX_MESSAGE]


class Client:
	def __init__(self, url, api_key, api_secret):
		self.url = url.rstrip("/")
		self.session = requests.Session()
		self.session.trust_env = False
		self.session.headers["Authorization"] = f"token {api_key}:{api_secret}"
		self.session.headers["Accept"] = "application/json"

	def close(self):
		self.session.close()

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		self.close()

	@classmethod
	def from_config(cls):
		conf = frappe.conf.get(CONFIG_KEY) or {}
		url = conf.get("url") or ""
		if not (allowed_url(url) and conf.get("api_key") and conf.get("api_secret")):
			raise TboindiaError(
				"not_configured", "tboindia sync needs an https URL (http only to localhost), key and secret"
			)
		return cls(url, conf["api_key"], conf["api_secret"])

	def _request(self, method, path, **kwargs):
		try:
			response = self.session.request(
				method, self.url + path, timeout=TIMEOUT, allow_redirects=False, **kwargs
			)
		except requests.RequestException as e:
			raise TboindiaError("unreachable", type(e).__name__) from None
		if 300 <= response.status_code < 400:
			raise TboindiaError("refused", f"HTTP {response.status_code}: redirected")
		if response.status_code >= 500 or response.status_code in (408, 429):
			raise TboindiaError("unreachable", f"HTTP {response.status_code}")
		if response.status_code >= 400:
			raise TboindiaError(
				"refused", f"HTTP {response.status_code}: {_error_text(response)}"[:MAX_MESSAGE]
			)
		try:
			return response.json().get("message") if "/api/method/" in path else response.json()["data"]
		except Exception:
			raise TboindiaError("unreachable", "unreadable response") from None

	def find(self, doctype, filters, fields, limit=5):
		params = {
			"filters": json.dumps(filters),
			"fields": json.dumps(fields),
			"limit_page_length": limit,
		}
		return self._request("GET", f"/api/resource/{quote(doctype, safe='')}", params=params)

	def get(self, doctype, name):
		return self._request("GET", f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}")

	def insert(self, doc):
		return self._request("POST", f"/api/resource/{quote(doc['doctype'], safe='')}", json=doc)

	def update(self, doctype, name, values):
		path = f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}"
		return self._request("PUT", path, json=values)

	def submit(self, doctype, name):
		doc = self.get(doctype, name)
		return self._request("POST", "/api/method/frappe.client.submit", data={"doc": json.dumps(doc)})

	def close_sales_order(self, name):
		self._request("POST", f"/api/method/{CLOSE_METHOD}", data={"status": "Closed", "name": name})
