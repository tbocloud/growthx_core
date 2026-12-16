"""Core's billing emails, in the copy deck's words (docs/superpowers/plans/2026-12-15-email-copy.md): the Direct
invite, the payment link, the renewal emails and the PayU receipt. One builder per catalogue id returns the
layout.Email; the senders (direct.py, billing/renewal_emails.py) gather the values and send it. The receipt is
sent by frappe_payu: billing/payu_brand.py gathers its values and hands the rendered email to frappe_payu
through the payu_confirmation_overrides hook.

A builder takes the email's own values, already written as the deck writes them: the customer's name, the
site, the plan, the price (payments.plan_price), the invoice line, dates (formats.day), a set-password link.
What belongs to the brand comes from the brand, as in the layout: the product and company names and the
support inbox (brands.settings, so a desk edit of the GX Brand shows in the next email) and the links on the
brand's website (web_url). `online` (copy deck F-ONLINE): GX Billing Settings online_payments is on and the
plan is payable online; without it no email offers paying (spec 6.2): the pay button becomes Open billing page
and the pay line S-PAY-OFF, with no promise of a later email.

Customer text goes in as plain str: the layout escapes it. The links inside a paragraph (S-PW-NEW,
S-PW-RECENT, the invite's Forgot password) are Markup fragments holding only links Core made, never customer
text. Frappe's plain-text part keeps their words but not their addresses (accepted, 15 Dec: "Forgot password"
on the website gets a new link).
"""

from markupsafe import Markup

from growthx_core import brands
from growthx_core.api.v1._core import web_url
from growthx_core.emails import layout
from growthx_core.emails.gallery import sample
from growthx_core.emails.layout import Button, Email, Item

# Shared lines (copy deck section 3)
PAY_ON = "Open your billing page with the button below, sign in and pay securely on PayU by card, UPI or net banking."
PAY_ON_PLAN = (
	"Open your billing page with the button below, sign in, choose a plan and pay securely on PayU by card, UPI"
	" or net banking."
)

# {billing} and {period} from GX Plan billing_interval (copy deck 1.3)
_BILLING = {"month": "billed monthly", "year": "billed yearly", "one_time": "one-time payment"}
_PERIOD = {"month": "1 month", "year": "1 year", "one_time": "one-time payment"}


def billing_label(interval: str) -> str:
	"""{billing}: billed monthly, billed yearly, one-time payment."""
	return _BILLING[interval]


def item_label(description: str, interval: str) -> str:
	"""{item}: the invoice line's description, then the period: "Billax, Starter plan (1 month)"."""
	return f"{description} ({_PERIOD[interval]})"


def in_days(n: int) -> str:
	"""{n_days}: 1 day, 3 days."""
	return "1 day" if n == 1 else f"{n} days"


def _product(brand: str) -> str:
	"""{product}: GrowthX, or the brand's product name (TBO Cloud)."""
	return brands.settings(brand).product_name


def _pay_off(brand: str) -> str:
	"""S-PAY-OFF"""
	return f"Online payment isn't open yet. If you have any questions, write to {brands.settings(brand).support_email}."


def _help(brand: str) -> str:
	"""S-HELP"""
	return f"If anything here looks wrong, write to {brands.settings(brand).support_email}."


def _link(text: str, url: str) -> Markup:
	"""A link inside a paragraph (the deck's [text](url)), in the colour of the layout's links."""
	return Markup('<a href="{}" target="_blank" style="color:{};text-decoration:underline;">{}</a>').format(
		url, layout.TEAL, text
	)


def _password_new(password_link: str, link_lifetime: str) -> Markup:
	"""S-PW-NEW"""
	return Markup(
		"You haven't set a password yet: {} first, so you can sign in. The link works once and expires in {}."
	).format(_link("set your password", password_link), link_lifetime)


def _password_recent(brand: str) -> Markup:
	"""S-PW-RECENT"""
	return Markup(
		"You haven't set a password yet. Use the link in our earlier email, or if it has expired, get a new one"
		" with {}."
	).format(_link("Forgot password", web_url("/forgot-password", brand)))


def _pay(brand: str, label: str, online: bool, *, trial: bool = False) -> tuple[Button, str]:
	"""The button and the pay line of an email that asks for payment: `label` (orange) and S-PAY-ON (S-PAY-ON-PLAN
	for a trial) while online payment is on; otherwise Open billing page (teal) and S-PAY-OFF (spec 6.2)."""
	url = web_url("/customer/billing", brand)
	if online:
		return Button(label, url, pay=True), PAY_ON_PLAN if trial else PAY_ON
	return Button("Open billing page", url), _pay_off(brand)


