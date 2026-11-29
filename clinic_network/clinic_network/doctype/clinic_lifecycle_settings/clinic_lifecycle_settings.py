# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class ClinicLifecycleSettings(Document):
	"""Platform knobs of the Clinic Account lifecycle (specs/002 contracts/lifecycle.md)."""

	def validate(self):
		for field in ("trial_days", "grace_days"):
			if cint(self.get(field)) < 1:
				frappe.throw(_("{0} must be at least 1 day.").format(_(self.meta.get_label(field))))
		if cint(self.cancel_after_suspended_days) < 0:
			frappe.throw(
				_("{0} can't be negative.").format(_(self.meta.get_label("cancel_after_suspended_days")))
			)
