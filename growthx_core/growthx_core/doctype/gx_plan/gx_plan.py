# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class GXPlan(Document):
	def validate(self):
		# Every plan price is the final price, GST included.
		self.gst_included = 1
		for field in ("database_limit_gb", "disk_limit_gb"):
			if (self.get(field) or 0) < 0:
				frappe.throw(_("{0} can't be negative.").format(self.meta.get_label(field)))
