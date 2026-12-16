"""The shared email layout (emails/layout.py): its parts in order, escaping of every value, the images
carried inline (sent now or queued), Reply-To, the date and name formats (emails/formats.py), and the preview
gallery (emails/gallery.py), whose registry check covers every email builder that registers a sample.

Sends go through the real frappe.sendmail into Email Queue (rolled back), from a test outgoing Email Account,
so the queued MIME message is what is checked. Nothing is ever sent."""

import dataclasses
import email as email_lib
import os
import re
import struct
import tempfile
from datetime import date, datetime
from email import policy
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
import jinja2
from frappe.core.utils import html_to_plain_text
from frappe.email.email_body import EMBED_PATTERN, get_formatted_html
from frappe.tests import IntegrationTestCase
from markupsafe import Markup

from growthx_core import brands
from growthx_core.emails import formats, gallery, layout
from growthx_core.emails.layout import Button, Email, Item

GX_FOOTER = "TBO GrowthX · https://tbogrowthx.com"
TBO_FOOTER = "Team Back Office · https://teambackoffice.com"
TBO_SENDER = "Team Back Office <noreply@teambackoffice.com>"
TBO_INBOX = "support@teambackoffice.com"
HOSTILE = "<b>x</b> {{ 7*7 }} {% raw %}"  # a ticket subject a customer could type
# A ticket message with links and the like in it. Frappe puts its site address in front of each href=x,
# src=x and :url(x) (frappe/utils/data.py); the reader must see this exactly as typed.
LINKS = "<a href=\"/about\">About</a> HREF = '/x' Src =abc see src=logo.png, background:url(/x.png) : URL(y)"
CORE_HOST = "core.tbogrowthx.com"  # stands in for Core's own address (Frappe's get_url) after Frappe's passes
MALAYALAM = "ശ്രീ ലക്ഷ്മി"
ARABIC = "محمد"
URL = "https://example.test/customer/billing"
ACCOUNT_FOOTER = "Email Account footer for the layout test"
EIGHT_DIGIT_HEX = re.compile(r"#[0-9a-fA-F]{8}\b")
IMG = re.compile(r"<img\b[^>]*>")
IMAGE_NAMES = {
	"gx-email-banner.jpg",
	"gx-email-logo-growthx.png",
	"gx-email-logo-growthx-white.png",
	"gx-email-logo-tbo.png",
	"gx-email-logo-tbo-white.png",
	# the footer's social icon buttons, for a brand whose link is set (tbo)
	"gx-email-social-facebook.png",
	"gx-email-social-instagram.png",
	"gx-email-social-linkedin.png",
}
SOCIAL_ALTS = {"Facebook", "Instagram", "LinkedIn"}


def _images_used() -> set[str]:
	"""Every image an email of either brand carries (layout.images): the gallery copies exactly these."""
	return {f["filename"] for brand in brands.BRANDS for f in layout.images(brand)}


# Global Constraints: tone -> ((label text, label background), details tint, details bar)
TONE_COLOURS = {
	"success": (("#1f8f5f", "#e3f4ec"), "#e4f1f5", "#17667f"),
	"info": (("#1e7792", "#e4f1f5"), "#e4f1f5", "#17667f"),
	"attention": (("#f89a23", "#fff3e2"), "#fff3e2", "#f89a23"),
	"danger": (("#ffffff", "#d64527"), "#fff3e2", "#f89a23"),
	"neutral": (("#3f4a4f", "#eceff0"), "#e4f1f5", "#17667f"),
}


def _demo(**changes) -> Email:
	"""An email with every part filled."""
	email = Email(
		subject="Your payment for asha-traders.example.com",
		label="PENDING PAYMENT",
		tone="info",
		title="Your plan is ready for payment",
		greeting_name="Asha",
		intro=("Here are the payment details for your plan.",),
		details_heading="Payment details",
		details=(("Site", "asha-traders.example.com"), ("Plan", "Starter, billed monthly")),
		code="482913",
		items=(Item("Billax, Starter plan (1 month)", 1, "₹ 1,499.00", "₹ 1,499.00"),),
		total=("Total due", "₹ 1,499.00 incl. GST"),
		button=Button("Pay now", URL),
		closing=("Write to us with any questions.",),
	)
	return dataclasses.replace(email, **changes)


def _lines(html: str) -> list[str]:
	"""The plain-text part Frappe makes from the HTML, one entry per line, inner whitespace collapsed."""
	return [" ".join(line.split()) for line in html_to_plain_text(html).splitlines()]


def _brands_of(growthx_only: bool) -> tuple[str, ...]:
	return ("growthx",) if growthx_only else brands.BRANDS


def _shown(text: str) -> str:
	"""Text as the reader sees it: the invisible zero-width space left out, whitespace collapsed."""
	return " ".join(text.replace(layout.ZWSP, "").split())


def _typed(email: Email) -> list[str]:
	"""The plain-text values of an email (Markup fragments aside): what a customer or staff member may have typed."""
	values = (email.title, *email.intro, *(value for _, value in email.details), *email.closing)
	return [value for value in values if isinstance(value, str) and not isinstance(value, Markup)]


class LayoutCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		brands.ensure_brands()
		# The only outgoing account is this test's (rolled back), whatever the site has.
		frappe.db.set_value("Email Account", {"default_outgoing": 1}, "default_outgoing", 0)
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": "Layout Test",
				"email_id": "noreply@layout-test.example.com",
				"enable_outgoing": 1,
				"default_outgoing": 1,
				"smtp_server": "smtp.layout-test.example.com",
				"awaiting_password": 1,
				"footer": ACCOUNT_FOOTER,
			}
		).insert(ignore_permissions=True)
		self._forget_email_accounts()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self._forget_email_accounts()

	def _forget_email_accounts(self):
		"""Frappe caches the outgoing account per request; the rollback doesn't reset it."""
		if hasattr(frappe.local, "outgoing_email_account"):
			del frappe.local.outgoing_email_account

	def _queue_names(self) -> set[str]:
		return set(frappe.get_all("Email Queue", pluck="name"))

	def _queued(self, before: set[str]) -> list[str]:
		"""Email Queue rows made since `before`."""
		return sorted(self._queue_names() - before)

	def _mime(self, queue_name: str):
		return email_lib.message_from_string(
			frappe.db.get_value("Email Queue", queue_name, "message"), policy=policy.default
		)

	def _parts(self, message) -> tuple[str, str, list]:
		"""(html, plain text, inline image parts) of a queued message."""
		html = text = None
		images = []
		for part in message.walk():
			kind = part.get_content_type()
			if kind == "text/html":
				html = part.get_content()
			elif kind == "text/plain":
				text = part.get_content()
			elif part["Content-ID"]:
				images.append(part)
		return html, text, images

	def _send_one(self, brand: str, email: Email, **kwargs):
		"""layout.send to a@example.com, queued; the MIME message of the one Email Queue row it made."""
		before = self._queue_names()
		layout.send(brand, email, ["a@example.com"], **kwargs)
		queued = self._queued(before)
		self.assertEqual(len(queued), 1)
		return self._mime(queued[0])

	def _after_frappe(self, brand: str, email: Email) -> dict[str, tuple[str, str]]:
		"""The email after every pass Frappe makes, with Core's own address (CORE_HOST) as Frappe's get_url:
		{where: (content, what the reader sees)} for the formatted message (get_formatted_html, as the
		gallery shows it) and the queued HTML and plain-text parts."""
		with patch("frappe.utils.data.get_url", return_value=f"https://{CORE_HOST}"):
			formatted = get_formatted_html(
				email.subject, layout.render(brand, email), raw_html=True, add_css=False
			)
			queued_html, queued_text, _ = self._parts(self._send_one(brand, email))
		return {
			"formatted": (formatted, html_to_plain_text(formatted)),
			"queued html": (queued_html, html_to_plain_text(queued_html)),
			"queued text": (queued_text, queued_text),
		}


