"""Clinic Account lifecycle: states, transitions, dates and capabilities (spec 3.6).

The only way to change a Clinic Account's status or lifecycle dates. Internal to clinic_network;
the contract for other features is specs/002-clinic-account-lifecycle/contracts/lifecycle.md.

Every change inserts a Clinic Lifecycle Event in the caller's transaction; other features react
to it with ordinary doc_events (after_insert) in their own hooks part.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_days, cint, formatdate, get_datetime, getdate, now_datetime, today

from clinic_network import tenancy, transaction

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
BACKFILL = "Backfill"  # the migration patch only: an existing clinic got its dates, status unchanged

PURGE_AFTER_DAYS = 90  # contractual (spec 3.6), not a setting
PURGE_NOTICE_DAYS = (30, 7)  # plus the notice at cancellation

# --- capabilities (spec 3.6 "Clinic can") ----------------------------------------------------------

# send_messages: api.send (ADR-005 §3); account messages ask sign_in instead.
CAPABILITIES = (
	"sign_in",
	"read",
	"write",
	"create_appointments",
	"export",
	"sign_started_notes",
	"send_messages",
)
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

# What banners and notices need (lifecycle.deadlines)
DEADLINE_FIELDS = ("status", "trial_ends_on", "grace_ends_on", "suspended_on", "purge_due_on")

SETTINGS = "Clinic Lifecycle Settings"
DEFAULTS = {"trial_days": 30, "grace_days": 14, "cancel_after_suspended_days": 0}


class IllegalTransition(frappe.ValidationError):
	pass


class StaleStatus(frappe.ValidationError):
	"""The clinic's status changed after the caller read it (change_status)."""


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


def deadlines(company: str | None) -> dict | None:
	"""Status and the dates banners and notices show (DEADLINE_FIELDS); None if not a clinic.
	Doesn't check permissions: show a clinic only its own deadlines."""
	if not company:
		return None
	return frappe.get_cached_value("Clinic Account", company, DEADLINE_FIELDS, as_dict=True)


def allowed_next(status: str) -> tuple[str, ...]:
	return TRANSITIONS[status]


def setting(field: str) -> int:
	value = frappe.get_cached_doc(SETTINGS).get(field)
	return DEFAULTS[field] if value is None else cint(value)


def purge_allowed(company: str) -> bool:
	"""Whether the export/purge task may purge the clinic's data now: Archived, not yet purged, the
	purge date reached, and the 7-day notice sent at least 7 days ago."""
	doc = frappe.db.get_value(
		"Clinic Account",
		company,
		["name", "status", "purge_due_on", "purged_on", "cancelled_on"],
		as_dict=True,
	)
	return bool(doc) and _purge_allowed(doc)


def _purge_allowed(doc, on=None) -> bool:
	return doc.status == ARCHIVED and not doc.purged_on and _notice_period_over(doc, on or getdate(today()))


# --- changes ---------------------------------------------------------------------------------------


def transition(company: str, to_status: str, reason: str, source: str, *, expected_from: str | None = None):
	"""Move the clinic to `to_status`. Returns the Clinic Lifecycle Event, or None if the clinic is
	already in that status, or isn't in `expected_from` once its row is locked (a caller acting on
	what it read earlier). Raises IllegalTransition for a move the table (or its date guard)
	doesn't allow. Doesn't check the session user's permission: callers authorise their actor."""
	_check_arguments(to_status, reason, source, expected_from)
	doc = _locked(company)
	from_status = doc.status
	if to_status == from_status or (expected_from is not None and from_status != expected_from):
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
			_record(
				company, PURGE_NOTICE, CANCELLED, CANCELLED, _notice_reason(doc), source, PURGE_AFTER_DAYS
			)
	return event


def cancel(company: str, reason: str, source: str):
	return transition(company, CANCELLED, reason, source)


def payment_succeeded(company: str, reason: str):
	"""Billing: a payment went through. Reactivating a Cancelled clinic is a person's decision."""
	status = _locked(company).status
	if status in (CANCELLED, ARCHIVED):
		frappe.throw(_("A payment doesn't reactivate a {0} clinic.").format(_(status)), IllegalTransition)
	return transition(company, ACTIVE, reason, "Billing", expected_from=status)


