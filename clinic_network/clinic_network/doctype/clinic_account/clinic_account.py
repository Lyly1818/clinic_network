# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network import crypto, lifecycle
from clinic_network.billing import plans


class ClinicAccount(Document):
	def before_insert(self):
		if not self.wrapped_data_key:
			self.wrapped_data_key = crypto.new_wrapped_key(self.company)

	def onload(self):
		self.set_onload("allowed_next", lifecycle.allowed_next(self.status) if self.status else ())

	def validate(self):
		# the plan fields change only through billing (A1a), before the lifecycle reads the plan's trial
		plans.guard_account(self)
		# status and lifecycle dates change only through clinic_network.lifecycle (spec 3.6)
		lifecycle.guard(self)

	def after_insert(self):
		lifecycle.record_creation(self)

	def on_update(self):
		plans.clear_feature_cache()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		# db_set skips validate (and so lifecycle.guard); lifecycle.py itself never calls it
		fields = fieldname.keys() if isinstance(fieldname, dict) else [fieldname]
		if set(fields) & set(lifecycle.LIFECYCLE_FIELDS) and not self.flags.get("lifecycle_change"):
			frappe.throw(
				_("A clinic's status and lifecycle dates change only through the lifecycle (Change Status)."),
				frappe.PermissionError,
			)
		plans.refuse_db_set(self, fields)
		return super().db_set(fieldname, value, *args, **kwargs)

	def on_trash(self):
		# The account holds the clinic's wrapped data key; deleting it loses the clinic's encrypted
		# data. Clinics are cancelled, archived and purged through the lifecycle, never deleted here.
		frappe.throw(_("A Clinic Account can't be deleted."))
