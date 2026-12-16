"""/pay_for_site?site=<host>: where the Pay now button on Press's suspended page lands (renewals design 6.3).

Our proxy fork serves Press's "suspended" page for every suspended site, and its Pay now links here with the
host the visitor used. A site GrowthX bills, and hasn't archived, goes to the sign-in and then the Billing
page of its account's brand: the GrowthX website, or the Team Back Office portal for a tbo account. Anything
else (empty, malformed, unknown, archived, Core's own sites) gets the same neutral page, byte for byte: it
never says whether a customer exists and never shows the input.

Guest, read-only (GET or HEAD), 30 requests a minute per IP address. The only place it ever redirects to is
web_url() of a brand. It is a page renderer (hooks.py `page_renderer`), so it answers with a bare redirect or
page and none of the website's templates. Not `/site_payment`: frappe_payu owns that route.
`/api/method/growthx_core.api.v1.site_payment.go` answers the same way under the API.
"""

import re

import frappe
from frappe.website.page_renderers.base_renderer import BaseRenderer
from werkzeug.wrappers import Response

from growthx_core import brands
from growthx_core.api.v1._core import ApiError, RateLimit, _check_rate_limit, web_url
from growthx_core.billing import site_sync

ROUTE = "pay_for_site"
BILLING_PATH = "/login?next=/customer/billing"
MAX_LENGTH = 253
RATE_LIMIT = RateLimit(30, 60)
NEUTRAL_TEXT = "Payments for this site are handled by its provider. Please contact them."
BUSY_TEXT = "Too many requests. Please try again in a minute."

_REFUSED = re.compile(r"[\\\x00-\x1f\x7f]")  # backslashes and control characters
_PORT = re.compile(r":\d{1,5}$")
_HOST = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# Only constant text ever goes in: the visitor's input is never shown.
_PAGE = (
	'<!doctype html><html lang="en"><head><meta charset="utf-8">'
	'<meta name="viewport" content="width=device-width, initial-scale=1">'
	'<meta name="robots" content="noindex"><title>{title}</title></head>'
	'<body style="font-family:system-ui,sans-serif;text-align:center;margin:20vh 1rem 0">'
	"<p>{text}</p></body></html>"
)
_HEADERS = {
	"Cache-Control": "no-store",
	"X-Robots-Tag": "noindex",
	"X-Content-Type-Options": "nosniff",
	"Referrer-Policy": "no-referrer",
	"Content-Security-Policy": (
		"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none';"
		" frame-ancestors 'none'"
	),
}


class PayForSitePage(BaseRenderer):
	def can_render(self):
		return self.path == ROUTE

	def render(self):
		request = frappe.local.request
		if request.method not in ("GET", "HEAD"):
			return _page(405, "Not allowed", NEUTRAL_TEXT, {"Allow": "GET, HEAD"})
		try:
			check_rate_limit()
		except ApiError as e:
			return _page(429, "Too many requests", BUSY_TEXT, e.headers)
		return response(request.args.get("site"))


def check_rate_limit():
	"""30 a minute per IP address, one count for this page and site_payment.go. ApiError 429 past it."""
	_check_rate_limit(ROUTE, RATE_LIMIT)


def response(site) -> Response:
	"""The redirect to sign-in and Billing, on the website of the account's brand, when GrowthX bills the site
	at `site`; the neutral page otherwise. Never a redirect without site_config `growthx_web_url`: web_url()
	would fall back to this site's own URL, which can follow the request's Host."""
	host = parse_host(site)
	if not (frappe.conf.get("growthx_web_url") or "").strip():
		return _page(200, "Site payment", NEUTRAL_TEXT)
	try:
		tenant = billed_tenant(host) if host else None
		account = tenant and frappe.db.get_value("GX Tenant", tenant, "account")
		location = tenant and web_url(BILLING_PATH, brands.account_brand(account))
	except Exception:
		# Fail closed: the visitor gets the neutral page, the team an Error Log (kept past the GET's rollback).
		frappe.log_error(title="GrowthX: /pay_for_site could not check a site", defer_insert=True)
		location = None
	if not location:
		return _page(200, "Site payment", NEUTRAL_TEXT)
	redirect = Response("", status=302)
	redirect.headers["Location"] = location
	redirect.headers.update(_HEADERS)
	return redirect


def parse_host(value) -> str | None:
	"""`site` as a lower-case host name, without a trailing dot or a port. None for anything that isn't a plain
	host name: too long, not ASCII, a backslash or control character, a scheme, a path, user info."""
	if not isinstance(value, str) or not value or len(value) > MAX_LENGTH:
		return None
	if not value.isascii() or _REFUSED.search(value):
		return None
	host = _PORT.sub("", value.lower()).rstrip(".")
	return host if _HOST.match(host) else None


def billed_tenant(host: str) -> str | None:
	"""The GX Tenant GrowthX bills for the site at `host` (from parse_host), or None: a tenant that isn't
	archived has it as its Press site, address or active custom domain, or the platform's list says it is the
	Press site of an imported tenant. Never one of Core's own sites."""
	denied = site_sync.core_sites()
	if host in denied:
		return None
	tenant = _tenant_with_host(host)
	if tenant:
		return tenant
	press_site = site_sync.match_platform_site(host)
	if press_site and press_site.strip().lower().rstrip(".") not in denied:
		return site_sync.imported_tenant_on(press_site)
	return None


def _tenant_with_host(host: str) -> str | None:
	tenant = frappe.qb.DocType("GX Tenant")
	rows = (
		frappe.qb.from_(tenant)
		.select(
			tenant.name,
			tenant.origin,
			tenant.site_url,
			tenant.press_site_id,
			tenant.platform_site,
			tenant.custom_domain,
			tenant.custom_domain_status,
		)
		.where(tenant.status != "archived")
		.where(
			(tenant.press_site_id == host)
			| (tenant.platform_site == host)
			| (tenant.custom_domain == host)
			# host is only [a-z0-9.-] (parse_host): no LIKE wildcards in it
			| tenant.site_url.like(f"%://{host}%")
		)
		.orderby(tenant.creation)
		.limit(50)
		.run(as_dict=True)
	)
	for row in rows:
		if site_sync.host_of(row.site_url) == host or _same(row.press_site_id, host):
			return row.name
		if row.origin == "imported" and _same(row.platform_site, host):
			return row.name
		# A custom domain counts once it is verified: until then it is only what someone typed.
		if row.custom_domain_status == "active" and _same(row.custom_domain, host):
			return row.name
	return None


def _same(value: str | None, host: str) -> bool:
	return (value or "").strip().lower().rstrip(".") == host


def _page(status: int, title: str, text: str, headers: dict | None = None) -> Response:
	page = Response(_PAGE.format(title=title, text=text), status=status, mimetype="text/html")
	page.headers.update(_HEADERS)
	for key, value in (headers or {}).items():
		page.headers[key] = str(value)
	return page
