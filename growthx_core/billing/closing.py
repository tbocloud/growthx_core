"""Closing a customer's account, by the team (admin.close_customer). Accounts are closed by our support team
only (Arun, 16 Dec 2026): a customer's own request (customer.delete_account) opens a "Close my account"
support ticket and closes nothing.

This is the closing the customer's delete_account did itself until then (e4b4675): the lock, the checkouts'
payment safety checks, cancelling the subscriptions, archiving the sites, revoking sessions and disabling the
user. Its answers are now the admin's (payment_in_progress's message, needs_attention instead of a support
ticket), and it has, which it didn't:
- already_closed (is_closed), so closing again is refused, and one stopped part-way is finished;
- the site checks before anything changes (sites_not_closable: runner.archive_blocker, terminate_tenant's own);
- 502 press_unavailable when Press can't be reached while archiving, instead of a 500;
- subscriptions and sites handled in creation order;
- `if account.user` around revoking and disabling (an account with no user can be closed);
- the internal note on the open "Close my account" ticket;
- the audit line `customer.close` with the reason, instead of `delete_account`.
A Team Back Office account has no case of its own."""

import frappe

from growthx_core import support, tokens
from growthx_core.api.v1._core import ApiError, audit
from growthx_core.billing import payu
from growthx_core.billing.doctype.gx_subscription.gx_subscription import sync_account_status
from growthx_core.billing.locks import lock_account
from growthx_core.provisioning import press, runner

# A clash with a payment being applied or the renewal job, which clears in minutes: a deadlock, a lock wait
# that timed out (QueryTimeoutError: the job holds the account lock through its Press calls), or a document
# the payment saved (TimestampMismatchError) or locked (DocumentLockedError) meanwhile. Those last two are
# ValidationErrors, which otherwise mean ERPNext refused to cancel (needs_attention).
CLASHES = (
	frappe.QueryDeadlockError,
	frappe.QueryTimeoutError,
	frappe.TimestampMismatchError,
	frappe.DocumentLockedError,
)
# Every subscription status but canceled: closing cancels them all.
LIVE = ("trialing", "active", "past_due", "suspended")
PAYMENT_IN_PROGRESS = "A payment is being processed for this customer. Try again in a few minutes."
ALREADY_CLOSED = "This customer's account is already closed."
ACCOUNT_CLOSED = "This customer's account is closed."
TICKET_NOTE = "Account closed by the team: {reason}"


def is_closed(account) -> bool:
	"""What a finished closing leaves: the user can't sign in (disabled, or there is none), no subscription is
	left that isn't canceled, and every site is archived. A closing that stopped part-way (runner.archive
	commits after each site, so a Press error can stop it with some sites archived) isn't closed: running it
	again finishes it."""
	if account.user and frappe.db.get_value("User", account.user, "enabled"):
		return False
	if frappe.db.exists("GX Subscription", {"account": account.name, "status": ("in", LIVE)}):
		return False
	return not frappe.db.exists("GX Tenant", {"account": account.name, "status": ("!=", "archived")})


def refuse_if_closed(account):
	"""409 account_closed for an admin action that would put billing or a suspension back on a closed account
	(record_payment, suspend). A closed account's status is churned, or trial when it had no subscription, so
	its status alone doesn't stop them. The caller took the account lock (lock_account) and has written
	nothing yet."""
	if is_closed(account):
		raise ApiError(409, "account_closed", ACCOUNT_CLOSED)


