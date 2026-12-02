# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

from frappe.model.document import Document
from frappe.model.naming import make_autoname


class GXtboindiaSalesOrder(Document):
	"""One payment waiting to become a Sales Order in tboindia. Created by
	growthx_core.billing.tboindia.sync.queue_payment, updated only by that module (read-only in desk)."""

	def autoname(self):
		self.name = make_autoname("GXSO-.#####")
		# No Sales Invoice for this payment: the row's own name stands in as the order's PO number.
		self.key = self.key or f"GX-PAY-{self.name}"