def _money(
	brand: str,
	*,
	subject: str,
	label: str,
	title: str,
	name: str | None,
	intro: tuple,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str | None,
	rows: tuple = (),
	pay: str,
	online: bool,
	tone: str = "attention",
	before_pay: tuple = (),
) -> Email:
	"""An email that asks for a plan's payment: the Payment details box (Site, Plan, Amount, Due date and
	`rows`), the plan's line and total, the pay button and line (`before_pay` first)."""
	button, pay_line = _pay(brand, pay, online)
	return Email(
		subject=subject,
		label=label,
		tone=tone,
		title=title,
		greeting_name=name,
		intro=intro,
		details_heading="Payment details",
		details=(
			("Site", site),
			("Plan", f"{plan_name}, {billing}"),
			("Amount", price),
			("Due date", due_date),
			*rows,
		),
		items=(Item(item, 1, price, price),),
		total=("Total due", price),
		button=button,
		closing=(*before_pay, pay_line),
	)


def _trial(
	brand: str,
	*,
	subject: str,
	label: str,
	title: str,
	name: str | None,
	intro: tuple,
	heading: str,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	due_date: str,
	rows: tuple,
	online: bool,
	tone: str = "attention",
) -> Email:
	"""A trial email: the trial's details (Site, Trial plan, Price, Last trial day and `rows`), Choose a plan."""
	button, pay_line = _pay(brand, "Choose a plan", online, trial=True)
	return Email(
		subject=subject,
		label=label,
		tone=tone,
		title=title,
		greeting_name=name,
		intro=intro,
		details_heading=heading,
		details=(
			("Site", site),
			("Trial plan", f"{plan_name}, {billing}"),
			("Price", price),
			("Last trial day", due_date),
			*rows,
		),
		button=button,
		closing=(pay_line,),
	)


# ---------------------------------------------------------------- ERPNext Direct


def core_direct_invite(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	email: str,
	password_link: str,
	link_lifetime: str,
	starts_later: bool = False,
	paid_offline: bool = False,
	period_end: str | None = None,
	online: bool,
) -> Email:
	"""core-direct-invite: a Direct site added for a customer with no password. starts_later: billing starts
	on `due_date`, after today. paid_offline: the admin recorded the payment (period_end None: a lifetime
	plan); nothing to pay, whatever `online` says."""
	portal = brands.normalize(brand) == "tbo"
	password = "your Team Back Office portal password" if portal else "your password"
	tail = " This password is only for the Team Back Office portal: your ERPNext site keeps its own sign-in."
	after = Markup("The link works once and expires in {}. After that, use {} to get a new one.{}").format(
		link_lifetime, _link("Forgot password", web_url("/forgot-password", brand)), tail if portal else ""
	)
	billed = f"Your ERPNext site {site} is now billed through {brands.settings(brand).display_name}."
	if paid_offline:
		return Email(
			subject="Set your Team Back Office portal password"
			if portal
			else "Set your GrowthX password for your ERPNext site",
			label="PAID",
			tone="success",
			title="Your payment is recorded",
			greeting_name=name,
			intro=(
				billed,
				"We've recorded your payment, so there's nothing to pay now. "
				+ (f"Your plan runs until {period_end}." if period_end else "Your plan is paid for life."),
			),
			details_heading="Payment details",
			details=(
				("Site", site),
				("Plan", f"{plan_name}, {billing}"),
				("Paid until", period_end),
				("Sign-in email", email),
			),
			button=Button("Set password", password_link),
			closing=(f"Set {password} with the button below, so you can sign in with {email}.", after),
		)
	if online:
		title = "Your ERPNext site is ready for payment"
		button = Button("Set password and pay", password_link, pay=True)
		first = (
			f"First set {password} with the button below. Then sign in with {email} and pay on your billing page,"
			" securely on PayU by card, UPI or net banking."
		)
	else:
		# Not Open billing page (spec 6.2): without a password the customer can't sign in to see it.
		title = "Your ERPNext site is awaiting payment"
		button = Button("Set password", password_link)
		first = (
			f"First set {password} with the button below, so you can sign in with {email}. {_pay_off(brand)}"
		)
	return Email(
		subject="Pay for your ERPNext site" if portal else "Pay for your ERPNext site on GrowthX",
		label="PENDING PAYMENT",
		tone="attention",
		title=title,
		greeting_name=name,
		intro=(
			billed,
			# with online payment off there is nothing to pay early with (controller ruling, 15 Dec)
			f"Your first payment of {price} is due on {due_date}."
			+ (" You can pay any time before then." if online else "")
			if starts_later
			else f"Your first payment of {price} is due today.",
		),
		details_heading="Payment details",
		details=(
			("Site", site),
			("Plan", f"{plan_name}, {billing}"),
			("Amount", price),
			("Due date", due_date),
			("Sign-in email", email),
		),
		items=(Item(item, 1, price, price),),
		total=("Total due", price),
		button=button,
		closing=(first, after),
	)


