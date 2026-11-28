"""Clinic Account lifecycle: states, transitions, dates and capabilities (spec 3.6).

The only way to change a Clinic Account's status or lifecycle dates. Internal to clinic_network;
the contract for other features is specs/002-clinic-account-lifecycle/contracts/lifecycle.md.

Every change inserts a Clinic Lifecycle Event in the caller's transaction; other features react
to it with ordinary doc_events (after_insert) in their own hooks part.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate, now_datetime, today

# --- states and transitions ------------------------------------------------------------------------

TRIAL, ACTIVE, PAST_DUE, SUSPENDED, CANCELLED, ARCHIVED = (
	"Trial",
	"Active",
	"Past due",
	"Suspended",
	"Cancelled",
	"Archived",
)
STATUSES = (TRIAL, ACTIVE, PAST_DUE, SUSPENDED, CANCELLED, ARCHIVED)
INITIAL = (TRIAL, ACTIVE)

TRANSITIONS = {
	TRIAL: (ACTIVE, PAST_DUE, CANCELLED),
	ACTIVE: (PAST_DUE, CANCELLED),
	PAST_DUE: (ACTIVE, SUSPENDED, CANCELLED),  # Suspended only once the grace period has ended
	SUSPENDED: (ACTIVE, CANCELLED),
	CANCELLED: (ACTIVE, ARCHIVED),  # Archived only once the export window has ended
	ARCHIVED: (),
}

SOURCES = ("Signup", "Billing", "Scheduler", "Platform Admin", "Clinic", "Migration")
TRANSITION, PURGE_NOTICE, PURGED = "Transition", "Purge notice", "Purged"

PURGE_AFTER_DAYS = 90  # contractual (spec 3.6), not a setting
PURGE_NOTICE_DAYS = (30, 7)  # plus the notice at cancellation

# --- capabilities (spec 3.6 "Clinic can") ----------------------------------------------------------

CAPABILITIES = ("sign_in", "read", "write", "create_appointments", "export", "sign_started_notes")
_EVERYTHING = frozenset(CAPABILITIES)
ALLOWED = {
	TRIAL: _EVERYTHING,
	ACTIVE: _EVERYTHING,
	PAST_DUE: _EVERYTHING,
	SUSPENDED: frozenset({"sign_in", "read", "export", "sign_started_notes"}),
	CANCELLED: frozenset({"sign_in", "export"}),
	ARCHIVED: frozenset(),
}

# --- dates each status keeps (the others are cleared on a transition) ----------------------------

_PURGE_DATES = ("cancelled_on", "purge_due_on", "purge_notice_30_on", "purge_notice_7_on")
STATE_FIELDS = {
	TRIAL: ("trial_ends_on",),
	ACTIVE: (),
	PAST_DUE: ("past_due_since", "grace_ends_on"),
	SUSPENDED: ("past_due_since", "grace_ends_on", "suspended_on"),
	CANCELLED: _PURGE_DATES,
	ARCHIVED: (*_PURGE_DATES, "archived_on", "purged_on"),
}
DATE_FIELDS = tuple(dict.fromkeys(f for fields in STATE_FIELDS.values() for f in fields))
LIFECYCLE_FIELDS = ("status", "status_since", *DATE_FIELDS)

SETTINGS = "Clinic Lifecycle Settings"
DEFAULTS = {"trial_days": 30, "grace_days": 14, "cancel_after_suspended_days": 0}


class IllegalTransition(frappe.ValidationError):
	pass


# --- questions -------------------------------------------------------------------------------------


def status_of(company: str | None) -> str | None:
	"""The clinic's lifecycle status; None for a Company that isn't a clinic."""
	if not company:
		return None
	return frappe.get_cached_value("Clinic Account", company, "status")


def can(company: str | None, capability: str) -> bool:
	"""Whether the clinic may do `capability` now. Non-clinics are unrestricted."""
	if capability not in CAPABILITIES:
		raise ValueError(f"Unknown clinic capability {capability!r}")
	status = status_of(company)
	return status is None or capability in ALLOWED[status]


def capabilities(company: str | None) -> dict[str, bool]:
	status = status_of(company)
	return {c: status is None or c in ALLOWED[status] for c in CAPABILITIES}


def allowed_next(status: str) -> tuple[str, ...]:
	return TRANSITIONS[status]


def setting(field: str) -> int:
	value = frappe.get_cached_doc(SETTINGS).get(field)
	return DEFAULTS[field] if value is None else cint(value)


def purge_allowed(company: str) -> bool:
	"""Whether the export/purge task may purge the clinic's data now."""
	doc = frappe.db.get_value(
		"Clinic Account", company, ["status", "purge_due_on", "purged_on"], as_dict=True
	)
	return bool(doc) and _purge_allowed(doc)


