"""Core's account, partner and team emails, in the copy deck's words (docs/superpowers/plans/2026-12-15-email-copy.md):
the sign-up code, the password reset, the site-ready welcome, the partner approval and payout, and the staff
invite. One builder per catalogue id returns the layout.Email; the senders (signup_codes.py, api/v1/auth.py,
provisioning/runner.py, api/v1/admin.py, partners/commissions.py) gather the values and send it with
layout.send, so replies go to the brand's support inbox.

Only the password reset reaches a Team Back Office customer (copy deck F-SCOPE). The others are sent as growthx:
the sign-up code, staff and partner emails always; the site-ready email in the account's brand, which is
growthx for every account the provisioning job makes a site for (a site it provisions is never ERPNext
Direct). Their gallery samples are GrowthX only.

A builder takes the email's own values, already written as the deck writes them (formats.day, fmt_money and the
labels below). Customer text goes in as plain str: the layout escapes it. The links inside a paragraph are
Markup fragments holding only links Core made, with customer text only in their text, never in a tag.
"""

from datetime import datetime

from frappe.utils import flt
from markupsafe import Markup

from growthx_core import brands
from growthx_core.api.v1._core import web_url
from growthx_core.emails.billing import _help, _link
from growthx_core.emails.gallery import sample
from growthx_core.emails.layout import Button, Email, Item

# Copy deck 1.5: the labels the senders write their stored values with
_PROVIDERS = {"google": "Google", "microsoft": "Microsoft", "github": "GitHub", "apple": "Apple"}
_ROLES = {"admin": "Admin", "content_editor": "Content editor"}
_PAYOUT_METHODS = {"bank_transfer": "Bank transfer", "upi": "UPI", "other": "Other"}
_COMMISSION_KINDS = {"first_month": "first month", "recurring": "recurring"}


def role_label(role: str) -> str:
	"""{role}: admin -> Admin, content_editor -> Content editor (the brand isn't repeated)."""
	return _ROLES[role]


def payout_period_label(period: str) -> str:
	"""{payout_period}: GX Payout period, stored as 2026-11, written Nov 2026."""
	return f"{datetime.strptime(period, '%Y-%m'):%b %Y}"


def payout_method_label(method: str) -> str:
	"""{payout_method}: Bank transfer, UPI, Other."""
	return _PAYOUT_METHODS[method]


def commission_kind_label(kind: str) -> str:
	"""{commission_kind}: first month, recurring."""
	return _COMMISSION_KINDS[kind]


def tds_rate_label(rate) -> str:
	"""{tds_rate}: GX Payout tds_rate with %, no trailing zeros: 2%, 2.5%."""
	return f"{flt(rate):g}%"


# ---------------------------------------------------------------- sign-up and sign-in


def core_signup_code(brand: str, *, code: str) -> Email:
	"""core-signup-code: the 6-digit code that confirms the address at sign-up. Core knows only the address, so
	"Hello," has no name (written as the first intro line, in the greeting's place). The code lasts
	signup_codes.CODE_TTL."""
	from growthx_core.signup_codes import CODE_TTL  # signup_codes sends this email

	return Email(
		subject="Your GrowthX verification code",
		label="VERIFICATION CODE",
		tone="info",
		title="Your verification code",
		intro=("Hello,", "Enter this code on the GrowthX sign-up page to confirm your email address."),
		details_heading="Your code",
		code=code,
		closing=(
			f"The code expires in {CODE_TTL // 60} minutes. If you didn't ask for it, you can ignore this email.",
		),
	)


def core_password_reset(
	brand: str, *, name: str | None, email: str, reset_link: str, link_lifetime: str
) -> Email:
	"""core-password-reset: Forgot password, for any user with a GrowthX role, in the user's brand. A tbo
	customer's password is their Team Back Office portal password: their ERPNext site has its own sign-in.
	link_lifetime: formats.link_lifetime(), the lifetime auth.reset_password enforces."""
	company = brands.settings(brand).display_name
	portal = brands.normalize(brand) == "tbo"
	password = f"{company} portal password" if portal else f"{company} password"
	only = (
		f" This password is only for the {company} portal: your ERPNext site has its own sign-in."
		if portal
		else ""
	)
	return Email(
		subject=f"Reset your {password}",
		label="PASSWORD RESET",
		tone="info",
		title="Reset your password",
		greeting_name=name,
		intro=(f"We received a request to reset your {password}.",),
		details_heading="Your account",
		details=(("Email", email),),
		button=Button("Reset password", reset_link),
		closing=(
			f"The link works once and expires in {link_lifetime}.{only} If you didn't ask for this, you can"
			" ignore this email: your password stays as it is.",
		),
	)


