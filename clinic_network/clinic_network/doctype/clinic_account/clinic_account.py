# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network import crypto


class ClinicAccount(Document):
	def before_insert(self):
		if not self.wrapped_data_key:
			self.wrapped_data_key = crypto.new_wrapped_key(self.company)

	def on_trash(self):
		# The account holds the clinic's wrapped data key; deleting it loses the clinic's encrypted
		# data. Clinics are archived and purged through the lifecycle (Wave 2), never deleted here.
		frappe.throw(_("A Clinic Account can't be deleted."))
