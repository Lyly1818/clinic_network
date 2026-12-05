"""Changing a clinic's plan (A1b; specs/034-solo-plans/a1b-change-plan.md; spec 3.5, 3.6).

Moving up is at once; moving down waits for the last day of the paid period; a move to a free plan
from Trial, Past due or Suspended is at once and makes the clinic Active. The account changes here,
in the caller's transaction; its Subscription follows in `billing.sync_plan`, a job queued after
commit (billing's system work never runs in a signed-in user's request).
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today

from clinic_network import api, billing, lifecycle
from clinic_network.billing import plans

UNPAID = (lifecycle.PAST_DUE, lifecycle.SUSPENDED)
CLOSED = (lifecycle.CANCELLED, lifecycle.ARCHIVED)
SYNC = "clinic_network.billing.sync_plan"


def change_plan(company: str, plan_code: str) -> dict:
	"""Doesn't check the session user: callers authorise their actor (portal.change_plan: the
	clinic's admin). Returns the account's plan fields after the change."""
	s = plans.settings()
	target = plans.row(plan_code, s)
	if target is None:
		frappe.throw(_("There is no {0} plan.").format(plan_code))
	doc = frappe.get_doc("Clinic Account", company, for_update=True)  # changes serialise per clinic
	if doc.status in CLOSED:
		frappe.throw(_("A {0} clinic can't change its plan.").format(_(doc.status)))
	if plan_code == doc.plan_code:
		if doc.pending_plan_code:
			_save(doc, doc.plan_code)  # drops the pending move
		return _queued(doc)
	if not cint(target.on_sale):
		frappe.throw(_("The {0} plan isn't on sale.").format(_(target.label)))
	if plan_code == doc.pending_plan_code:
		return _queued(doc)
	paid = flt(target.monthly_price) > 0
	if paid:
		_refuse_another_currency(doc, target)
	from_status = doc.status
	if from_status in UNPAID:
		if paid:
			frappe.throw(_("Settle the unpaid invoice before moving to a paid plan."))
		_save(doc, plan_code)
		_to_active(company, from_status, target)
	elif _is_up(doc, target, s):
		_save(doc, plan_code)
	else:
		last_paid_day = _last_paid_day(company)
		if last_paid_day and last_paid_day > getdate(today()):
			_save(doc, doc.plan_code, pending=plan_code, on=last_paid_day)
		else:
			_save(doc, plan_code)
			if from_status == lifecycle.TRIAL and not paid:
				_to_active(company, from_status, target)
	return _queued(doc)


def daily() -> None:
	"""Moves down that are due: on the last day of the paid period, before ERPNext invoices the
	next one. Each clinic runs and commits on its own."""
	due = frappe.get_all(
		"Clinic Account",
		filters={"pending_plan_code": ["is", "set"], "plan_changes_on": ["<=", getdate(today())]},
		pluck="name",
	)
	for company in due:
		billing._daily_step(company, _apply_due, company)


def _apply_due(company: str) -> None:
	doc = frappe.get_doc("Clinic Account", company, for_update=True)
	if (
		not doc.pending_plan_code
		or not doc.plan_changes_on
		or getdate(doc.plan_changes_on) > getdate(today())
	):
		return  # changed since it was listed
	if doc.status in CLOSED:
		_save(doc, doc.plan_code)  # a cancelled clinic keeps its plan; the move is dropped
		return
	_save(doc, doc.pending_plan_code)
	billing.sync_plan(company)


# --- helpers ---------------------------------------------------------------------------------------


def _save(doc, plan_code: str, pending: str | None = None, on=None) -> None:
	doc.plan_code, doc.pending_plan_code, doc.plan_changes_on = plan_code, pending, on
	doc.flags.plan_change = True
	# A platform record changed for a caller billing has authorised (the clinic's admin, the
	# scheduler); Clinic Account tracks changes, so the Version keeps who asked.
	with api.cross_clinic(_("billing: change a clinic's plan")):
		doc.save(ignore_permissions=True)
	doc.flags.plan_change = False
	frappe.db.after_rollback.add(lambda: frappe.clear_document_cache("Clinic Account", doc.name))


def _queued(doc) -> dict:
	frappe.enqueue(SYNC, company=doc.name, enqueue_after_commit=True)
	return {
		"plan_code": doc.plan_code,
		"pending_plan_code": doc.pending_plan_code or None,
		"plan_changes_on": doc.plan_changes_on or None,
	}


def _to_active(company: str, from_status: str, target) -> None:
	"""A free plan has no trial and nothing to pay (data model, Lifecycle)."""
	reason = _("Moved to the free {0} plan").format(_(target.label))
	lifecycle.transition(company, lifecycle.ACTIVE, reason, "Billing", expected_from=from_status)


def _is_up(doc, target, s) -> bool:
	"""Up when the target costs at least the current plan (an account without a row pays the
	settings' old price)."""
	current = plans.row(doc.plan_code, s)
	current_price = flt(current.monthly_price) if current else flt(s.monthly_price)
	return flt(target.monthly_price) >= current_price


def _refuse_another_currency(doc, target) -> None:
	"""ERPNext bills a Customer in one currency (data model, "Currency"): a person moves the clinic."""
	if not doc.customer:
		return
	billed_in = frappe.db.get_value("Customer", doc.customer, "default_currency")
	if billed_in and target.currency and billed_in != target.currency:
		frappe.throw(
			_(
				"Your clinic is billed in {0} and the {1} plan is in {2}. Please contact us to move to it."
			).format(billed_in, _(target.label), target.currency)
		)


def _last_paid_day(company: str):
	"""The end of the last period ERPNext invoiced for the clinic's running Subscription; None when
	nothing is invoiced yet (a trial) or there is no running Subscription."""
	subscription = frappe.db.get_value(billing.PROFILE, company, "subscription")
	if not billing._running(subscription):
		return None
	last = frappe.get_all(
		"Sales Invoice",
		filters={"subscription": subscription, "docstatus": 1},
		fields=["to_date"],
		order_by="to_date desc",
		limit=1,
	)
	return getdate(last[0].to_date) if last and last[0].to_date else None