def core_site_ready(
	brand: str,
	*,
	name: str | None,
	site: str,
	site_url: str | None,
	login_email: str,
	provider: str | None,
	has_password: bool,
	theme: bool = True,
) -> Email:
	"""core-site-ready: the welcome when provisioning finishes. site: the bare address (else the display name);
	site_url: the full address, None when the site has none. provider: the first of accounts.social_providers
	(google, microsoft, github, apple), None for none; has_password: accounts.has_password. theme: the product
	installs growthx_theme (Open my app signs in); without it the customer signs in on the site itself with
	Login with Email Link, which needs the site's address."""
	forgot = _link("Forgot password", web_url("/forgot-password", brand))
	if theme:
		label = _PROVIDERS[provider] if provider else None
		if label and has_password:
			signin, after = f"Continue with {label}, or your email and password", ()
		elif label:
			signin = f"Continue with {label}"
			after = (
				Markup("You can also set a password: use {} and we'll email you a link.").format(forgot),
			)
		else:
			signin = "Your email and password"
			after = (Markup("Forgot your password? Reset it with {}.").format(forgot),)
		button = Button("Open my app", web_url("/customer", brand))
		closing = (
			"To open your site, sign in to GrowthX and press Open my app on your dashboard. It signs you in to"
			" your site, so there's no separate password for it.",
			*after,
		)
	else:
		site_login_url = f"{site_url.rstrip('/')}/login"
		signin = "Login with Email Link on your site"
		button = Button("Open my app", site_login_url)
		closing = (
			Markup(
				"To open your site, go to {}, enter {} and press Login with Email Link. Then open the link we"
				" email you. There's no password to remember."
			).format(_link(f"{site}/login", site_login_url), login_email),
			Markup("Your subscription and invoices are in your {}.").format(
				_link("GrowthX dashboard", web_url("/login", brand))
			),
		)
	return Email(
		subject="Welcome to GrowthX: your site is ready",
		label="SITE READY",
		tone="success",
		title="Your site is ready",
		greeting_name=name,
		intro=(f"Welcome to GrowthX. Your site {site} is ready.",),
		details_heading="Your site",
		details=(
			("Site", _link(site, site_url) if site_url else site),
			("Sign-in email", login_email),
			("How you sign in", signin),
		),
		button=button,
		closing=closing,
	)


# ---------------------------------------------------------------- partners and the team


def partner_approved(brand: str, *, name: str | None, referral_code: str, email: str) -> Email:
	"""partner-approved: an admin approved the partner (not sent on suspend or reactivate)."""
	return Email(
		subject="Your GrowthX partner account is approved",
		label="APPROVED",
		tone="success",
		title="Your partner account is approved",
		greeting_name=name,
		intro=("Your GrowthX partner account is approved.",),
		details_heading="Your partner account",
		details=(("Referral code", referral_code), ("Sign-in email", email)),
		button=Button("Open partner dashboard", web_url("/partner", brand)),
		closing=(
			"Sign in to your partner dashboard to find your referral link and see the customers you refer.",
		),
	)


def partner_payout_sent(
	brand: str,
	*,
	name: str | None,
	payout_period: str,
	paid_on: str,
	payout_method: str,
	reference: str,
	commissions: tuple[tuple[str, str, str], ...],
	gross: str,
	tds_rate: str,
	tds: str,
	net: str,
) -> Email:
	"""partner-payout-sent: an admin marked the payout paid. commissions: ({customer}, {commission_kind},
	{commission}) for each commission in the payout; then Commission ({gross}), Less TDS ({tds_rate}: {tds})
	and the total, Paid to you ({net})."""
	return Email(
		subject=f"Your GrowthX payout for {payout_period} has been sent",
		label="PAYOUT SENT",
		tone="success",
		title="Your payout has been sent",
		greeting_name=name,
		intro=(f"We've paid {net} to you for {payout_period}.",),
		details_heading="Payout details",
		details=(
			("Period", payout_period),
			("Paid on", paid_on),
			("Method", payout_method),
			("Reference", reference),
		),
		items=tuple(
			Item(f"{customer} ({kind})", 1, amount, amount) for customer, kind, amount in commissions
		),
		summary_rows=(("Commission", gross), (f"Less TDS ({tds_rate})", tds)),
		total=("Paid to you", net),
		button=Button("View payouts", web_url("/partner/payouts", brand)),
		closing=(_help(brand),),
	)


