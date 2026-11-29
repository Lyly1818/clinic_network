"""Correct what the first version of clinic_account_lifecycle_dates did on sites that ran it
before it was fixed (specs/002, independent review of 2026-11-29). On a site that ran only the
fixed version this finds nothing to do.

- An Archived clinic already purged was given a cancellation date, purge dates and an archive
  date of the patch day (after its purge). Its data is gone: clear them, keep `purged_on`.
- A Suspended clinic got only `suspended_on`: give it the Past due dates of a grace period that
  ended the day it was suspended.

Events already recorded (a Transition from a status to itself, a 90-day purge notice for a purged
clinic) are append-only and stay; each corrected account gets a Backfill event saying why.
"""

import frappe
from frappe import _
from frappe.utils import add_days, getdate

from clinic_network import lifecycle


def execute():
	frappe.reload_doc("clinic_network", "doctype", "clinic_lifecycle_event")
	for name in frappe.get_all("Clinic Account", pluck="name"):
		correct(frappe.get_doc("Clinic Account", name))


def correct(doc) -> bool:
	if doc.status == lifecycle.ARCHIVED and _purge_dates_after_purge(doc):
		values = {f: None for f in lifecycle.DATE_FIELDS if f != "purged_on"}
		reason = _("Lifecycle dates corrected: this clinic's data was purged before the lifecycle")
	elif doc.status == lifecycle.SUSPENDED and doc.suspended_on and not doc.past_due_since:
		suspended_on = getdate(doc.suspended_on)
		values = {
			"past_due_since": getdate(add_days(suspended_on, -lifecycle.setting("grace_days"))),
			"grace_ends_on": suspended_on,
		}
		reason = _("Lifecycle dates corrected: Past due dates added for a suspended clinic")
	else:
		return False
	frappe.db.set_value("Clinic Account", doc.name, values, update_modified=False)
	lifecycle._record(doc.name, lifecycle.BACKFILL, doc.status, doc.status, reason, "Migration")
	return True


def _purge_dates_after_purge(doc) -> bool:
	"""A clinic cancelled after its data was purged: only the first patch could do that. A clinic
	purged through the lifecycle was cancelled at least 90 days before its purge."""
	return bool(doc.purged_on and doc.cancelled_on and getdate(doc.cancelled_on) >= getdate(doc.purged_on))
