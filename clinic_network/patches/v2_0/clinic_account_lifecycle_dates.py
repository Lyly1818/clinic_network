"""Give Clinic Accounts created before the lifecycle the dates their status needs (specs/002).

Counted from the patch day, so no deadline lands in the past: an existing Past due clinic gets a
full grace period, an existing Cancelled clinic a full 90-day export window. Only empty fields are
filled; each account changed gets a Migration event.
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
	status = doc.status or lifecycle.TRIAL
	field = _NEEDS.get(status)
	if doc.status_since and (not field or doc.get(field)):
		return False
	values = {key: doc.get(key) or value for key, value in _dates(status).items()}
	values["status"] = status
	values["status_since"] = doc.status_since or now_datetime()
	frappe.db.set_value("Clinic Account", doc.name, values, update_modified=False)
	reason = _("Lifecycle dates added for an existing clinic")
	lifecycle._record(doc.name, lifecycle.TRANSITION, status, status, reason, "Migration")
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
