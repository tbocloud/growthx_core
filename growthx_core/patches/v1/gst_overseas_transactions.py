"""GST Settings: SEZ / Overseas transactions on (growthx_core.setup.gst, step 6). Clients billed outside India
get an export invoice (billing.tax_invoice), which India Compliance refuses while they are off."""

import frappe


def execute():
	if "india_compliance" not in frappe.get_installed_apps():
		return
	if not frappe.db.get_single_value("GST Settings", "enable_overseas_transactions"):
		frappe.db.set_single_value("GST Settings", "enable_overseas_transactions", 1)
