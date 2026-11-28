# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import crypto


class ClinicAccount(Document):
	def before_insert(self):
		if not self.wrapped_data_key:
			self.wrapped_data_key = crypto.new_wrapped_key(self.company)