def _purge_allowed(doc) -> bool:
	return (
		doc.status == ARCHIVED
		and bool(doc.purge_due_on)
		and getdate(doc.purge_due_on) <= getdate(today())
		and not doc.purged_on
	)


# --- changes ---------------------------------------------------------------------------------------


def transition(company: str, to_status: str, reason: str, source: str):
	"""Move the clinic to `to_status`. Returns the Clinic Lifecycle Event, or None if the clinic is
	already in that status. Raises IllegalTransition for a move the table (or its date guard)
	doesn't allow. Doesn't check the session user's permission: callers authorise their actor."""
	_check_arguments(to_status, reason, source)
	doc = _locked(company)
	from_status = doc.status
	if to_status == from_status:
		return None
	if to_status not in TRANSITIONS[from_status] or not _guard_passes(doc, to_status):
		frappe.throw(
			_("A clinic can't move from {0} to {1}.").format(_(from_status), _(to_status)), IllegalTransition
		)
	with _atomic(company):
		_enter(doc, to_status)
		_save(doc)
		event = _record(company, TRANSITION, from_status, to_status, reason, source)
		if to_status == CANCELLED:
			notice = _("Data will be purged on {0}").format(doc.purge_due_on)
			_record(company, PURGE_NOTICE, CANCELLED, CANCELLED, notice, source, PURGE_AFTER_DAYS)
	return event


def cancel(company: str, reason: str, source: str):
	return transition(company, CANCELLED, reason, source)


def payment_succeeded(company: str, reason: str):
	"""Billing: a payment went through. Reactivating a Cancelled clinic is a person's decision."""
	status = _locked(company).status
	if status in (CANCELLED, ARCHIVED):
		frappe.throw(_("A payment doesn't reactivate a {0} clinic.").format(_(status)), IllegalTransition)
	return transition(company, ACTIVE, reason, "Billing")


def payment_failed(company: str, reason: str):
	"""Billing: a payment failed. Past due and Suspended clinics stay where they are (the grace
	period isn't restarted); Cancelled and Archived ones aren't billed."""
	if _locked(company).status not in (TRIAL, ACTIVE):
		return None
	return transition(company, PAST_DUE, reason, "Billing")


def mark_purged(company: str, reason: str, source: str = "Scheduler"):
	"""Export/purge task: record that the clinic's data has been purged. Deletes nothing."""
	_check_arguments(None, reason, source)
	doc = _locked(company)
	if not _purge_allowed(doc):
		frappe.throw(_("This clinic's data can't be purged now."), IllegalTransition)
	with _atomic(company):
		doc.purged_on = getdate(today())
		_save(doc)
		return _record(company, PURGED, ARCHIVED, ARCHIVED, reason, source)


@frappe.whitelist(methods=["POST"])
def change_status(company: str, status: str, reason: str) -> str | None:
	"""Desk: a platform admin changes a clinic's status by hand (allowed transitions only)."""
	frappe.only_for(("Platform Admin", "System Manager"))
	event = transition(company, status, reason, "Platform Admin")
	return event.name if event else None