def payment_failed(company: str, reason: str):
	"""Billing: a payment failed. Past due and Suspended clinics stay where they are (the grace
	period isn't restarted); Cancelled and Archived ones aren't billed."""
	doc = _locked(company)
	status = doc.status
	if status not in (TRIAL, ACTIVE) or _on_free_plan(doc):
		return None  # a free plan has nothing to pay (A1a)
	return transition(company, PAST_DUE, reason, "Billing", expected_from=status)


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
def change_status(company: str, status: str, reason: str, expected_from: str) -> str | None:
	"""Desk: a platform admin changes a clinic's status by hand (allowed transitions only).
	`expected_from` is the status the admin saw: if the clinic moved on since (it paid while the
	admin was cancelling it), nothing changes and the admin is told to reload."""
	tenancy.only_platform(("Platform Admin", "System Manager"))
	_check_arguments(status, reason, "Platform Admin", expected_from)
	current = _locked(company).status
	if current != expected_from:
		frappe.throw(
			_("This clinic is now {0}, not {1}. Reload the form and decide again.").format(
				_(current), _(expected_from)
			),
			StaleStatus,
		)
	event = transition(company, status, reason, "Platform Admin", expected_from=expected_from)
	return event.name if event else None


# --- Clinic Account controller hooks -----------------------------------------------------------------


def guard(doc) -> None:
	"""Clinic Account validate: lifecycle fields change only through this module."""
	if doc.flags.get("lifecycle_change"):
		return
	if doc.is_new():
		status = doc.status or TRIAL
		if status == TRIAL and not _trial_days(doc):
			status = ACTIVE  # a plan without a trial (Profile): `status` defaults to Trial (A1a)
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
	"""Time-based transitions (contracts/lifecycle.md). Each account is re-checked under its row
	lock, runs in its own savepoint and is committed on its own."""
	on = getdate(today())
	for company in _accounts(TRIAL, trial_ends_on=["<=", on]):
		reason = _("Trial ended without payment")
		_isolated(
			company, _when_due, company, TRIAL, PAST_DUE, reason, lambda d: _reached(d.trial_ends_on, on)
		)
	for company in _accounts(PAST_DUE, grace_ends_on=["<=", on]):
		reason = _("Grace period ended")
		_isolated(
			company, _when_due, company, PAST_DUE, SUSPENDED, reason, lambda d: _reached(d.grace_ends_on, on)
		)
	if days := setting("cancel_after_suspended_days"):
		cutoff = getdate(add_days(on, -days))
		reason = _("Suspended for {0} days").format(days)
		for company in _accounts(SUSPENDED, suspended_on=["<=", cutoff]):
			due = lambda d: _reached(d.suspended_on, cutoff)  # noqa: E731
			_isolated(company, _when_due, company, SUSPENDED, CANCELLED, reason, due)
	for company in _accounts(["in", (CANCELLED, ARCHIVED)], purged_on=["is", "not set"]):
		_isolated(company, _purge_window_daily, company, on)


def _accounts(status, **filters) -> list[str]:
	return frappe.get_all("Clinic Account", filters={"status": status, **filters}, pluck="name")


def _reached(date, on) -> bool:
	return bool(date) and getdate(date) <= on


def _when_due(company: str, from_status: str, to_status: str, reason: str, is_due) -> None:
	"""The listing above wasn't locked: re-check status and date under the row lock, so a clinic
	that paid in the meantime is left alone."""
	doc = _locked(company)
	if _on_free_plan(doc):
		return  # trial end, grace and suspension are about payment: none on a free plan (A1a)
	if doc.status == from_status and is_due(doc):
		transition(company, to_status, reason, "Scheduler", expected_from=from_status)


def _purge_window_daily(company: str, on) -> None:
	"""Cancelled or Archived and not purged: send the purge notices that are due, then archive a
	Cancelled clinic once its notice period is over."""
	doc = _locked(company)
	if doc.status not in (CANCELLED, ARCHIVED) or doc.purged_on:
		return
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
		_record(company, PURGE_NOTICE, doc.status, doc.status, _notice_reason(doc), "Scheduler", days)
		sent[days] = now_datetime()
	if doc.status == CANCELLED and _notice_period_over(doc, on, sent):
		transition(company, ARCHIVED, _("Export window ended"), "Scheduler", expected_from=CANCELLED)


# --- internals -------------------------------------------------------------------------------------


def _check_arguments(to_status, reason, source, expected_from=None) -> None:
	for status in (to_status, expected_from):
		# a typo ("Past Due") must fail, not silently match nothing
		if status is not None and status not in STATUSES:
			frappe.throw(_("Unknown clinic status {0}").format(status))
	if not (reason or "").strip():
		frappe.throw(_("A reason is required to change a clinic's status."))
	if source not in SOURCES:
		frappe.throw(_("Unknown lifecycle source {0}").format(source))


@contextmanager
def _atomic(company: str):
	"""A change and its event (with its listeners) succeed or fail together, even when the caller
	catches the error and carries on: the writes and the after-commit work they queued are undone."""
	try:
		with transaction.atomic("clinic_lifecycle"):
			yield
	except Exception:
		frappe.clear_document_cache("Clinic Account", company)
		raise


