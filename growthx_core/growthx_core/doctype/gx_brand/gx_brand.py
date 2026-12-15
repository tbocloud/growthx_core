# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import cint

# What a brand other than growthx needs while it is enabled. Blank, its customers would get GrowthX's: the
# default outgoing account's sender, the GX invoice series, the default logo on PayU receipts, and replies
# to GrowthX's default account (with no support inbox at all). A blank Website URL breaks forgot-password
# (a 500 that shows the account exists). growthx's own come from GrowthX's settings, so it needs none.
REQUIRED_WHEN_ENABLED = ("web_url", "sender_email", "invoice_series", "logo_url", "support_email")


class GXBrand(Document):
	"""Read through growthx_core.brands.settings(), which fills in each brand's fallbacks."""

	def validate(self):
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

	def on_update(self):
		# Core names the brand's invoices with this series, so it must be one of Sales Invoice's naming-series
		# options: changing it here is all a new series needs (the default stays GX).
		if self.invoice_series:
			from growthx_core.brands import ensure_series

			ensure_series(self.invoice_series)
