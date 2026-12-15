# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class GXBrand(Document):
	"""Read through growthx_core.brands.settings(), which fills in each brand's fallbacks."""

	def on_update(self):
		# Core names the brand's invoices with this series, so it must be one of Sales Invoice's naming-series
		# options: changing it here is all a new series needs (the default stays GX).
		if self.invoice_series:
			from growthx_core.brands import ensure_series

			ensure_series(self.invoice_series)
