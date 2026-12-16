# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

from urllib.parse import urlsplit

import frappe
from frappe.model.document import Document
from frappe.utils import cint

# What a brand other than growthx needs while it is enabled. Blank, its customers would get GrowthX's: the
# default outgoing account's sender, the GX invoice series, the default logo on PayU receipts, and replies
# to GrowthX's default account (with no support inbox at all). A blank Website URL breaks forgot-password
# (a 500 that shows the account exists). growthx's own come from GrowthX's settings, so it needs none.
REQUIRED_WHEN_ENABLED = ("web_url", "sender_email", "invoice_series", "logo_url", "support_email")

# Links that go into emails and pages as they are. Each, when set, must be a full web address: Frappe expands a
# relative link in every email (expand_relative_urls), so "teambackoffice.com" would reach customers as
# https://<Core site>/teambackoffice.com, a broken link that also shows Core's address. http is allowed for
# local and dev hosts.
LINK_FIELDS = (
	"web_url",
	"company_url",
	"privacy_url",
	"terms_url",
	"refund_url",
	"facebook_url",
	"instagram_url",
	"linkedin_url",
)


def is_web_address(value: str) -> bool:
	"""An absolute http:// or https:// URL with a host."""
	try:
		parts = urlsplit(value.strip())
		return parts.scheme in ("http", "https") and bool(parts.hostname)
	except ValueError:  # e.g. a malformed IPv6 host or port
		return False


class GXBrand(Document):
	"""Read through growthx_core.brands.settings(), which fills in each brand's fallbacks."""

	def validate(self):
		self.validate_links()
		# Only while enabled: the record is set up (or seeded, disabled) before its switch goes on.
		if self.brand == "growthx" or not cint(self.enabled):
			return
		blank = [
			self.meta.get_label(field)
			for field in REQUIRED_WHEN_ENABLED
			if not (self.get(field) or "").strip()
		]
		if blank:
			frappe.throw(
				f"Fill in {', '.join(blank)} before enabling this brand, or turn Enabled off. Left blank, "
				"its customers would get GrowthX's.",
				title="Brand settings missing",
			)

	def validate_links(self):
		"""Every brand, enabled or not: each link that is set is a full web address (LINK_FIELDS)."""
		wrong = [
			self.meta.get_label(field)
			for field in LINK_FIELDS
			if (self.get(field) or "").strip() and not is_web_address(self.get(field))
		]
		if wrong:
			frappe.throw(
				f"Enter {', '.join(wrong)} as a full web address starting with https:// (or http:// for a test "
				"site), like https://teambackoffice.com, or leave it blank.",
				title="Brand link not a web address",
			)

	def on_update(self):
		# Core names the brand's invoices with this series, so it must be one of Sales Invoice's naming-series
		# options: changing it here is all a new series needs (the default stays GX).
		if self.invoice_series:
			from growthx_core.brands import ensure_series

			ensure_series(self.invoice_series)