def core_payment_link(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str | None = None,
	password_link: str | None = None,
	link_lifetime: str | None = None,
	online: bool,
) -> Email:
	"""core-payment-link: the admin's Send payment link. due_date: day 0 of the renewal timeline, if it has one.
	password_link: a new set-password link, for a customer with no password (S-PW-NEW)."""
	product = _product(brand)
	return _money(
		brand,
		subject=f"Your {product} payment for {site}",
		label="PENDING PAYMENT",
		title="Your plan is ready for payment" if online else "Your plan is awaiting payment",
		name=name,
		intro=(f"Here are the payment details for your {product} plan for {site}.",),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		pay="Pay now",
		online=online,
		before_pay=(_password_new(password_link, link_lifetime),) if password_link else (),
	)


# ---------------------------------------------------------------- renewals


def renewal_paid_reminder(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	n: int,
	first_payment: bool = False,
	online: bool,
) -> Email:
	"""renewal-paid-reminder: `n` days before day 0. first_payment: never paid (no current_period_end), so the
	first payment is due rather than the plan ending."""
	product, n_days = _product(brand), in_days(n)
	if first_payment:
		subject = f"Your {product} payment for {site} is due in {n_days}"
		label, title, pay = "PENDING PAYMENT", f"Your first payment is due on {due_date}", "Pay now"
		intro = (
			f"Your first payment for your {product} plan for {site} is due on {due_date}, in {n_days}. Please pay"
			" before then to keep your site running."
		)
	else:
		subject = f"Your {product} plan for {site} ends in {n_days}"
		label, title, pay = "RENEWAL DUE", f"Your plan ends on {due_date}", "Renew now"
		intro = (
			f"Your {product} plan for {site} ends on {due_date}, in {n_days}. Renew it before then to keep your site"
			" running."
		)
	return _money(
		brand,
		subject=subject,
		label=label,
		title=title,
		name=name,
		intro=(intro,),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		pay=pay,
		online=online,
	)


def renewal_paid_expired(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	suspend_date: str | None,
	online: bool,
) -> Email:
	"""renewal-paid-expired: day 0 of a plan paid before. suspend_date None: suspend_sites is off."""
	product = _product(brand)
	intro = f"Your {product} plan for {site} expired on {due_date}. " + (
		f"Renew it before {suspend_date} to keep your site. If it's still unpaid then, your site will be"
		" suspended. Your data stays safe."
		if suspend_date
		else "Please renew it to keep your site running."
	)
	return _money(
		brand,
		subject=f"Your {product} plan for {site} has expired",
		label="EXPIRED",
		title="Your plan has expired",
		name=name,
		intro=(intro,),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		rows=(("Suspension date", suspend_date),),
		pay="Pay now",
		online=online,
	)


def renewal_first_due(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	when_due: str,
	suspend_date: str | None,
	password_link: str | None = None,
	link_lifetime: str | None = None,
	password_recent: bool = False,
	online: bool,
) -> Email:
	"""renewal-first-due: day 0 of a never-paid subscription. when_due: "today" or "on 26 Dec 2026". No
	password: password_link, a new key (S-PW-NEW), or password_recent, a key issued within the link lifetime
	that still works (S-PW-RECENT)."""
	product = _product(brand)
	intro = f"Your first payment for your {product} plan for {site} is due {when_due}. " + (
		f"Please pay before {suspend_date} to keep your site running. If it's still unpaid then, your site will be"
		" suspended. Your data stays safe."
		if suspend_date
		else "Please pay to keep your site running."
	)
	if password_link:
		before_pay = (_password_new(password_link, link_lifetime),)
	else:
		before_pay = (_password_recent(brand),) if password_recent else ()
	return _money(
		brand,
		subject=f"Your {product} payment for {site} is due",
		label="PENDING PAYMENT",
		title="Your first payment is due",
		name=name,
		intro=(intro,),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		rows=(("Suspension date", suspend_date),),
		pay="Pay now",
		online=online,
		before_pay=before_pay,
	)