def _isolated(company: str, fn, *args) -> None:
	"""Run one account's daily step: a failure is logged and undone (with the after-commit work it
	queued) without touching the other accounts, and each account's result is committed on its own
	(releasing its row lock)."""
	try:
		with transaction.atomic("clinic_lifecycle"):
			fn(*args)
	except transaction.TransactionLost as lost:
		# Rolled back in full, the transaction held only this account's step (the previous account
		# was committed), so the job may go on; otherwise nothing more can be committed on it.
		if not lost.rolled_back:
			raise
		_log_failure(company)
	except Exception:
		_log_failure(company)
	_commit()


def _log_failure(company: str) -> None:
	frappe.clear_document_cache("Clinic Account", company)
	frappe.clear_messages()
	frappe.log_error(
		title=f"Clinic lifecycle: daily job failed for {company}",
		reference_doctype="Clinic Account",
		reference_name=company,
	)


def _commit() -> None:
	# One account per transaction (contracts/lifecycle.md): a timeout or deadlock loses one
	# account's step, not the whole run, and row locks are held only while an account is processed.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def _locked(company: str):
	"""The account, row-locked until the transaction ends, so concurrent changes serialise."""
	return frappe.get_doc("Clinic Account", company, for_update=True)


def _guard_passes(doc, to_status: str) -> bool:
	"""Date conditions of the time-based transitions, whoever requests them."""
	on = getdate(today())
	if to_status == SUSPENDED:
		return _reached(doc.grace_ends_on, on)
	if to_status == ARCHIVED:
		return _notice_period_over(doc, on)
	return True


def _notice_period_over(doc, on, sent=None) -> bool:
	"""The purge date has come and the 7-day notice went out at least 7 days before `on`."""
	if not _reached(doc.purge_due_on, on) or not doc.cancelled_on:
		return False
	last_notice = PURGE_NOTICE_DAYS[-1]
	sent_on = (sent if sent is not None else _notices_sent(doc)).get(last_notice)
	return bool(sent_on) and getdate(sent_on) <= getdate(add_days(on, -last_notice))


def _notices_sent(doc) -> dict[int, object]:
	"""notice_days -> timestamp of the purge notices of the current cancellation. A locking read,
	so a concurrent run that already sent a notice (and committed) is seen."""
	rows = frappe.db.get_values(
		"Clinic Lifecycle Event",
		{"company": doc.name, "event": PURGE_NOTICE, "timestamp": [">=", _cancellation_started(doc)]},
		["notice_days", "timestamp"],
		as_dict=True,
		for_update=True,
		order_by="timestamp asc",
	)
	return {r.notice_days: r.timestamp for r in rows}


def _cancellation_started(doc):
	"""When the current cancellation began: its Transition event (a reactivation followed by a new
	cancellation starts a new notice cycle), or, for an account patched in already cancelled or
	archived, the start of its cancelled_on day. Every Cancelled or Archived account has a
	cancelled_on; one without it is an error (logged by the daily job), never a fresh notice cycle."""
	started = frappe.db.get_value(
		"Clinic Lifecycle Event",
		{"company": doc.name, "event": TRANSITION, "to_status": CANCELLED},
		"timestamp",
		order_by="timestamp desc",
	)
	if started:
		return started
	if not doc.cancelled_on:
		frappe.throw(_("Clinic {0} is {1} without a cancellation date.").format(doc.name, _(doc.status)))
	return get_datetime(doc.cancelled_on)


def _notice_reason(doc) -> str:
	return _("Data will be purged on {0}").format(formatdate(doc.purge_due_on))


def _enter(doc, status: str) -> None:
	"""Set `status` and its dates; clear the dates of states the clinic is no longer in."""
	keep = set(STATE_FIELDS[status])
	for field in DATE_FIELDS:
		if field not in keep:
			doc.set(field, None)
	on = getdate(today())
	if status == TRIAL:
		doc.trial_ends_on = add_days(on, _trial_days(doc))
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


def _trial_days(doc) -> int:
	"""The account's plan row's trial; the lifecycle setting when the row can't be read (A1a)."""
	from clinic_network.billing import plans  # billing imports this module

	days = plans.trial_days(doc.get("plan_code"))
	return setting("trial_days") if days is None else days


def _on_free_plan(doc) -> bool:
	from clinic_network.billing import plans

	return not plans.is_paid(doc.get("plan_code"))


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
			"notice_days": notice_days,
		}
	)
	row.flags.from_lifecycle = True  # the controller refuses inserts without it; it sets user and time
	# The lifecycle's own append-only record; no user holds create rights on it.
	row.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return row
