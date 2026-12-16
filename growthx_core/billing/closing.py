"""Closing a customer's account, by the team (admin.close_customer). Accounts are closed by our support team
only (Arun, 16 Dec 2026): a customer's own request (customer.delete_account) opens a "Close my account"
support ticket and closes nothing. This is the closing the customer's delete_account did itself until then
(e4b4675), moved here unchanged except for its answers, which are now the admin's."""

import frappe

from growthx_core import support, tokens
from growthx_core.api.v1._core import ApiError, audit
from growthx_core.api.v1.customer import open_closure_ticket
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


def close_account(account_name: str, reason: str) -> str:
	"""Close the account for good: cancel its open checkouts (their unpaid invoices too, so no payment can
	land on a closed account) and its subscriptions, archive its sites and block signing in. Paid tax
	invoices are kept: GST needs them, and they carry the name. Returns the audit line's details.
	- Already closed (is_closed): 409 already_closed.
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
	if ticket := open_closure_ticket(account.name):
		support.internal_note(support.locked(ticket), TICKET_NOTE.format(reason=reason), frappe.session.user)
	return details


def _needs_attention(why: str) -> ApiError:
	return ApiError(409, "needs_attention", f"Can't close this account yet: {why}")