def _overdue(brand: str, site: str, due_date: str, first_payment: bool) -> str:
	"""The overdue emails' first paragraph: the plan expired, or the first payment was due."""
	product = _product(brand)
	if first_payment:
		return f"Your first payment for your {product} plan for {site} was due on {due_date}."
	return f"Your {product} plan for {site} expired on {due_date}."


def renewal_paid_warning(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	suspend_date: str,
	first_payment: bool = False,
	online: bool,
) -> Email:
	"""renewal-paid-warning: days 1 and 3 after day 0 (only while suspend_sites is on)."""
	return _money(
		brand,
		subject=f"Reminder: pay before {suspend_date} to keep {site} running",
		label="OVERDUE",
		title="Your payment is overdue",
		name=name,
		intro=(
			_overdue(brand, site, due_date, first_payment),
			f"Your site will be suspended on {suspend_date} unless you pay before then. Your data stays safe.",
		),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		rows=(("Suspension date", suspend_date),),
		pay="Pay overdue balance",
		online=online,
	)


def renewal_paid_final(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	suspend_date: str,
	first_payment: bool = False,
	online: bool,
) -> Email:
	"""renewal-paid-final: day 5, the final notice (only while suspend_sites is on)."""
	return _money(
		brand,
		subject=f"Final notice: {site} will be suspended on {suspend_date}",
		label="FINAL NOTICE",
		tone="danger",
		title=f"{site} will be suspended on {suspend_date}",
		name=name,
		intro=(
			_overdue(brand, site, due_date, first_payment),
			f"This is our final notice. Unless you pay before {suspend_date}, your site will be suspended on that"
			" day. Your data stays safe, and your site comes back when you pay.",
		),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		rows=(("Suspension date", suspend_date),),
		pay="Pay now",
		online=online,
	)


def renewal_suspended(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	item: str,
	due_date: str,
	today: str,
	first_payment: bool = False,
	online: bool,
) -> Email:
	"""renewal-suspended: sent on the day the site was suspended (`today`)."""
	product = _product(brand)
	if first_payment:
		first = f"Your first payment for your {product} plan for {site} was due on {due_date}"
	else:
		first = f"Your {product} plan for {site} expired on {due_date}"
	return _money(
		brand,
		subject=f"Your site {site} is suspended",
		label="SERVICE SUSPENDED",
		tone="danger",
		title="Your site has been suspended",
		name=name,
		intro=(
			f"{first} and hasn't been paid, so your site is now suspended.",
			"Your data is safe. Pay and your site comes back.",
		),
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		item=item,
		due_date=due_date,
		rows=(("Suspended on", today),),
		pay="Pay now to restore site",
		online=online,
	)


def renewal_reactivated(
	brand: str,
	*,
	name: str | None,
	site: str,
	site_url: str | None,
	plan_name: str | None,
	until: str | None,
	trial: bool = False,
) -> Email:
	"""renewal-reactivated (added 16 Dec, wording approved by Arun): the site is running again after a suspension,
	whatever brought it back. `until`: the day its current period (paid, extra days or trial) ends, None when
	there is none (the row is left out). trial: it came back into a GrowthX trial, whose end `until` is. The button
	opens the site itself (`site_url`; none without an address). Nothing to pay, so no pay line: S-HELP."""
	product = _product(brand)
	return Email(
		subject=f"Your site {site} is running again",
		label="ACTIVE",
		tone="success",  # the payment receipt's
		title="Your site is back",
		greeting_name=name,
		intro=(
			f"Your {product} {'trial' if trial else 'plan'} for {site} is active again, and your site is running."
			" Your data is just as you left it.",
		),
		details=(
			("Site", site),
			("Plan", plan_name),
			("Trial ends" if trial else "Active until", until),
		),
		button=Button("Open my site", site_url) if site_url else None,
		closing=(_help(brand),),
	)