def staff_invite(
	brand: str, *, name: str | None, role: str, email: str, password_link: str, link_lifetime: str
) -> Email:
	"""staff-invite: a new team member, with a single-use set-password link. role: role_label's."""
	login_url = web_url("/login", brand)
	return Email(
		subject="You're invited to the GrowthX team",
		label="INVITATION",
		tone="info",
		title="You're invited to the team",
		greeting_name=name,
		intro=("You've been added to the GrowthX team.",),
		details_heading="Your access",
		details=(("Role", role), ("Sign-in email", email)),
		button=Button("Set your password", password_link),
		closing=(
			Markup(
				"Set your password with the button below, then sign in at {}. The link works once and expires in"
				" {}. If it has expired, use Forgot password on the sign-in page."
			).format(_link(login_url, login_url), link_lifetime),
		),
	)


# ---------------------------------------------------------------- gallery samples (the copy deck's values)

_NAME = "Priya Nair"
_EMAIL = "priya@nairtextiles.in"
_SITE = "nairtextiles.tbogrowthx.com"
_KEY = "9c2f4e1a7b3d5f60"  # a sample set-password key


@sample("core-signup-code", growthx_only=True)
def _core_signup_code(brand: str) -> Email:
	return core_signup_code(brand, code="482913")


def _reset(brand: str, link_lifetime: str) -> Email:
	return core_password_reset(
		brand,
		name=_NAME,
		email=_EMAIL,
		reset_link=web_url(f"/reset-password?key={_KEY}", brand),
		link_lifetime=link_lifetime,
	)


@sample("core-password-reset")
def _core_password_reset(brand: str) -> Email:
	return _reset(brand, "24 hours")


@sample("core-password-reset-20-minutes")
def _core_password_reset_20_minutes(brand: str) -> Email:
	return _reset(brand, "20 minutes")  # Frappe's default reset_password_link_expiry_duration


def _site_ready(brand: str, **signin) -> Email:
	return core_site_ready(
		brand, name=_NAME, site=_SITE, site_url=f"https://{_SITE}", login_email=_EMAIL, **signin
	)


@sample("core-site-ready", growthx_only=True)
def _core_site_ready(brand: str) -> Email:
	return _site_ready(brand, provider="google", has_password=False)


@sample("core-site-ready-no-provider", growthx_only=True)
def _core_site_ready_no_provider(brand: str) -> Email:
	return _site_ready(brand, provider=None, has_password=True)


@sample("core-site-ready-github-password", growthx_only=True)
def _core_site_ready_github_password(brand: str) -> Email:
	return _site_ready(brand, provider="github", has_password=True)


@sample("core-site-ready-no-theme", growthx_only=True)
def _core_site_ready_no_theme(brand: str) -> Email:
	return _site_ready(brand, provider="google", has_password=False, theme=False)


@sample("partner-approved", growthx_only=True)
def _partner_approved(brand: str) -> Email:
	return partner_approved(
		brand, name="Meera Pillai", referral_code="MEERA25", email="meera@pillaiconsulting.in"
	)


@sample("partner-payout-sent", growthx_only=True)
def _partner_payout_sent(brand: str) -> Email:
	return partner_payout_sent(
		brand,
		name="Meera Pillai",
		payout_period="Nov 2026",
		paid_on="10 Dec 2026",
		payout_method="Bank transfer",
		reference="UTIB0001234567",
		commissions=(
			("Nair Textiles Pvt Ltd", "first month", "₹ 3,000.00"),
			("Kochi Spices LLP", "recurring", "₹ 1,500.00"),
		),
		gross="₹ 4,500.00",
		tds_rate="2%",
		tds="₹ 90.00",
		net="₹ 4,410.00",
	)


def _staff_invite(brand: str, role: str) -> Email:
	return staff_invite(
		brand,
		name="Arjun Das",
		role=role_label(role),
		email="arjun@tbogrowthx.com",
		password_link=web_url(f"/reset-password?key={_KEY}", brand),
		link_lifetime="24 hours",
	)


@sample("staff-invite", growthx_only=True)
def _staff_invite_admin(brand: str) -> Email:
	return _staff_invite(brand, "admin")


@sample("staff-invite-content-editor", growthx_only=True)
def _staff_invite_content_editor(brand: str) -> Email:
	return _staff_invite(brand, "content_editor")
