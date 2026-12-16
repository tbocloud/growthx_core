"""One branded layout for every email Core sends (email redesign spec, section 5).

An email is an `Email`: its words and figures. `render` puts it into layout.html with the brand's logo, links and
footer (brands.settings); `send` sends that as the whole message (Frappe's raw_html: no Frappe frame, no Email
Account footer), with its images (images()) carried inside it as inline parts referenced by cid:, whether the email
is sent at once or queued.

Every value is HTML-escaped. A `Markup` value is a trusted fragment built with Markup("...{}...").format(value),
which escapes the value. Then Frappe's own passes over the message are kept away from what a value says
(_finalize), so customer text, such as a ticket subject or a company name, reaches the reader as typed:
- Jinja (raw_html renders the message): braces become &#123; and &#125;, in the whole value.
- Frappe refuses a template containing ".__": it becomes "&#46;__", in the whole value.
- Frappe rewrites the message's text with three patterns, all case-sensitive and none caring whether they are
  inside a tag. href=x and src=x get the Core site's address put in front of x (frappe/utils/data.py
  URLS_NOT_HTTP_TAG_PATTERN), and ":url(x)" likewise (URL_NOTATION_PATTERN): in the HTML part by scrub_urls,
  which runs before Premailer (frappe/email/email_body.py get_formatted_html), and in the plain-text part on
  Premailer's output, after it has decoded the entities. embed="path" becomes an inline file read from disk
  (email_body.py EMBED_PATTERN), on Premailer's output. A zero-width space after "embed", "href", "src" and
  "url", in any case, stops all three: it is not whitespace to Python's regex. It goes only into text, never
  into the tags of a Markup fragment, whose own links must keep working.
"""

import functools
import os
import re
import struct
from dataclasses import dataclass

import frappe
import jinja2
from markupsafe import Markup, escape

from growthx_core import brands

TONES = ("success", "info", "attention", "danger", "neutral")
SUPPORT = object()  # reply_to sentinel: the brand's support inbox

# Colours (spec 5.1); six-digit hex only, as Premailer rejects eight-digit hex. layout.html has the fixed ones.
TEAL = "#1e7792"
DARK_TEAL = "#17667f"
ORANGE = "#f89a23"
INFO_TINT = "#e4f1f5"
ATTENTION_TINT = "#fff3e2"

# tone -> the status label's text and background; the details box's tint, 4 px left bar and border
_TONE_STYLES = {
	"success": {
		"text": "#1f8f5f",
		"background": "#e3f4ec",
		"tint": INFO_TINT,
		"bar": DARK_TEAL,
		"border": INFO_TINT,
	},
	"info": {"text": TEAL, "background": INFO_TINT, "tint": INFO_TINT, "bar": DARK_TEAL, "border": INFO_TINT},
	"attention": {
		"text": ORANGE,
		"background": ATTENTION_TINT,
		"tint": ATTENTION_TINT,
		"bar": ORANGE,
		"border": ATTENTION_TINT,
	},
	"danger": {
		"text": "#ffffff",
		"background": "#d64527",
		"tint": ATTENTION_TINT,
		"bar": ORANGE,
		"border": ORANGE,
	},
	"neutral": {
		"text": "#3f4a4f",
		"background": "#eceff0",
		"tint": INFO_TINT,
		"bar": DARK_TEAL,
		"border": INFO_TINT,
	},
}

# The images, in growthx_core/public/images/email (unique names: Frappe matches an inline image by file name).
BANNER = "gx-email-banner.jpg"  # cropped from mockup 1, 1116 x 244; the same for both brands
BANNER_SIZE = (600, 131)  # shown at
LOGO_HEIGHT = 36  # px; each logo file is about twice that
_LOGOS = {  # brand -> (colour logo for the header, white logo for the footer)
	"growthx": ("gx-email-logo-growthx.png", "gx-email-logo-growthx-white.png"),
	"tbo": ("gx-email-logo-tbo.png", "gx-email-logo-tbo-white.png"),
}
# The footer's social icon buttons (Arun, 16 Dec: icon buttons, Team Back Office's links only): the network's
# Simple Icons glyph (CC0) in white on a body-text (#07202b) circle, 64 x 64 files shown at SOCIAL_ICON_SIZE.
SOCIAL_ICONS = {  # GX Brand field (brands.SOCIAL_LINKS) -> image
	"facebook_url": "gx-email-social-facebook.png",
	"instagram_url": "gx-email-social-instagram.png",
	"linkedin_url": "gx-email-social-linkedin.png",
}
SOCIAL_ICON_SIZE = 32  # px


@dataclass(frozen=True)
class Item:
	name: str
	qty: int
	price: str  # already formatted, e.g. "₹ 1,499.00"
	total: str


@dataclass(frozen=True)
class Button:
	label: str
	url: str
	pay: bool = False  # orange when it leads to paying, dark teal otherwise


@dataclass(frozen=True)
class Email:
	subject: str
	label: str
	tone: str  # one of TONES
	title: str
	greeting_name: str | None = None  # None: no greeting line
	intro: tuple[str | Markup, ...] = ()
	details_heading: str | None = None
	details: tuple[tuple[str, str | Markup | None], ...] = ()  # a None value drops the row
	code: str | None = None  # shown large inside the details box
	items: tuple[Item, ...] = ()  # empty: no items table
	total: tuple[str, str] | None = None  # ("Total due", "₹ 1,499.00 incl. GST")
	button: Button | None = None
	closing: tuple[str | Markup, ...] = ()
	# rows between the items and the total, e.g. (("Commission", "₹ 4,500.00"), ("Less TDS (2%)", "₹ 90.00"))
	summary_rows: tuple[tuple[str, str], ...] = ()