def renewal_canceled(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	due_date: str,
	suspend_date: str | None,
) -> Email:
	"""renewal-canceled: day 0 of a plan cancelled at its period end. Nothing to pay (it can't be paid), so
	no pay line and no billing link (6.6 item 10)."""
	product = _product(brand)
	intro = [f"As you asked, your {product} plan for {site} ended on {due_date} and is now cancelled."]
	if suspend_date:
		intro.append(f"Your site is suspended from {suspend_date}. Your data stays safe.")
	return Email(
		subject=f"Your {product} plan for {site} is cancelled",
		label="CANCELLED",
		tone="neutral",
		title="Your plan is cancelled",
		greeting_name=name,
		intro=tuple(intro),
		details_heading="Plan details",
		details=(
			("Site", site),
			("Plan", f"{plan_name}, {billing}"),
			("Ended on", due_date),
			("Suspended from", suspend_date),
		),
		button=Button("Open dashboard", web_url("/customer", brand)),
		closing=(
			f"If you change your mind, write to {brands.settings(brand).support_email} and we'll help you start"
			" again.",
		),
	)


def renewal_trial_reminder(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	due_date: str,
	n: int,
	pause_date: str | None,
	online: bool,
) -> Email:
	"""renewal-trial-reminder: `n` days before the trial's last day (`due_date`); 0 on the last day, below 0
	when the job ran late. pause_date None: suspend_sites is off."""
	product, n_days = _product(brand), in_days(n)
	if n > 0:
		subject, label, title = (
			f"Your {product} trial ends in {n_days}",
			"TRIAL ENDING",
			f"Your trial ends in {n_days}",
		)
		first = f"The free trial for your site {site} ends on {due_date}, in {n_days}."
	elif n == 0:
		subject, label, title = f"Your {product} trial ends today", "TRIAL ENDING", "Your trial ends today"
		first = f"The free trial for your site {site} ends today."
	else:
		subject, label, title = f"Your {product} trial has ended", "TRIAL ENDED", "Your trial has ended"
		first = f"The free trial for your site {site} ended on {due_date}."
	second = "Choose a plan and pay to keep your site running."
	if pause_date:
		second += f" If you don't, your site is paused from {pause_date} until you do. Your data is kept while it's paused."
	return _trial(
		brand,
		subject=subject,
		label=label,
		title=title,
		name=name,
		intro=(first, second),
		heading="Trial details",
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		due_date=due_date,
		rows=(("Paused from", pause_date),),
		online=online,
	)


def renewal_trial_ended(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	due_date: str,
	today: str,
	online: bool,
) -> Email:
	"""renewal-trial-ended: sent on the day the trial's site is paused (`today`)."""
	product = _product(brand)
	return _trial(
		brand,
		subject=f"Your {product} trial has ended and {site} is paused",
		label="TRIAL ENDED",
		title=f"Your trial has ended and {site} is paused",
		name=name,
		intro=(
			f"The free trial for your site {site} ended on {due_date}, so your site is now paused.",
			"Your data is kept while it's paused. Choose a plan and pay to carry on where you left off.",
		),
		heading="Trial details",
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		due_date=due_date,
		rows=(("Paused on", today),),
		online=online,
	)


def renewal_trial_archive_warning(
	brand: str,
	*,
	name: str | None,
	site: str,
	plan_name: str,
	billing: str,
	price: str,
	due_date: str,
	archive_date: str,
	online: bool,
) -> Email:
	"""renewal-trial-archive-warning: a paused, never-paid trial site is deleted on `archive_date`."""
	return _trial(
		brand,
		subject=f"Your site {site} will be deleted on {archive_date}",
		label="DELETION SCHEDULED",
		tone="danger",
		title=f"{site} will be deleted on {archive_date}",
		name=name,
		intro=(
			f"Your site {site} is paused: its free trial ended on {due_date} without payment.",
			f"Unless you pay before {archive_date}, the site and its data will be deleted on that day.",
		),
		heading="Site details",
		site=site,
		plan_name=plan_name,
		billing=billing,
		price=price,
		due_date=due_date,
		rows=(("Deletion date", archive_date),),
		online=online,
	)


