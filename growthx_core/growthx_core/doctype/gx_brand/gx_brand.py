# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class GXBrand(Document):
	"""Read through growthx_core.brands.settings(), which fills in each brand's fallbacks."""