ZWSP = "\u200b"  # zero-width space: invisible, and not whitespace to Python's regex
_TAG = re.compile(r"(<[^>]*>)")  # the tags of a Markup fragment (in text, < and > are escaped)
_FRAPPE_REWRITES = re.compile(r"(embed|href|src)(?=\s*=)|(url)(?=\s*\()", re.IGNORECASE)


def _finalize(value) -> Markup:
	"""Every {{ value }} in layout.html (see the module docstring)."""
	if value is None:
		raise ValueError("None in an email; leave the part out instead")
	text = str(escape(value))
	text = text.replace("{", "&#123;").replace("}", "&#125;").replace(".__", "&#46;__")
	parts = _TAG.split(text)  # text, tag, text, ...: only the text parts change
	parts[::2] = [_FRAPPE_REWRITES.sub(lambda found: found.group() + ZWSP, part) for part in parts[::2]]
	return Markup("".join(parts))


_ENV = jinja2.Environment(
	loader=jinja2.FileSystemLoader(os.path.dirname(os.path.abspath(__file__))),
	autoescape=True,
	undefined=jinja2.StrictUndefined,
	finalize=_finalize,
	trim_blocks=True,
	lstrip_blocks=True,
)


def _image_names(brand: str) -> tuple[str, str, str]:
	"""Header logo, banner, footer logo."""
	logo, white = _LOGOS[brand]
	return logo, BANNER, white


@functools.cache
def _image(name: str) -> bytes:
	with open(frappe.get_app_path("growthx_core", "public", "images", "email", name), "rb") as f:
		return f.read()


def _logo(name: str) -> dict:
	"""A logo's file name and display size: LOGO_HEIGHT high, as wide as the PNG's own proportions give."""
	width, height = struct.unpack(">II", _image(name)[16:24])  # the PNG IHDR chunk
	return {"name": name, "width": round(width * LOGO_HEIGHT / height), "height": LOGO_HEIGHT}


def _social(values) -> list[dict]:
	"""The brand's social icon buttons, one for each link that is set, in brands.SOCIAL_LINKS order: image,
	alt text (the network's name, shown with images off) and link. None for GrowthX, which has no links."""
	return [
		{"name": SOCIAL_ICONS[field], "alt": text, "href": values[field]}
		for field, text in brands.SOCIAL_LINKS
		if values[field]
	]


def images(brand: str) -> list[dict]:
	"""The brand's images, as frappe.sendmail's inline_images; layout.html names each in <img embed>: the header
	logo, the banner, the footer logo, and a social icon for each social link the brand has (none for GrowthX)."""
	brand = brands.normalize(brand)
	names = [*_image_names(brand), *(icon["name"] for icon in _social(brands.settings(brand)))]
	return [{"filename": name, "filecontent": _image(name)} for name in names]


def render(brand: str, email: Email) -> str:
	"""The complete HTML of `email` in the brand's layout."""
	if email.tone not in TONES:
		raise ValueError(f"Unknown tone {email.tone!r}: use one of {', '.join(TONES)}")
	brand = brands.normalize(brand)
	values = brands.settings(brand)
	logo, banner, logo_white = _image_names(brand)
	privacy_url = values.privacy_url or (f"{values.web_url}/privacy" if brand == "growthx" else None)
	footer_links = [("Privacy policy", privacy_url)] if privacy_url else []
	if values.support_email:
		footer_links.append(("Contact us", f"mailto:{values.support_email}"))
	return _ENV.get_template("layout.html").render(
		email=email,
		tone=_TONE_STYLES[email.tone],
		details=[
			(label, value) for label, value in email.details if value is not None and str(value).strip()
		],
		# Qty and Price only when they say something (spec 11): our plans are one line at quantity 1, and four
		# columns leave the item a word per line on a phone.
		qty_price=any(item.qty != 1 or item.price != item.total for item in email.items),
		button_colour=(ORANGE if email.button.pay else DARK_TEAL) if email.button else None,
		display_name=values.display_name,
		web_url=values.web_url,
		company_url=values.company_url,
		company_label=values.company_url.removeprefix("https://").removeprefix("http://").rstrip("/"),
		footer_links=footer_links,
		social=_social(values),  # the icons images() carries
		social_size=SOCIAL_ICON_SIZE,
		email_footer=values.email_footer,
		logo=_logo(logo),
		logo_white=_logo(logo_white),
		banner={"name": banner, "width": BANNER_SIZE[0], "height": BANNER_SIZE[1]},
	)


def send(
	brand: str,
	email: Email,
	recipients: list[str],
	*,
	reply_to=SUPPORT,
	cc: list[str] | None = None,
	attachments: list | None = None,
	now: bool = False,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
) -> None:
	"""Send `email` in the brand's layout. The sender is the brand's (brands.sender: Team Back Office for tbo; for
	growthx none, so the default outgoing Email Account). reply_to: SUPPORT, the default, is the brand's support
	inbox; None sets none (Frappe then uses the From address, as for any email without one); else an address."""
	brand = brands.normalize(brand)
	values = brands.settings(brand)
	kwargs = {}
	if values.sender:  # brands.sender(brand)
		kwargs["sender"] = values.sender
	if reply_to is SUPPORT:
		reply_to = values.support_email
	if reply_to:
		kwargs["reply_to"] = reply_to
	frappe.sendmail(
		recipients=recipients,
		subject=email.subject,
		message=render(brand, email),
		raw_html=True,
		add_css=False,
		inline_images=images(brand),
		cc=cc,
		attachments=attachments,
		now=now,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
		**kwargs,
	)