def renewal_trial_archived(brand: str, *, name: str | None, site: str, due_date: str, today: str) -> Email:
	"""renewal-trial-archived: the site was deleted (`today`). Nothing to pay, no button (6.6 item 10)."""
	verb = "using" if brands.normalize(brand) == "tbo" else "trying"  # tbo's "using" (Arun, 15 Dec 2026)
	return Email(
		subject=f"Your site {site} has been deleted",
		label="SITE DELETED",
		tone="neutral",
		title=f"{site} has been deleted",
		greeting_name=name,
		intro=(
			f"Your site {site} was paused when its free trial ended on {due_date} without payment. As we told you"
			f" before, it was deleted on {today}, with its data.",
		),
		details_heading="Site details",
		details=(("Site", site), ("Last trial day", due_date), ("Deleted on", today)),
		closing=(f"Thank you for {verb} {_product(brand)}. You're welcome back any time.",),
	)


# ---------------------------------------------------------------- PayU


def payu_payment_receipt(
	brand: str,
	*,
	name: str | None,
	amount: str,
	paid_at: str,
	invoice_name: str | None,
	attached: bool,
	payment_method: str | None = None,
	payu_reference: str | None = None,
	items: tuple[Item, ...] = (),
) -> Email:
	"""payu-payment-receipt: a completed PayU payment. amount: as frappe_payu writes it (fmt_money); paid_at:
	"2 Dec 2026, 3:40 pm IST"; attached: frappe_payu attaches the invoice (PayU Settings). payment_method and
	payu_reference: only when PayU reports them. items: the paid invoice's lines, each with the GST wording of
	{price} for that invoice."""
	intro = [f"We've received your payment of {amount}."]
	if invoice_name and attached:
		intro.append(f"Your invoice {invoice_name} is attached, marked as paid.")
	return Email(
		subject=f"Payment received: {amount}" + (f" ({invoice_name})" if invoice_name else ""),
		label="PAID",
		tone="success",
		title="Thank you for your payment",
		greeting_name=name,
		intro=tuple(intro),
		details_heading="Payment details",
		details=(
			("Amount", amount),
			("Date", paid_at),
			("Invoice", invoice_name),
			("Payment method", payment_method),
			("PayU reference", payu_reference),
			("Status", "Paid"),
		),
		items=tuple(items),
		total=("Total paid", amount),
		# where the invoice PDF is downloaded (copy deck, settled point 5), not the billing page
		button=Button("Download invoice", web_url("/customer/invoices", brand)),
		closing=(_help(brand),),
	)


# ---------------------------------------------------------------- gallery samples (the copy deck's values)

_NAME = "Priya Nair"
_WORST_NAME = (
	"Sree Lakshmi Narasimha Agro Exports & Cold Storage Pvt. Ltd."  # 60 characters, no person's name
)
_KEY = "9c2f4e1a7b3d5f60"  # a sample set-password key


def _realistic(brand: str) -> dict:
	"""The realistic sample: Priya Nair's site and plan, as the brand would bill it."""
	if brand == "growthx":
		site, plan, price, line = "nairtextiles.tbogrowthx.com", "Starter", "₹ 1,499.00 incl. GST", "Billax"
	else:
		site, plan, price, line = (
			"nairtextiles.tbo365.io",
			"Standard",
			"₹ 2,950.00 incl. GST",
			_product(brand),
		)
	return {
		"name": _NAME,
		"site": site,
		"plan_name": plan,
		"billing": billing_label("month"),
		"price": price,
		"item": item_label(f"{line}, {plan} plan", "month"),
	}


def _worst(brand: str, price: str) -> dict:
	"""The worst case: no person's name (the account's), the longest site, a long plan name, billed yearly."""
	plan = "Annual Enterprise with Priority Support"
	if brand == "growthx":
		site, line = "sreelakshmi-narasimha-agroexport.tbogrowthx.com", "Billax"
	else:
		site, line = "sree-lakshmi-narasimha-agro-exports-cold-storage.tbo365.io", _product(brand)
	return {
		"name": _WORST_NAME,
		"site": site,
		"plan_name": plan,
		"billing": billing_label("year"),
		"price": price,
		"item": item_label(f"{line}, {plan} plan", "year"),
	}


def _trial_sample(brand: str) -> dict:
	values = _realistic(brand)
	del values["item"]
	return {**values, "due_date": "18 Dec 2026"}


def _invite(brand: str, **variant) -> Email:
	"""core-direct-invite's sample: due today with online payment on, unless `variant` says otherwise."""
	line = "ERPNext Direct" if brand == "growthx" else _product(brand)
	return core_direct_invite(
		brand,
		name=_NAME,
		site="erp.nairtextiles.in",
		plan_name="Standard",
		billing=billing_label("month"),
		price="₹ 2,950.00 incl. GST",
		item=item_label(f"{line}, Standard plan", "month"),
		due_date="26 Dec 2026",
		email="priya@nairtextiles.in",
		password_link=web_url(f"/reset-password?key={_KEY}", brand),
		link_lifetime="24 hours",
		**{"online": True, **variant},
	)