def close_account(account_name: str, reason: str) -> None:
	"""Close the account for good: cancel its open checkouts (their unpaid invoices too, so no payment can
	land on a closed account) and its subscriptions, archive its sites and block signing in. Paid tax
	invoices are kept: GST needs them, and they carry the name.
	- Already closed (is_closed): 409 already_closed.
	- A site that must not be archived now (runner.archive_blocker: still being set up, or an imported site
	  that is switched off, which archiving would leave off for good): 409 sites_not_closable naming each one,
	  nothing changed.
	- A PayU attempt that may still go through in minutes (Queued), or a clash with a payment being applied
	  or the renewal job (a deadlock, a lock wait timeout, a document changed or locked meanwhile): 409
	  payment_in_progress, nothing changed. Each clash is logged (a deferred Error Log), so one that keeps
	  coming back shows.
	- A checkout someone must look at (part-paid invoice, a payment PayU authorized) or one ERPNext refuses
	  to cancel (closed period, frozen accounts): 409 needs_attention with the reason, nothing changed. The
	  admin is the team, so no support ticket; ERPNext's refusal goes to the Error Log with its traceback.
	- Sites: runner.archive (Press backs a site up before deleting it; an imported ERPNext site is never
	  deleted on Press, only marked archived). It commits after each site. Press unreachable: 502
	  press_unavailable, with what earlier sites' archives committed kept; closing again finishes it. A Team
	  Back Office account is closed the same way.
	- The account's history gets `customer.close` with the reason; its open "Close my account" ticket, if
	  any, an internal note (its status is left to support). No email to the customer."""
	try:
		# Before any write: a payment being applied, or the renewal job, finishes first, and what is read
		# after the lock is current.
		account = lock_account(account_name)
		if is_closed(account):
			raise ApiError(409, "already_closed", ALREADY_CLOSED)
		if blocked := _blocked_sites(account.name):
			raise ApiError(409, "sites_not_closable", f"Can't close this account yet: {' '.join(blocked)}")
		open_checkouts = frappe.get_all(
			"GX Checkout",
			{"account": account.name, "status": "pending"},
			["name", "product", "sales_invoice", "payment_request"],
		)
		for row in open_checkouts:
			if why := payu.needs_support(row):
				raise _needs_attention(why)
		for product in sorted({row.product for row in open_checkouts}):
			try:
				payu.cancel_open_checkouts(account.name, product)
			except CLASHES:
				raise
			except frappe.ValidationError as e:
				# What was cancelled before the refusal is undone first, then the traceback is logged.
				why = f"ERPNext refused to cancel the open checkout for {product}: {e}"
				traceback = frappe.get_traceback()
				frappe.db.rollback()
				frappe.log_error(
					title=f"GrowthX: account {account.name} not closed: ERPNext refused to cancel",
					message=f"{why}\n\n{traceback}",
					reference_doctype="GX Account",
					reference_name=account.name,
					defer_insert=True,  # the error response rolls back
				)
				raise _needs_attention(why) from e
			except ApiError as e:
				if e.code == "payment_in_progress":  # a PayU attempt still Queued (payu._cancel)
					raise ApiError(409, "payment_in_progress", PAYMENT_IN_PROGRESS) from e
				raise
	except CLASHES as e:
		# Cancelled in a clash with a payment being applied (it locks the invoice and Payment Request before
		# the account, and saves them), or the lock waited too long (the renewal job holds it through its Press
		# calls): that work goes on; the admin tries again. Logged, deferred so it survives the rollback: a
		# clash that keeps coming back ("try again" for ever) shows in the Error Log.
		frappe.db.rollback()
		frappe.log_error(
			title=f"GrowthX: account {account_name} not closed: {type(e).__name__}",
			message=frappe.get_traceback(),
			reference_doctype="GX Account",
			reference_name=account_name,
			defer_insert=True,
		)
		raise ApiError(409, "payment_in_progress", PAYMENT_IN_PROGRESS) from None

	subscriptions = frappe.get_all(
		"GX Subscription",
		filters={"account": account.name, "status": ("in", LIVE)},
		pluck="name",
		order_by="creation asc",
	)
	for name in subscriptions:
		frappe.db.set_value("GX Subscription", name, "status", "canceled")
	sync_account_status(account.name)
	sites = frappe.get_all(
		"GX Tenant",
		filters={"account": account.name, "status": ("!=", "archived")},
		pluck="name",
		order_by="creation asc",
	)
	for name in sites:
		try:
			runner.archive(name)  # commits
		except press.PressError:
			# The error response rolls back what this site's archive would have committed. Earlier sites'
			# archives committed (with the canceled subscriptions before them): closing again finishes the rest.
			raise ApiError(502, "press_unavailable", "Press could not be reached right now.") from None

	if account.user:
		tokens.revoke_all(account.user)
		frappe.db.set_value("User", account.user, "enabled", 0)
	details = (
		f"{reason} (subscriptions canceled: {', '.join(subscriptions) or 'none'};"
		f" sites archived: {', '.join(sites) or 'none'})"
	)
	audit("customer.close", "GX Account", account.name, details)
	if ticket := support.open_closure_ticket(account.name):
		support.internal_note(support.locked(ticket), TICKET_NOTE.format(reason=reason), frappe.session.user)


# Why a site keeps the account open (runner.archive_blocker), one sentence each, in terminate_tenant's words
# where it has them.
BLOCKED = {
	"setting_up": "{site} is still being set up; wait for it to finish.",
	"suspended": (
		"{site} is an ERPNext Direct site that is switched off; switch it back on (Give extra days or"
		" Reactivate) first."
	),
	"still_off": (
		"{site} is still switched off on the hosting platform; wait until it is running again (a few minutes"
		" after reactivating)."
	),
}


def _blocked_sites(account_name: str) -> list[str]:
	"""One sentence for each of the account's sites that must not be archived now, in creation order. A plain
	read: the caller took the account lock with lock_account, so it is current."""
	sites = frappe.get_all(
		"GX Tenant",
		filters={"account": account_name, "status": ("!=", "archived")},
		fields=["name", "status", "origin", "sync_status", "site_url", "display_name"],
		order_by="creation asc",
	)
	return [
		BLOCKED[blocker].format(site=_site_name(site))
		for site in sites
		if (blocker := runner.archive_blocker(site))
	]


def _site_name(site) -> str:
	"""The site's bare address, else its name as the admin sees it."""
	return (
		(site.site_url or "").removeprefix("https://").removeprefix("http://")
		or site.display_name
		or site.name
	)


def _needs_attention(why: str) -> ApiError:
	return ApiError(409, "needs_attention", f"Can't close this account yet: {why}")