class TestEmailLayout(LayoutCase):
	# ------------------------------------------------------------ render

	def test_render_has_layout_parts(self):
		for brand, footer, other in (("growthx", GX_FOOTER, TBO_FOOTER), ("tbo", TBO_FOOTER, GX_FOOTER)):
			html = layout.render(brand, _demo())
			lines = _lines(html)
			self.assertRegex(html, r"<table\b[^>]*max-width:600px", brand)
			for text in (
				"PENDING PAYMENT",
				"Your plan is ready for payment",
				"Hello Asha,",
				"Here are the payment details for your plan.",
				"Payment details",
				"482913",
				"Site: asha-traders.example.com",
				"Plan: Starter, billed monthly",
				"Item Total",  # one line at quantity 1: no Qty or Price column (spec 11)
				"Billax, Starter plan (1 month) ₹ 1,499.00",
				"Total due ₹ 1,499.00 incl. GST",
				"Write to us with any questions.",
				"Pay now",
				URL,  # the button's link, written out (the plain text drops link addresses)
				footer,
			):
				self.assertIn(text, lines, f"{brand}: {text}")
			self.assertIn(f'href="{URL}"', html, brand)
			self.assertNotIn(other, html, brand)
			self.assertNotIn("unsubscribe", html.lower(), brand)
			# The order of the layout (spec 5).
			order = [
				html.index("PENDING PAYMENT"),
				html.index("Your plan is ready for payment"),
				html.index("Hello Asha,"),
				html.index("Here are the payment details"),
				html.index("Payment details"),
				html.index("Billax, Starter plan"),
				html.index("Write to us with any questions."),
				html.index(">Pay now<"),
				html.index(footer),
			]
			self.assertEqual(order, sorted(order), brand)

	def test_long_values_wrap(self):
		"""A value with no break point, such as a site address in a title, wraps on a phone instead of widening
		the email past the screen: the title, greeting, intro and closing break long words, as the details rows
		do. Found in the gallery at 360 px (renewal-paid-final and the trial emails)."""
		site = "sreelakshminarasimhaagroexportsandcoldstorage.tbogrowthx.com"
		email = _demo(
			title=f"{site} will be suspended",
			greeting_name=site,
			intro=(f"Your plan for {site} has ended.",),
			closing=(f"Write to us about {site}.",),
		)
		html = layout.render("growthx", email)
		for text in (email.title, f"Hello {site},", *email.intro, *email.closing):
			tag = re.search(r'<(?:h1|p) style="([^"]*)">' + re.escape(text), html)
			self.assertIsNotNone(tag, text)
			self.assertIn("word-break:break-word;", tag.group(1), text)

	def test_items_columns(self):
		"""Qty and Price appear when any line has another quantity or a price unlike its total."""
		items = (
			Item("Billax, Starter plan (1 month)", 1, "₹ 1,499.00", "₹ 1,499.00"),
			Item("Extra user", 2, "₹ 250.00", "₹ 500.00"),
		)
		html = layout.render("growthx", _demo(items=items, total=("Total due", "₹ 1,999.00")))
		lines = _lines(html)
		for text in (
			"Item Qty Price Total",
			"Billax, Starter plan (1 month) 1 ₹ 1,499.00 ₹ 1,499.00",
			"Extra user 2 ₹ 250.00 ₹ 500.00",
			"Total due ₹ 1,999.00",
		):
			self.assertIn(text, lines)
		self.assertEqual(html.count('colspan="2"'), 2)  # the total row spans the four columns

		html = layout.render("growthx", _demo())
		self.assertNotIn(">Qty<", html)
		self.assertNotIn(">Price<", html)
		self.assertNotIn("colspan", html)

	def test_summary_rows(self):
		"""summary_rows (the payout's Commission and Less TDS): between the item rows and the total row, in
		order, not bold, escaped like any other value."""
		email = _demo(
			items=(
				Item("Nair Textiles Pvt Ltd (first month)", 1, "₹ 3,000.00", "₹ 3,000.00"),
				Item("Kochi Spices LLP (recurring)", 1, "₹ 1,500.00", "₹ 1,500.00"),
			),
			summary_rows=(("Commission", "₹ 4,500.00"), ("Less TDS (2%)", "₹ 90.00")),
			total=("Paid to you", "₹ 4,410.00"),
		)
		html = layout.render("growthx", email)
		lines = _lines(html)
		expected = [
			"Item Total",
			"Nair Textiles Pvt Ltd (first month) ₹ 3,000.00",
			"Kochi Spices LLP (recurring) ₹ 1,500.00",
			"Commission ₹ 4,500.00",
			"Less TDS (2%) ₹ 90.00",
			"Paid to you ₹ 4,410.00",
		]
		start = lines.index(expected[0])
		self.assertEqual(lines[start : start + len(expected)], expected)
		for label in ("Commission", "Less TDS (2%)"):
			row = re.search(rf"<tr>(?:(?!</tr>).)*>{re.escape(label)}</td>.*?</tr>", html)
			self.assertTrue(row, label)
			self.assertNotIn("font-weight:700", row.group(0), label)
		total = re.search(r"<tr>(?:(?!</tr>).)*>Paid to you</td>.*?</tr>", html)
		self.assertIn("font-weight:700", total.group(0))

		# With Qty and Price columns, each summary row spans them, like the total row.
		items = (*email.items, Item("Extra user", 2, "₹ 250.00", "₹ 500.00"))
		html = layout.render("growthx", dataclasses.replace(email, items=items))
		self.assertEqual(html.count('colspan="2"'), 2 * 3)
		self.assertIn("Less TDS (2%) ₹ 90.00", _lines(html))

		# Escaped, braces included, and never run as a template.
		html = layout.render("growthx", _demo(summary_rows=((HOSTILE, HOSTILE),)))
		self.assertIn("&lt;b&gt;x&lt;/b&gt; &#123;&#123; 7*7 &#125;&#125; &#123;% raw %&#125;", html)
		self.assertNotIn("<b>x</b>", html)
		self.assertNotIn("{{", html)
		sent = html_to_plain_text(get_formatted_html("s", html, raw_html=True, add_css=False))
		self.assertEqual(sent.count(HOSTILE), 2)
		self.assertNotIn("x</b> 49", sent)

	def test_without_summary_rows_renders_as_before(self):
		"""An email without summary_rows renders exactly as layout.html without the summary-rows block: every
		gallery sample, in each brand it has."""
		with open(frappe.get_app_path("growthx_core", "emails", "layout.html"), encoding="utf-8") as f:
			source = f.read()
		without, found = re.subn(
			r"\{%- for label, amount in email\.summary_rows %\}\n.*?\{%- endfor %\}\n", "", source, flags=re.S
		)
		self.assertEqual(found, 1)
		before = layout._ENV.overlay(loader=jinja2.DictLoader({"layout.html": without}))
		gallery.load()
		cases = list(gallery._cases())
		self.assertTrue(cases)
		for email_id, brand, builder in cases:
			email = builder(brand)
			if email.summary_rows:
				continue
			with self.subTest(email=email_id, brand=brand):
				now = layout.render(brand, email)
				with patch.object(layout, "_ENV", before):
					self.assertEqual(layout.render(brand, email), now)

	def test_render_images_embedded(self):
		for brand in brands.BRANDS:
			html = layout.render(brand, _demo())
			tags = IMG.findall(html)
			social = [field for field, _ in brands.SOCIAL_LINKS if brands.settings(brand)[field]]
			self.assertEqual(len(tags), 3 + len(social), brand)  # logo, banner, footer logo, social icons
			embeds = []
			for tag in tags:
				found = re.search(r'\bembed="(gx-email-[a-z-]+\.(?:png|jpg))"', tag)
				self.assertTrue(found, tag)
				self.assertNotIn("src=", tag)
				embeds.append(found.group(1))
			self.assertNotRegex(html, r"src=[\"']?http")
			display_name = brands.settings(brand).display_name
			for tag in tags:
				if "logo" in tag:
					self.assertIn(f'alt="{display_name}"', tag)
				elif "gx-email-social-" in tag:  # the network's name, for when images are off
					self.assertIn(re.search(r'alt="([^"]*)"', tag).group(1), SOCIAL_ALTS)
				else:  # the banner: decorative, teal behind it for when images are off
					self.assertIn('alt=""', tag)
					self.assertIn("#1e7792", tag)

			files = layout.images(brand)
			self.assertEqual(len(files), 3 + len(social), brand)
			self.assertEqual(sorted(f["filename"] for f in files), sorted(embeds), brand)
			for f in files:
				self.assertIsInstance(f["filecontent"], bytes)
			self.assertLessEqual(sum(len(f["filecontent"]) for f in files), 150_000, brand)

	def test_render_escapes_and_neutralises_templates(self):
		html = layout.render(
			"growthx", _demo(title=HOSTILE, intro=(HOSTILE,), details=(("Subject", HOSTILE),))
		)
		self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)
		self.assertIn("&#123;&#123; 7*7 &#125;&#125;", html)
		self.assertIn("&#123;% raw %&#125;", html)
		self.assertNotIn("<b>x</b>", html)
		self.assertNotIn("{{", html)
		self.assertNotIn("{%", html)
		self.assertNotIn("{#", html)

		# Frappe runs a raw_html message through Jinja: the text comes out literally, three times.
		sent = html_to_plain_text(get_formatted_html("s", html, raw_html=True, add_css=False))
		self.assertEqual(sent.count(HOSTILE), 3)

		# A trusted fragment keeps its markup; what it was formatted with is escaped, braces included.
		html = layout.render("growthx", _demo(intro=(Markup("<b>{}</b>").format("<i>"),)))
		self.assertIn("<b>&lt;i&gt;</b>", html)
		html = layout.render("growthx", _demo(intro=(Markup("<b>{}</b>").format("{{ 7*7 }}"),)))
		self.assertIn("<b>&#123;&#123; 7*7 &#125;&#125;</b>", html)

		# Frappe refuses to render a template containing ".__" ("Illegal template"): customer text with it
		# must not stop the email.
		html = layout.render("growthx", _demo(details=(("Subject", "see settings.__class__"),)))
		self.assertNotIn(".__", html)
		sent = html_to_plain_text(get_formatted_html("s", html, raw_html=True, add_css=False))
		self.assertIn("see settings.__class__", sent)

		# Premailer decodes &#34; back to a quote, and Frappe then turns every embed="path" in the formatted
		# message into a file read from disk: customer text must never form one.
		typed = "embed=\"private/files/x.pdf\" embed='files/y.png'"
		html = layout.render("growthx", _demo(intro=(typed,), details=(("Subject", typed),)))
		sent = get_formatted_html("s", html, raw_html=True, add_css=False)
		self.assertEqual(
			sorted(EMBED_PATTERN.findall(sent)),
			sorted(f["filename"] for f in layout.images("growthx")),
		)
		self.assertIn("private/files/x.pdf", html_to_plain_text(sent))

		# Frappe then puts its own address in front of every href=x, src=x and :url(x) it finds, quoted or
		# not: in the HTML (scrub_urls in get_formatted_html) and in the plain-text part (expand_relative_urls).
		# Customer text holding them reaches the reader as typed, with no address put into it.
		email = _demo(intro=(LINKS,), details=(("Message", LINKS),))
		for where, (content, seen) in self._after_frappe("growthx", email).items():
			with self.subTest(where=where):
				self.assertNotIn(CORE_HOST, content)
				self.assertEqual(_shown(seen).count(LINKS), 2)

		# A trusted link keeps its tag (Frappe leaves an http address alone); the text it was formatted
		# with is guarded like any other.
		reset = "https://example.test/reset?key=1"
		email = _demo(intro=(Markup('<a href="{}">{}</a>').format(reset, "see src=abc"),))
		self.assertIn(f'<a href="{reset}">see src{layout.ZWSP}=abc</a>', layout.render("growthx", email))
		for where, (content, seen) in self._after_frappe("growthx", email).items():
			with self.subTest(where=where):
				self.assertNotIn(CORE_HOST, content)
				self.assertIn("see src=abc", _shown(seen))
				if where != "queued text":  # Frappe's plain-text part leaves link addresses out
					self.assertIn(f'<a href="{reset}">', content)

	def test_optional_parts_left_out(self):
		html = layout.render(
			"growthx",
			_demo(
				greeting_name=None,
				details=(("Site", "asha-traders.example.com"), ("Due date", None)),
				items=(),
				total=None,
				button=None,
			),
		)
		self.assertNotIn("Hello", html)
		self.assertNotIn("Due date", html)
		self.assertIn("asha-traders.example.com", html)
		self.assertNotIn("<th", html)
		self.assertNotIn("Total due", html)
		self.assertNotIn("Pay now", html)
		self.assertNotIn(URL, html)
		for text in (html, html_to_plain_text(html)):
			self.assertNotIn("None", text)

		# Nothing at all but the required parts.
		bare = Email(subject="s", label="SITE DELETED", tone="neutral", title="Your site has been deleted")
		html = layout.render("growthx", bare)
		self.assertNotIn("border-left:4px", html)  # no details box
		for text in (html, html_to_plain_text(html)):
			self.assertNotIn("None", text)

		# Privacy policy: tbo hides it when its record has none; growthx falls back to {web_url}/privacy.
		frappe.db.set_value("GX Brand", "tbo", "privacy_url", "")
		html = layout.render("tbo", _demo())
		self.assertNotIn("Privacy policy", html)
		self.assertIn("Contact us", html)
		frappe.db.set_value("GX Brand", "tbo", "privacy_url", "https://teambackoffice.com/privacy-policy")
		self.assertIn('href="https://teambackoffice.com/privacy-policy"', layout.render("tbo", _demo()))

		frappe.db.set_value("GX Brand", "growthx", "privacy_url", "")
		web_url = brands.settings("growthx").web_url
		html = layout.render("growthx", _demo())
		self.assertIn(f'href="{web_url}/privacy"', html)
		self.assertIn("Privacy policy", html)
		for text in (html, html_to_plain_text(html)):
			self.assertNotIn("None", text)

	def test_footer_links(self):
		for brand, company, inbox in (
			("growthx", "https://tbogrowthx.com", brands.settings("growthx").support_email),
			("tbo", "https://teambackoffice.com", TBO_INBOX),
		):
			html = layout.render(brand, _demo())
			self.assertIn(f'href="{company}"', html, brand)
			self.assertIn(f'href="mailto:{inbox}"', html, brand)
			web_url = brands.settings(brand).web_url
			self.assertRegex(html, rf'<a\b[^>]*href="{re.escape(web_url)}"[^>]*>\s*<img\b[^>]*logo', brand)

	def _social_row(self, html: str) -> str:
		"""What the footer has between the company link and the Privacy policy / Contact us row."""
		footer = html[html.index('bgcolor="#17667f" style="background-color:#17667f;padding:28px') :]
		start = footer.index("</a></p>") + len("</a></p>")  # the end of the company link
		end = footer.rindex("<p ", 0, footer.index("Contact us"))
		return footer[start:end].strip()

	def test_social_links(self):
		"""The footer's social links (Arun, 16 Dec: Team Back Office only, as icon buttons): a row of round
		icons, Facebook, Instagram, LinkedIn, each an inline image (cid) linked to the page, alt the network's
		name, 32 x 32. Only those set show, and images() carries exactly their icons; with none set (GrowthX)
		there is no row and no extra image."""
		urls = {
			"facebook_url": "https://www.facebook.com/teambackofficeinternational",
			"instagram_url": "https://www.instagram.com/team.backoffice/",
			"linkedin_url": "https://www.linkedin.com/company/81356413/",
		}
		self.assertEqual({field: brands.SEEDS["tbo"][field] for field in urls}, urls)  # a new tbo record
		for field in urls:
			self.assertNotIn(field, brands.SEEDS["growthx"])
		frappe.db.set_value("GX Brand", "tbo", urls)
		frappe.db.set_value("GX Brand", "growthx", dict.fromkeys(urls))
		icons = {
			"facebook_url": ("gx-email-social-facebook.png", "Facebook"),
			"instagram_url": ("gx-email-social-instagram.png", "Instagram"),
			"linkedin_url": ("gx-email-social-linkedin.png", "LinkedIn"),
		}
		font = "-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif"

		def cell(field, last=False):
			name, alt = icons[field]
			return (
				f'<td style="padding:12px {"0" if last else "10px"} 0 0;"><a href="{urls[field]}" target="_blank"'
				f' style="text-decoration:none;"><img embed="{name}" alt="{alt}" width="32" height="32" border="0"'
				f' style="display:block;border:0;width:32px;height:32px;font-family:{font};font-size:12px;'
				'line-height:16px;color:#ffffff;"></a></td>'
			)

		def row(*cells):
			return (
				'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
				+ "".join(cells)
				+ "</tr></table>"
			)

		base = {brand: set(layout._image_names(brand)) for brand in brands.BRANDS}
		html = layout.render("tbo", _demo())
		self.assertEqual(
			self._social_row(html),
			row(cell("facebook_url"), cell("instagram_url"), cell("linkedin_url", last=True)),
		)
		self.assertEqual(
			{f["filename"] for f in layout.images("tbo")},
			base["tbo"] | {name for name, _ in icons.values()},
		)
		for f in layout.images("tbo"):
			if f["filename"].startswith("gx-email-social-"):  # 64 x 64 PNGs, shown at 32 x 32
				self.assertEqual(struct.unpack(">II", f["filecontent"][16:24]), (64, 64))
				self.assertLess(len(f["filecontent"]), 2048)

		html = layout.render("growthx", _demo())
		self.assertEqual(self._social_row(html), "")  # no row, no empty cell or spacer
		for text in (
			"Facebook",
			"Instagram",
			"LinkedIn",
			"facebook.com",
			"instagram.com",
			"gx-email-social-",
		):
			self.assertNotIn(text, html)
		self.assertEqual(
			[f["filename"] for f in layout.images("growthx")], list(layout._image_names("growthx"))
		)

		# Only the ones set appear, and images() carries only their icons.
		frappe.db.set_value("GX Brand", "tbo", {"facebook_url": "", "instagram_url": None})
		html = layout.render("tbo", _demo())
		self.assertEqual(self._social_row(html), row(cell("linkedin_url", last=True)))
		self.assertEqual(
			{f["filename"] for f in layout.images("tbo")}, base["tbo"] | {"gx-email-social-linkedin.png"}
		)
		frappe.db.set_value("GX Brand", "growthx", "instagram_url", "https://www.instagram.com/example/")
		html = layout.render("growthx", _demo())
		self.assertIn('<a href="https://www.instagram.com/example/"', self._social_row(html))
		self.assertIn('alt="Instagram"', self._social_row(html))
		self.assertEqual(
			{f["filename"] for f in layout.images("growthx")},
			base["growthx"] | {"gx-email-social-instagram.png"},
		)

	def test_tones(self):
		for tone in layout.TONES:
			(text, background), tint, bar = TONE_COLOURS[tone]
			html = layout.render("growthx", _demo(tone=tone))
			label = re.search(r'<td\b[^>]*style="([^"]*)"[^>]*>PENDING PAYMENT</td>', html)
			self.assertTrue(label, tone)
			self.assertRegex(label.group(1), rf"(?<![-\w])color:{text}", tone)
			self.assertIn(f"background-color:{background}", label.group(1), tone)
			box = re.search(r'<table\b[^>]*style="([^"]*border-left:4px[^"]*)"', html)
			self.assertTrue(box, tone)
			self.assertIn(f"background-color:{tint}", box.group(1), tone)
			self.assertIn(f"border-left:4px solid {bar}", box.group(1), tone)
			if tone == "danger":
				self.assertIn("border:1px solid #f89a23", box.group(1))
			else:
				self.assertNotIn("border:1px solid #f89a23", box.group(1), tone)
		with self.assertRaises(ValueError):
			layout.render("growthx", _demo(tone="warning"))

	def test_button_colours(self):
		def button_colour(html: str) -> str:
			found = re.search(r"background-color:(#[0-9a-f]{6});[^>]*>\s*<a\b[^>]*>Pay now</a>", html)
			self.assertTrue(found)
			return found.group(1)

		html = layout.render("growthx", _demo(tone="success", button=Button("Pay now", URL, pay=True)))
		self.assertEqual(button_colour(html), "#f89a23")
		html = layout.render("growthx", _demo(tone="success", button=Button("Pay now", URL)))
		self.assertEqual(button_colour(html), "#17667f")
		self.assertNotIn("#f89a23", html)

	def test_no_eight_digit_hex(self):
		for brand in brands.BRANDS:
			for tone in layout.TONES:
				html = layout.render(brand, _demo(tone=tone, button=Button("Pay now", URL, pay=True)))
				self.assertIsNone(EIGHT_DIGIT_HEX.search(html), (brand, tone))

	def test_non_ascii(self):
		email = _demo(
			subject=f"Payment for {MALAYALAM} {ARABIC}",
			greeting_name=MALAYALAM,
			details=(("Company", ARABIC),),
		)
		html = layout.render("tbo", email)
		for text in (html, html_to_plain_text(html)):
			self.assertIn(f"Hello {MALAYALAM},", text)
			self.assertIn(ARABIC, text)

		message = self._send_one("tbo", email)
		self.assertEqual(str(message["Subject"]), f"Payment for {MALAYALAM} {ARABIC}")
		queued_html, queued_text, _ = self._parts(message)
		for text in (queued_html, queued_text):
			self.assertIn(f"Hello {MALAYALAM},", text)
			self.assertIn(ARABIC, text)

	# ------------------------------------------------------------ send

	def test_send_queued_carries_inline_images(self):
		message = self._send_one("tbo", _demo(), now=False)
		html, text, images = self._parts(message)
		self.assertEqual(len(images), len(layout.images("tbo")))  # its social icons too
		self.assertGreater(len(images), 3)
		for part in images:
			self.assertEqual(part.get_content_maintype(), "image")
			self.assertIn(f"cid:{part['Content-ID'].strip('<>')}", html)
		self.assertEqual(
			sorted(part.get_filename() for part in images),
			sorted(f["filename"] for f in layout.images("tbo")),
		)
		self.assertNotIn("embed=", html)
		self.assertEqual(str(message["From"]), brands.sender("tbo"))
		self.assertEqual(str(message["From"]), TBO_SENDER)
		self.assertEqual(str(message["Reply-To"]), TBO_INBOX)
		# Our layout only: no Frappe frame or footer, no Email Account footer.
		for frappe_text in (ACCOUNT_FOOTER, "email-footer-container", "default-mail-footer"):
			self.assertNotIn(frappe_text, html)
			self.assertNotIn(frappe_text, text)
		self.assertIn(TBO_FOOTER, html)
		self.assertIn("https://example.test/customer/billing", text)
		for content in (str(message["Subject"]), html, text):
			self.assertNotRegex(content.lower(), "growthx")

	def test_send_reply_to_variants(self):
		gx_inbox = brands.settings("growthx").support_email
		message = self._send_one("growthx", _demo())
		self.assertEqual(str(message["Reply-To"]), gx_inbox)

		# reply_to=None: Core sets none (frappe.sendmail gets no reply_to). Frappe then gives the From
		# address, as for any email sent without one; never the support inbox.
		with patch.object(frappe, "sendmail", wraps=frappe.sendmail) as sendmail:
			message = self._send_one("growthx", _demo(), reply_to=None)
		self.assertNotIn("reply_to", sendmail.call_args.kwargs)
		self.assertNotEqual(str(message["Reply-To"]), gx_inbox)
		self.assertEqual(str(message["Reply-To"]), message["From"].addresses[0].addr_spec)

		message = self._send_one("growthx", _demo(), reply_to="x@example.com")
		self.assertEqual(str(message["Reply-To"]), "x@example.com")

	def test_send_arguments(self):
		"""What layout.send passes to frappe.sendmail."""
		attachments = [{"fname": "a.txt", "fcontent": b"hello"}]
		with patch.object(frappe, "sendmail") as sendmail:
			layout.send(
				"tbo",
				_demo(),
				["a@example.com"],
				cc=["c@example.com"],
				attachments=attachments,
				now=True,
				reference_doctype="GX Account",
				reference_name="GXA-1",
			)
		kwargs = sendmail.call_args.kwargs
		self.assertEqual(kwargs["recipients"], ["a@example.com"])
		self.assertEqual(kwargs["subject"], _demo().subject)
		self.assertEqual(kwargs["message"], layout.render("tbo", _demo()))
		self.assertIs(kwargs["raw_html"], True)
		self.assertIs(kwargs["add_css"], False)
		self.assertEqual(kwargs["inline_images"], layout.images("tbo"))
		self.assertEqual(kwargs["sender"], TBO_SENDER)
		self.assertEqual(kwargs["reply_to"], TBO_INBOX)
		self.assertEqual(kwargs["cc"], ["c@example.com"])
		self.assertEqual(kwargs["attachments"], attachments)
		self.assertIs(kwargs["now"], True)
		self.assertEqual((kwargs["reference_doctype"], kwargs["reference_name"]), ("GX Account", "GXA-1"))

		with patch.object(frappe, "sendmail") as sendmail:
			layout.send("growthx", _demo(), ["a@example.com"])
		kwargs = sendmail.call_args.kwargs
		self.assertNotIn("sender", kwargs)  # the default outgoing Email Account, as today
		self.assertIs(kwargs["now"], False)

	# ------------------------------------------------------------ gallery

	def test_every_sample_renders(self):
		gallery.load()
		self.assertTrue(gallery.SAMPLES)
		for email_id, (builder, growthx_only) in gallery.SAMPLES.items():
			for brand in _brands_of(growthx_only):
				with self.subTest(email=email_id, brand=brand):
					email = builder(brand)
					self.assertIsInstance(email, Email)
					html = layout.render(brand, email)
					text = html_to_plain_text(html)
					for content in (html, text):
						self.assertNotIn("None", content)
					self.assertIsNone(EIGHT_DIGIT_HEX.search(html))
					for tag in IMG.findall(html):
						self.assertRegex(tag, r'\balt="[^"]*"')
					if brand == "tbo":
						for content in (email.subject, html, text):
							self.assertNotIn("growthx", content.lower())
							self.assertNotIn("tbogrowthx", content.lower())
					# The same after Frappe's own passes, which come after render: the typed text arrives
					# as typed, and Frappe puts no address into it.
					for where, (content, seen) in self._after_frappe(brand, email).items():
						self.assertNotIn(CORE_HOST, content, where)
						for value in _typed(email):
							self.assertIn(_shown(value), _shown(seen), where)
						if brand == "tbo":
							self.assertNotIn("growthx", content.lower(), where)
							self.assertNotIn("tbogrowthx", content.lower(), where)

	def test_gallery_build(self):
		gallery.load()
		with tempfile.TemporaryDirectory() as out:
			index = gallery.build(out)
			self.assertEqual(index, os.path.join(out, "index.html"))
			pages = {
				f"{email_id}.{brand}.html": (builder, brand)
				for email_id, (builder, growthx_only) in gallery.SAMPLES.items()
				for brand in _brands_of(growthx_only)
			}
			self.assertLessEqual(_images_used(), IMAGE_NAMES)
			self.assertEqual(set(os.listdir(out)), {"index.html", *pages, *_images_used()})
			with open(index, encoding="utf-8") as f:
				listing = f.read()
			for name, (builder, brand) in pages.items():
				self.assertIn(f'href="{name}"', listing)
				with open(os.path.join(out, name), encoding="utf-8") as f:
					page = f.read()
				email = builder(brand)
				sent = get_formatted_html(
					email.subject, layout.render(brand, email), raw_html=True, add_css=False
				)
				self.assertEqual(page, sent.replace('embed="', 'src="'), name)
				self.assertNotIn("embed=", page)
				self.assertRegex(page, r'src="gx-email-')
			for name in _images_used():
				with open(os.path.join(out, name), "rb") as f:
					on_disk = f.read()
				path = frappe.get_app_path("growthx_core", "public", "images", "email", name)
				with open(path, "rb") as f:
					self.assertEqual(on_disk, f.read(), name)

	def test_send_demo(self):
		"""No filter: every sample, in each brand it has. It returns what it queued, (email id, brand) each."""
		gallery.load()
		expected = [
			(email_id, brand)
			for email_id, (_, growthx_only) in sorted(gallery.SAMPLES.items())
			for brand in _brands_of(growthx_only)
		]
		before = self._queue_names()
		self.assertEqual(gallery.send_demo("demo@example.com"), expected)
		queued = self._queued(before)
		self.assertEqual(len(queued), len(expected))
		for name in queued:
			recipients = frappe.get_all(
				"Email Queue Recipient", {"parent": name}, pluck="recipient", order_by="idx"
			)
			self.assertEqual(recipients, ["demo@example.com"])
			message = self._mime(name)
			self.assertTrue(str(message["Subject"]).startswith("[Demo] "), message["Subject"])
			self.assertNotIn(str(message["Reply-To"]), (TBO_INBOX, brands.settings("growthx").support_email))

	def test_send_demo_filters(self):
		"""brand ("growthx" or "tbo") and ids (email ids) pick the samples sent, for a smaller demo (Resend's
		daily limit is shared with production). A wrong brand or an unknown id sends nothing."""
		gallery.load()
		every = [
			(email_id, brand)
			for email_id, (_, growthx_only) in sorted(gallery.SAMPLES.items())
			for brand in _brands_of(growthx_only)
		]
		cases = {
			"growthx only": ({"brand": "growthx"}, [case for case in every if case[1] == "growthx"]),
			"tbo only": ({"brand": "tbo"}, [case for case in every if case[1] == "tbo"]),
			"some emails": (
				{"ids": ["support-new-ticket", "core-direct-invite"]},
				[
					("core-direct-invite", "growthx"),
					("core-direct-invite", "tbo"),
					("support-new-ticket", "growthx"),
				],
			),
			"some emails in one brand": (
				{"ids": ("core-direct-invite", "support-new-ticket"), "brand": "tbo"},
				[("core-direct-invite", "tbo")],
			),
			"one email id as text": (
				{"ids": "core-password-reset"},
				[("core-password-reset", "growthx"), ("core-password-reset", "tbo")],
			),
			"a GrowthX-only email in tbo": ({"ids": ["support-new-ticket"], "brand": "tbo"}, []),
			"no filter": ({}, every),
		}
		self.assertTrue(cases["tbo only"][1])
		self.assertLess(len(cases["tbo only"][1]), len(cases["growthx only"][1]))
		for label, (filters, expected) in cases.items():
			with self.subTest(label), patch.object(layout, "send") as send:
				self.assertEqual(gallery.send_demo("demo@example.com", **filters), expected)
				self.assertEqual(
					[(call.args[0], call.args[2], call.kwargs) for call in send.call_args_list],
					[(brand, ["demo@example.com"], {"reply_to": None}) for _, brand in expected],
				)
				for call, (email_id, brand) in zip(send.call_args_list, expected, strict=True):
					builder, _ = gallery.SAMPLES[email_id]
					self.assertEqual(call.args[1].subject, f"[Demo] {builder(brand).subject}")

		# A filter really queues only what it picked.
		before = self._queue_names()
		sent = gallery.send_demo("demo@example.com", ids=["core-direct-invite"], brand="tbo")
		self.assertEqual(sent, [("core-direct-invite", "tbo")])
		self.assertEqual(len(self._queued(before)), 1)

		for filters in ({"brand": "gx"}, {"brand": ""}, {"ids": ["core-direct-invite", "no-such-email"]}):
			with self.subTest(filters), patch.object(layout, "send") as send:
				with self.assertRaises(ValueError):
					gallery.send_demo("demo@example.com", **filters)
				send.assert_not_called()