@sample("core-direct-invite")
def _core_direct_invite(brand: str) -> Email:
	return _invite(brand)


@sample("core-direct-invite-paid-offline")
def _core_direct_invite_paid_offline(brand: str) -> Email:
	return _invite(brand, paid_offline=True, period_end="25 Jan 2027")


@sample("core-direct-invite-online-off")
def _core_direct_invite_online_off(brand: str) -> Email:
	return _invite(brand, online=False)


@sample("core-direct-invite-starts-later")
def _core_direct_invite_starts_later(brand: str) -> Email:
	return _invite(brand, starts_later=True)


@sample("core-payment-link")
def _core_payment_link(brand: str, *, online: bool = True) -> Email:
	return core_payment_link(brand, **_realistic(brand), due_date="26 Dec 2026", online=online)


@sample("core-payment-link-worst-case")
def _core_payment_link_worst(brand: str) -> Email:
	return core_payment_link(
		brand,
		**_worst(brand, "₹ 59,999.00 no GST (export of services)"),
		due_date="26 Dec 2026",
		password_link=web_url(f"/reset-password?key={_KEY}", brand),
		link_lifetime="20 minutes",
		online=True,
	)


@sample("renewal-paid-reminder")
def _renewal_paid_reminder(brand: str, *, online: bool = True) -> Email:
	return renewal_paid_reminder(brand, **_realistic(brand), due_date="26 Dec 2026", n=3, online=online)


@sample("renewal-paid-reminder-first-payment")
def _renewal_paid_reminder_first(brand: str, *, online: bool = True) -> Email:
	return renewal_paid_reminder(
		brand, **_realistic(brand), due_date="26 Dec 2026", n=7, first_payment=True, online=online
	)


@sample("renewal-paid-expired")
def _renewal_paid_expired(brand: str, *, online: bool = True) -> Email:
	return renewal_paid_expired(
		brand, **_realistic(brand), due_date="26 Dec 2026", suspend_date="2 Jan 2027", online=online
	)


@sample("renewal-first-due")
def _renewal_first_due(brand: str, *, online: bool = True) -> Email:
	return renewal_first_due(
		brand,
		**_realistic(brand),
		due_date="26 Dec 2026",
		when_due="today",
		suspend_date="2 Jan 2027",
		password_link=web_url(f"/reset-password?key={_KEY}", brand),
		link_lifetime="24 hours",
		online=online,
	)


@sample("renewal-paid-warning")
def _renewal_paid_warning(brand: str, *, online: bool = True) -> Email:
	return renewal_paid_warning(
		brand, **_realistic(brand), due_date="26 Dec 2026", suspend_date="2 Jan 2027", online=online
	)


@sample("renewal-paid-final")
def _renewal_paid_final(brand: str, *, online: bool = True) -> Email:
	return renewal_paid_final(
		brand, **_realistic(brand), due_date="26 Dec 2026", suspend_date="2 Jan 2027", online=online
	)


@sample("renewal-suspended")
def _renewal_suspended(brand: str, *, online: bool = True) -> Email:
	return renewal_suspended(
		brand, **_realistic(brand), due_date="26 Dec 2026", today="2 Jan 2027", online=online
	)


# The realistic money emails with online payment off (copy deck F-ONLINE): Open billing page and S-PAY-OFF; the
# payment link's title is its own.


@sample("core-payment-link-online-off")
def _core_payment_link_online_off(brand: str) -> Email:
	return _core_payment_link(brand, online=False)


@sample("renewal-paid-reminder-online-off")
def _renewal_paid_reminder_online_off(brand: str) -> Email:
	return _renewal_paid_reminder(brand, online=False)


@sample("renewal-paid-reminder-first-payment-online-off")
def _renewal_paid_reminder_first_online_off(brand: str) -> Email:
	return _renewal_paid_reminder_first(brand, online=False)


@sample("renewal-paid-expired-online-off")
def _renewal_paid_expired_online_off(brand: str) -> Email:
	return _renewal_paid_expired(brand, online=False)


@sample("renewal-first-due-online-off")
def _renewal_first_due_online_off(brand: str) -> Email:
	return _renewal_first_due(brand, online=False)


