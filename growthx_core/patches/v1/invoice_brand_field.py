"""Sales Invoice's gx_brand field (growthx_core.brands): every invoice PDF reads it (billing.tax_invoice), so it is
made here, where a failure fails the migrate. ensure_brands() makes it too, after every migrate, and leaves it
alone once it is there."""

from growthx_core import brands


def execute():
	brands.ensure_invoice_brand_field()