# --- Clinic Account controller hooks -----------------------------------------------------------------


def guard(doc) -> None:
	"""Clinic Account validate: lifecycle fields change only through this module."""
	if doc.flags.get("lifecycle_change"):
		return
	if doc.is_new():
		status = doc.status or TRIAL
		if status not in INITIAL:
			frappe.throw(_("A new clinic starts in Trial or Active, not {0}.").format(_(status)))
		_enter(doc, status)
		return
	before = doc.get_doc_before_save()
	# has_value_changed normalises dates; an empty value may also arrive as "" from the web
	changed = [f for f in LIFECYCLE_FIELDS if doc.has_value_changed(f) and (doc.get(f) or before.get(f))]
	if changed:
		frappe.throw(
			_("A clinic's status and lifecycle dates change only through the lifecycle (Change Status)."),
			frappe.PermissionError,
		)


def record_creation(doc) -> None:
	"""Clinic Account after_insert."""
	reason = doc.flags.get("lifecycle_reason") or _("Clinic Account created")
	_record(doc.company, TRANSITION, "", doc.status, reason, "Signup")


# --- daily job -------------------------------------------------------------------------------------


def daily() -> None:
	"""Time-based transitions (contracts/lifecycle.md). Each account in its own savepoint."""
	on = getdate(today())
	for company in _accounts(TRIAL, trial_ends_on=["<=", on]):
		_isolated(company, transition, company, PAST_DUE, _("Trial ended without payment"), "Scheduler")
	for company in _accounts(PAST_DUE, grace_ends_on=["<=", on]):
		_isolated(company, transition, company, SUSPENDED, _("Grace period ended"), "Scheduler")
	if days := setting("cancel_after_suspended_days"):
		for company in _accounts(SUSPENDED, suspended_on=["<=", add_days(on, -days)]):
			reason = _("Suspended for {0} days").format(days)
			_isolated(company, transition, company, CANCELLED, reason, "Scheduler")
	for company in _accounts(CANCELLED):
		_isolated(company, _cancelled_daily, company, on)


def _accounts(status: str, **filters) -> list[str]:
	return frappe.get_all("Clinic Account", filters={"status": status, **filters}, pluck="name")


def _isolated(company: str, fn, *args) -> None:
	savepoint = "clinic_lifecycle_daily"
	frappe.db.savepoint(savepoint)
	try:
		fn(*args)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_document_cache("Clinic Account", company)
		frappe.clear_messages()
		frappe.log_error(
			title=f"Clinic lifecycle: daily job failed for {company}",
			reference_doctype="Clinic Account",
			reference_name=company,
		)
	else:
		frappe.db.release_savepoint(savepoint)


def _cancelled_daily(company: str, on) -> None:
	"""Purge notices that are due, then archive once the export window has ended."""
	doc = _locked(company)
	sent = _notices_sent(doc)
	for days in PURGE_NOTICE_DAYS:
		purge_due = getdate(doc.purge_due_on)
		if days in sent or on < getdate(add_days(purge_due, -days)):
			continue
		if getdate(add_days(on, days)) > purge_due:
			# A late notice (the job didn't run): postpone the purge so the clinic keeps the full
			# notice period. The purge date only ever moves later.
			_set_purge_due(doc, add_days(on, days))
			_save(doc)
		reason = _("Data will be purged on {0}").format(doc.purge_due_on)
		_record(company, PURGE_NOTICE, CANCELLED, CANCELLED, reason, "Scheduler", notice_days=days)
		sent[days] = now_datetime()
	if _guard_passes(doc, ARCHIVED, on, sent):
		transition(company, ARCHIVED, _("Export window ended"), "Scheduler")


# --- internals -------------------------------------------------------------------------------------


def _check_arguments(to_status, reason, source) -> None:
	if to_status is not None and to_status not in STATUSES:
		frappe.throw(_("Unknown clinic status {0}").format(to_status))
	if not (reason or "").strip():
		frappe.throw(_("A reason is required to change a clinic's status."))
	if source not in SOURCES:
		frappe.throw(_("Unknown lifecycle source {0}").format(source))


