# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document

from growthx_core import page_text as pt

NOTE_MAX = 200


class GXPageTextVersion(Document):
	"""Written once on publish; never changed afterwards."""

	def validate(self):
		if not self.is_new():
			frappe.throw(_("Published versions can't be changed."))
		try:
			values = pt.loads(self.values)
		except ValueError:
			frappe.throw(_("Values must be valid JSON."))
		problem = pt.values_problem(values)
		if problem:
			frappe.throw(problem)
		self.note = (self.note or "").strip() or None
		if self.note and len(self.note) > NOTE_MAX:
			frappe.throw(_("Note: at most {0} characters.").format(NOTE_MAX))
