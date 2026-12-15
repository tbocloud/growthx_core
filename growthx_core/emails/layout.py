"""One branded layout for every email Core sends (email redesign spec, section 5).

An email is an `Email`: its words and figures. `render` puts it into layout.html with the brand's logo, links and
footer (brands.settings); `send` sends that as the whole message (Frappe's raw_html: no Frappe frame, no Email
Account footer), with the three images carried inside it as inline parts referenced by cid:, whether the email
is sent at once or queued.

Every value is HTML-escaped. A `Markup` value is a trusted fragment built with Markup("...{}...").format(value),
which escapes the value. Then, for every value, Markup included, three things that Frappe would otherwise act on
are broken up: braces become &#123; and &#125; (Frappe runs a raw_html message through Jinja), ".__" becomes
"&#46;__" (Frappe refuses such a template), and "embed=" gets a zero-width space (after Premailer has decoded
the entities, Frappe turns every embed="path" in the message into an inline file read from disk). So customer
text, such as a ticket subject or a company name, is only ever shown.
"""

import functools
import os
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


def _finalize(value) -> Markup:
	"""Every {{ value }} in layout.html (see the module docstring)."""
	if value is None:
		raise ValueError("None in an email; leave the part out instead")
	text = str(escape(value))
	text = text.replace("{", "&#123;").replace("}", "&#125;").replace(".__", "&#46;__")
	return Markup(text.replace("embed=", "embed​="))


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


def images(brand: str) -> list[dict]:
	"""The brand's three images, as frappe.sendmail's inline_images; layout.html names each in <img embed>."""
	return [{"filename": name, "filecontent": _image(name)} for name in _image_names(brands.normalize(brand))]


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