@contextmanager
def _atomic(company: str):
	"""A change and its event (with its listeners) succeed or fail together, even when the caller
	catches the error and carries on."""
	savepoint = "clinic_lifecycle_change"
	frappe.db.savepoint(savepoint)
	try:
		yield
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_document_cache("Clinic Account", company)
		raise
	else:
		frappe.db.release_savepoint(savepoint)


def _locked(company: str):
	"""The account, row-locked until the transaction ends, so concurrent changes serialise."""
	return frappe.get_doc("Clinic Account", company, for_update=True)


def _guard_passes(doc, to_status: str, on=None, sent=None) -> bool:
	"""Date conditions of the time-based transitions, whoever requests them."""
	on = on or getdate(today())
	if to_status == SUSPENDED:
		return bool(doc.grace_ends_on) and getdate(doc.grace_ends_on) <= on
	if to_status == ARCHIVED:
		if not doc.purge_due_on or getdate(doc.purge_due_on) > on:
			return False
		seven_day_notice = (sent if sent is not None else _notices_sent(doc)).get(PURGE_NOTICE_DAYS[-1])
		return bool(seven_day_notice) and getdate(seven_day_notice) <= getdate(
			add_days(on, -PURGE_NOTICE_DAYS[-1])
		)
	return True


def _notices_sent(doc) -> dict[int, object]:
	"""notice_days -> timestamp of the purge notices of the current cancellation."""
	rows = frappe.get_all(
		"Clinic Lifecycle Event",
		filters={"company": doc.name, "event": PURGE_NOTICE, "timestamp": [">=", doc.status_since]},
		fields=["notice_days", "timestamp"],
	)
	return {r.notice_days: r.timestamp for r in rows}


def _enter(doc, status: str) -> None:
	"""Set `status` and its dates; clear the dates of states the clinic is no longer in."""
	keep = set(STATE_FIELDS[status])
	for field in DATE_FIELDS:
		if field not in keep:
			doc.set(field, None)
	on = getdate(today())
	if status == TRIAL:
		doc.trial_ends_on = add_days(on, setting("trial_days"))
	elif status == PAST_DUE:
		doc.past_due_since = on
		doc.grace_ends_on = add_days(on, setting("grace_days"))
	elif status == SUSPENDED:
		doc.suspended_on = on
	elif status == CANCELLED:
		doc.cancelled_on = on
		_set_purge_due(doc, add_days(on, PURGE_AFTER_DAYS))
	elif status == ARCHIVED:
		doc.archived_on = on
	doc.status = status
	doc.status_since = now_datetime()


def _set_purge_due(doc, purge_due) -> None:
	doc.purge_due_on = getdate(purge_due)
	doc.purge_notice_30_on = add_days(doc.purge_due_on, -30)
	doc.purge_notice_7_on = add_days(doc.purge_due_on, -7)


def _save(doc) -> None:
	doc.flags.lifecycle_change = True
	# A platform record changed by the system on behalf of a verified caller (billing webhook,
	# scheduler, platform admin); callers authorise their actor (contracts/lifecycle.md).
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	doc.flags.lifecycle_change = False
	# If the transaction rolls back, don't let the cache keep the new status.
	frappe.db.after_rollback.add(lambda: frappe.clear_document_cache("Clinic Account", doc.name))


def _record(company, event, from_status, to_status, reason, source, notice_days=None):
	row = frappe.get_doc(
		{
			"doctype": "Clinic Lifecycle Event",
			"company": company,
			"event": event,
			"from_status": from_status,
			"to_status": to_status,
			"reason": reason,
			"source": source,
			"user": frappe.session.user,
			"timestamp": now_datetime(),
			"notice_days": notice_days,
		}
	)
	# The lifecycle's own append-only record; no user holds create rights on it.
	row.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return row
