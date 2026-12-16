# Copyright (c) 2026, TBO GrowthX and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document

from growthx_core import page_text as pt
from growthx_core import website_content as wc


class GXPageText(Document):
	"""Same checks for desk and the admin API. A failed check sets `flags.problem_field`, which the
	API reports as that field's error."""

	def validate(self):
		self.path = pt.clean_path(self.path)
		if self.site not in pt.SITES:
			self._fail("site", _("Page text is only for {0}.").format(", ".join(pt.SITES)))
		problem = pt.path_problem(self.path)
		if problem:
			self._fail("path", problem)
		for field in ("draft", "published"):
			raw = self.get(field)
			if not raw:
				self.set(field, None)
				continue
			try:
				values = json.loads(raw)
			except ValueError:
				self._fail(field, _("Must be valid JSON."))
			problem = pt.values_problem(values)
			if problem:
				self._fail(field, problem)
			self.set(field, pt.dumps(values))
		self.site_path = f"{self.site}:{self.path}"

	def on_trash(self):
		wc.detach_audit_on_desk_delete(self, f"{self.site} {self.path}")

	def _fail(self, field, message):
		self.flags.problem_field = field
		frappe.throw(message, title=self.meta.get_label(field))