class TestFormats(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_day(self):
		self.assertEqual(formats.day(date(2026, 12, 6)), "6 Dec 2026")
		self.assertEqual(formats.day(datetime(2026, 12, 26, 23, 59)), "26 Dec 2026")
		self.assertEqual(formats.day("2027-01-02"), "2 Jan 2027")

	def test_time_label(self):
		kolkata, dubai = ZoneInfo("Asia/Kolkata"), ZoneInfo("Asia/Dubai")
		self.assertEqual(formats.time_label(datetime(2026, 12, 6, 15, 30, tzinfo=kolkata)), "3:30 pm IST")
		self.assertEqual(formats.time_label(datetime(2026, 12, 6, 9, 5, tzinfo=kolkata)), "9:05 am IST")
		self.assertEqual(formats.time_label(datetime(2026, 12, 6, 12, 0, tzinfo=kolkata)), "12:00 pm IST")
		self.assertEqual(formats.time_label(datetime(2026, 12, 6, 0, 15, tzinfo=kolkata)), "12:15 am IST")
		self.assertEqual(formats.time_label(datetime(2026, 12, 6, 10, 0, tzinfo=dubai)), "10:00 am GMT+4")
		self.assertEqual(
			formats.time_label(datetime(2026, 12, 6, 14, 0, tzinfo=ZoneInfo("UTC"))), "2:00 pm UTC"
		)
		self.assertEqual(
			formats.time_label(datetime(2026, 12, 6, 14, 0, tzinfo=ZoneInfo("Europe/London"))), "2:00 pm GMT"
		)
		with self.assertRaises(ValueError):
			formats.time_label(datetime(2026, 12, 6, 14, 0))  # no time zone

	def test_greeting_name(self):
		email = "layout-greeting@example.com"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Asha",
				"last_name": "Menon",
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
		self.assertEqual(formats.greeting_name(email, "Asha Traders"), "Asha Menon")
		frappe.db.set_value("User", email, "full_name", email)  # a name that is the address itself
		self.assertEqual(formats.greeting_name(email, "Asha Traders"), "Asha Traders")
		frappe.db.set_value("User", email, "full_name", "")
		self.assertEqual(formats.greeting_name(email, "Asha Traders"), "Asha Traders")
		self.assertEqual(formats.greeting_name("nobody-here@example.com", "Asha Traders"), "Asha Traders")
		self.assertEqual(formats.greeting_name(None, "Asha Traders"), "Asha Traders")
		self.assertIsNone(formats.greeting_name(None, None))
		self.assertIsNone(formats.greeting_name(email, None))
