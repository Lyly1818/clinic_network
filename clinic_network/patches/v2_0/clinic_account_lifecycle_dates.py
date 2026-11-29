"""Give Clinic Accounts created before the lifecycle the dates their status needs (specs/002).

Counted from the patch day, so no deadline lands in the past: an existing Past due clinic gets a
full grace period, an existing Cancelled clinic a full 90-day export window. An existing Archived
clinic that hasn't been purged becomes Cancelled, so it too gets its 90-day export window (spec
decision D1: Archived is the state after the export window, and this one never had it). Each
account changed gets a Migration event.
"""

import frappe
from frappe import _
from frappe.utils import formatdate, getdate, now_datetime, today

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
	field = _NEEDS.get(before)
	if doc.status_since and (not field or doc.get(field)):
		return False
	status = lifecycle.CANCELLED if before == lifecycle.ARCHIVED and not doc.purged_on else before
	# Accounts from before the lifecycle never had these fields: compute them afresh from today.
	keep = {"purged_on"} if status == lifecycle.ARCHIVED else set()
	values = {f: doc.get(f) if f in keep else None for f in lifecycle.DATE_FIELDS}
	values.update(_dates(status))
	values["status"] = status
	values["status_since"] = doc.status_since or now_datetime()
	frappe.db.set_value("Clinic Account", doc.name, values, update_modified=False)
	reason = _("Lifecycle dates added for an existing clinic")
	if status != before:
		reason = _("Lifecycle added: an archived clinic that was never purged gets its export window")
	lifecycle._record(doc.name, lifecycle.TRANSITION, before, status, reason, "Migration")
	if status in (lifecycle.CANCELLED, lifecycle.ARCHIVED):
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
	lifecycle._enter(probe, lifecycle.CANCELLED if status == lifecycle.ARCHIVED else status)
	dates = {f: probe.get(f) for f in lifecycle.STATE_FIELDS[status] if probe.get(f)}
	if status == lifecycle.ARCHIVED:
		dates["archived_on"] = getdate(today())
	return dates
