"""Give Clinic Accounts created before the lifecycle the dates their status needs (specs/002).

Counted from the patch day, so no deadline lands in the past: an existing Past due clinic gets a
full grace period, an existing Cancelled clinic a full 90-day export window. An existing Archived
clinic that hasn't been purged becomes Cancelled, so it too gets its 90-day export window (spec
decision D10: Archived is the state after the export window, and this one never had it). An
Archived clinic already purged only gets `status_since`: its data is gone, so it gets no export
window, purge date or notice.

A clinic whose status doesn't change gets a `Backfill` event, not a `Transition`, so listeners
reacting to transitions don't fire for it.
"""

import frappe
from frappe import _
from frappe.utils import add_days, formatdate, getdate, now_datetime, today

from clinic_network import lifecycle

_NEEDS = {
	lifecycle.TRIAL: "trial_ends_on",
	lifecycle.PAST_DUE: "grace_ends_on",
	lifecycle.SUSPENDED: "suspended_on",
	lifecycle.CANCELLED: "purge_due_on",
	lifecycle.ARCHIVED: "purge_due_on",
}


def execute():
	frappe.reload_doc("clinic_network", "doctype", "clinic_lifecycle_event")
	frappe.reload_doc("clinic_network", "doctype", "clinic_lifecycle_settings")
	frappe.reload_doc("clinic_network", "doctype", "clinic_account")
	for name in frappe.get_all("Clinic Account", pluck="name"):
		backfill(frappe.get_doc("Clinic Account", name))


def backfill(doc) -> bool:
	before = doc.status or lifecycle.TRIAL
	purged = before == lifecycle.ARCHIVED and doc.purged_on
	field = None if purged else _NEEDS.get(before)
	if doc.status_since and (not field or doc.get(field)):
		return False
	if purged:
		frappe.db.set_value("Clinic Account", doc.name, "status_since", now_datetime(), update_modified=False)
		lifecycle._record(
			doc.name,
			lifecycle.BACKFILL,
			before,
			before,
			_("Lifecycle added for an existing clinic whose data was already purged"),
			"Migration",
		)
		return True
	status = lifecycle.CANCELLED if before == lifecycle.ARCHIVED else before
	# Accounts from before the lifecycle never had these fields: compute them afresh from today.
	values = dict.fromkeys(lifecycle.DATE_FIELDS)
	values.update(_dates(status))
	values["status"] = status
	values["status_since"] = doc.status_since or now_datetime()
	frappe.db.set_value("Clinic Account", doc.name, values, update_modified=False)
	if status == before:
		lifecycle._record(
			doc.name,
			lifecycle.BACKFILL,
			before,
			status,
			_("Lifecycle dates added for an existing clinic"),
			"Migration",
		)
	else:
		reason = _("Lifecycle added: an archived clinic that was never purged gets its export window")
		lifecycle._record(doc.name, lifecycle.TRANSITION, before, status, reason, "Migration")
	if status == lifecycle.CANCELLED:
		notice = _("Data will be purged on {0}").format(formatdate(values["purge_due_on"]))
		lifecycle._record(
			doc.name,
			lifecycle.PURGE_NOTICE,
			status,
			status,
			notice,
			"Migration",
			lifecycle.PURGE_AFTER_DAYS,
		)
	return True


def _dates(status: str) -> dict:
	"""The dates `status` needs, as if the clinic had entered it today."""
	probe = frappe.new_doc("Clinic Account")
	lifecycle._enter(probe, status)
	dates = {f: probe.get(f) for f in lifecycle.STATE_FIELDS[status] if probe.get(f)}
	if status == lifecycle.SUSPENDED:
		# As if its grace period had just ended: past due for `grace_days`, suspended today.
		on = getdate(today())
		dates["past_due_since"] = getdate(add_days(on, -lifecycle.setting("grace_days")))
		dates["grace_ends_on"] = on
	return dates
