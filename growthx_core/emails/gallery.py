"""The preview gallery (email redesign spec, section 7): every email, in each brand it is sent in, as HTML files
with sample data, plus an index page, for Arun to approve before release.

A builder module registers each email's sample with @sample("<catalogue id>"): a function that returns the email
for a brand. growthx_only marks the team alerts and the emails a Team Back Office customer never gets; they are
shown in GrowthX only. Add the module to MODULES.

    bench --site <site> execute growthx_core.emails.gallery.build --kwargs "{'out': '/path/to/gallery'}"
    bench --site <test site> execute growthx_core.emails.gallery.send_demo --kwargs "{'to': 'inbox@example.com'}"

send_demo can send fewer: only one brand's emails, only some email ids, or both, e.g.
    --kwargs "{'to': 'inbox@example.com', 'brand': 'growthx', 'ids': ['core-direct-invite', 'core-payment-link']}"
"""

import html
import importlib
import os
from collections.abc import Callable
from dataclasses import replace

from frappe.email.email_body import get_formatted_html

from growthx_core import brands
from growthx_core.emails import layout
from growthx_core.emails.layout import Button, Email, Item

SAMPLES: dict[str, tuple[Callable[[str], Email], bool]] = {}  # id -> (builder for a brand, growthx_only)
MODULES: list[str] = [  # builder modules that register samples
	"growthx_core.emails.billing",
	"growthx_core.emails.account",
	"growthx_core.emails.appointments",
	"growthx_core.emails.support",
]


def sample(email_id: str, *, growthx_only: bool = False):
	"""Register the decorated builder(brand) -> Email as the sample of `email_id`. growthx_only: team alerts and
	emails never sent to tbo."""

	def register(builder: Callable[[str], Email]) -> Callable[[str], Email]:
		SAMPLES[email_id] = (builder, growthx_only)
		return builder

	return register


def load() -> None:
	"""Import MODULES, so their samples are registered."""
	for module in MODULES:
		importlib.import_module(module)


def _cases():
	"""(email id, brand, builder) for every sample, in each brand it has."""
	for email_id, (builder, growthx_only) in sorted(SAMPLES.items()):
		for brand in ("growthx",) if growthx_only else brands.BRANDS:
			yield email_id, brand, builder


def build(out: str) -> str:
	"""Write the gallery into `out`: one page per sample per brand, exactly the HTML Frappe would send but with
	the images as files beside it (src instead of embed), the brands' images (layout.images), and index.html. Returns index.html's
	path."""
	load()
	os.makedirs(out, exist_ok=True)
	rows = []
	for email_id, brand, builder in _cases():
		email = builder(brand)
		page = get_formatted_html(email.subject, layout.render(brand, email), raw_html=True, add_css=False)
		name = f"{email_id}.{brand}.html"
		with open(os.path.join(out, name), "w", encoding="utf-8") as f:
			f.write(page.replace('embed="', 'src="'))
		rows.append(
			f'<tr><td>{html.escape(email_id)}</td><td>{brand}</td><td><a href="{name}">{html.escape(email.subject)}</a></td></tr>'
		)
	files = {
		image["filename"]: image["filecontent"] for brand in brands.BRANDS for image in layout.images(brand)
	}
	for name, content in files.items():
		with open(os.path.join(out, name), "wb") as f:
			f.write(content)
	index = os.path.join(out, "index.html")
	with open(index, "w", encoding="utf-8") as f:
		f.write(
			'<!DOCTYPE html>\n<html lang="en">\n<head><meta charset="utf-8"><title>Email gallery</title></head>\n'
			'<body style="font-family:sans-serif;margin:24px;">\n<h1>Email gallery</h1>\n'
			'<table cellpadding="6" border="1" style="border-collapse:collapse;">\n'
			"<tr><th>Email</th><th>Brand</th><th>Subject</th></tr>\n"
			+ "\n".join(rows)
			+ "\n</table>\n</body>\n</html>\n"
		)
	return index


def send_demo(to: str, brand: str | None = None, ids=None) -> list[tuple[str, str]]:
	"""Queue the samples, in each brand they have, to the one address `to`, with "[Demo] " before the subject and
	reply_to=None. For a test inbox, from a test site only. With no filter, every sample. `brand` ("growthx" or
	"tbo") sends only that brand's emails; `ids` (email ids, or one id) only those emails. A wrong brand or an
	unknown id sends nothing (ValueError). Returns what was queued: (email id, brand) for each email."""
	load()
	if brand is not None and brand not in brands.BRANDS:
		raise ValueError(f"brand must be one of {', '.join(brands.BRANDS)}, not {brand!r}")
	if ids is not None:
		ids = {ids} if isinstance(ids, str) else set(ids)
		unknown = sorted(ids - set(SAMPLES))
		if unknown:
			raise ValueError(f"no gallery sample for {', '.join(unknown)}")
	picked = [
		(email_id, case_brand, builder)
		for email_id, case_brand, builder in _cases()
		if (brand is None or case_brand == brand) and (ids is None or email_id in ids)
	]
	sent = []
	for email_id, case_brand, builder in picked:
		email = builder(case_brand)
		layout.send(case_brand, replace(email, subject=f"[Demo] {email.subject}"), [to], reply_to=None)
		sent.append((email_id, case_brand))
	return sent


@sample("layout-demo")
def layout_demo(brand: str) -> Email:
	"""The layout demo, not a catalogue email: every part filled, with the worst cases (a 60-character company
	name, the longest site address, customer text with HTML and Jinja in it). Later tasks may remove it."""
	values = brands.settings(brand)
	if brand == "growthx":
		site, item = "sreelakshmi-narasimha-agroexport.tbogrowthx.com", "Billax"
	else:
		site, item = "sree-lakshmi-narasimha-agro-exports-cold-storage.tbo365.io", values.product_name
	plan = "Annual Enterprise with Priority Support"
	price = "₹ 59,999.00 no GST (export of services)"
	return Email(
		subject=f"Layout demo: your {values.product_name} payment for {site}",
		label="LAYOUT DEMO",
		tone="attention",
		title="Every part of the email layout",
		greeting_name="Sree Lakshmi Narasimha Agro Exports & Cold Storage Pvt. Ltd.",
		intro=(
			"This sample shows every part of the shared email layout, filled with the longest values we expect."
			" It is not a real email.",
			"A ticket subject typed by a customer, shown as typed: <b>bold</b> {{ 7*7 }} {% raw %}",
			'A ticket message with links in it, shown as typed: <a href="/about">About</a>, src=logo.png,'
			" background:url(/x.png)",
		),
		details_heading="Payment details",
		details=(
			("Site", site),
			("Plan", f"{plan}, billed yearly"),
			("Amount", price),
			("Due date", "26 Dec 2026"),
		),
		code="482913",
		items=(Item(f"{item}, {plan} plan (1 year)", 1, price, price),),
		total=("Total due", price),
		button=Button("Pay now", f"{values.web_url}/customer/billing", pay=True),
		closing=(
			"Open your billing page with the button below, sign in and pay securely on PayU by card, UPI or net"
			" banking.",
		),
	)