@sample("renewal-paid-warning-online-off")
def _renewal_paid_warning_online_off(brand: str) -> Email:
	return _renewal_paid_warning(brand, online=False)


@sample("renewal-paid-final-online-off")
def _renewal_paid_final_online_off(brand: str) -> Email:
	return _renewal_paid_final(brand, online=False)


@sample("renewal-suspended-online-off")
def _renewal_suspended_online_off(brand: str) -> Email:
	return _renewal_suspended(brand, online=False)


@sample("renewal-suspended-worst-case")
def _renewal_suspended_worst(brand: str) -> Email:
	return renewal_suspended(
		brand,
		**_worst(brand, "₹ 59,999.00 incl. GST"),
		due_date="26 Dec 2026",
		today="2 Jan 2027",
		first_payment=True,
		online=False,
	)


def _reactivated(brand: str, **variant) -> Email:
	"""renewal-reactivated's sample: suspended on 2 Jan 2027 (renewal-suspended's sample), paid on 4 Jan 2027 for
	a month."""
	values = _realistic(brand)
	return renewal_reactivated(
		brand,
		name=values["name"],
		site=values["site"],
		site_url=f"https://{values['site']}",
		plan_name=values["plan_name"],
		**{"until": "4 Feb 2027", **variant},
	)


@sample("renewal-reactivated")
def _renewal_reactivated(brand: str) -> Email:
	return _reactivated(brand)


@sample("renewal-reactivated-trial")
def _renewal_reactivated_trial(brand: str) -> Email:
	"""Reactivated by the admin while the trial hasn't ended (its last day, as in the trial samples)."""
	return _reactivated(brand, trial=True, until="18 Dec 2026")


@sample("renewal-canceled")
def _renewal_canceled(brand: str) -> Email:
	values = _realistic(brand)
	return renewal_canceled(
		brand,
		name=values["name"],
		site=values["site"],
		plan_name=values["plan_name"],
		billing=values["billing"],
		due_date="26 Dec 2026",
		suspend_date="26 Dec 2026",
	)


@sample("renewal-trial-reminder")
def _renewal_trial_reminder(brand: str) -> Email:
	return renewal_trial_reminder(brand, **_trial_sample(brand), n=3, pause_date="19 Dec 2026", online=True)


@sample("renewal-trial-reminder-today")
def _renewal_trial_reminder_today(brand: str) -> Email:
	return renewal_trial_reminder(brand, **_trial_sample(brand), n=0, pause_date="19 Dec 2026", online=True)


@sample("renewal-trial-reminder-ended")
def _renewal_trial_reminder_ended(brand: str) -> Email:
	return renewal_trial_reminder(brand, **_trial_sample(brand), n=-1, pause_date="19 Dec 2026", online=True)


@sample("renewal-trial-ended")
def _renewal_trial_ended(brand: str) -> Email:
	return renewal_trial_ended(brand, **_trial_sample(brand), today="19 Dec 2026", online=True)


@sample("renewal-trial-archive-warning")
def _renewal_trial_archive_warning(brand: str) -> Email:
	return renewal_trial_archive_warning(
		brand, **_trial_sample(brand), archive_date="18 Jan 2027", online=True
	)


@sample("renewal-trial-archived")
def _renewal_trial_archived(brand: str) -> Email:
	values = _realistic(brand)
	return renewal_trial_archived(
		brand, name=values["name"], site=values["site"], due_date="18 Dec 2026", today="18 Jan 2027"
	)


@sample("payu-payment-receipt")
def _payu_payment_receipt(brand: str) -> Email:
	if brand == "growthx":
		amount, invoice, method, line = "₹ 1,499.00", "GX/26-27/0012", "UPI", "Billax, Starter plan"
	else:
		amount, invoice, method, line = (
			"₹ 2,950.00",
			"TBO/26-27/0003",
			"Net banking",
			f"{_product(brand)}, Standard plan",
		)
	price = f"{amount} incl. GST"
	return payu_payment_receipt(
		brand,
		name=_NAME,
		amount=amount,
		paid_at="2 Dec 2026, 3:40 pm IST",
		invoice_name=invoice,
		attached=True,
		payment_method=method,
		payu_reference="403993715521911341",  # a sample PayU payment id (mihpayid); the deck gives none
		items=(Item(item_label(line, "month"), 1, price, price),),
	)
