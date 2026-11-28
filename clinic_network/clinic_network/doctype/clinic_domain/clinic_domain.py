# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network.tenancy import normalise_host


class ClinicDomain(Document):
	def autoname(self):
		self.domain = normalise_host(self.domain)
		self.name = self.domain

	def validate(self):
		self.domain = normalise_host(self.domain)
		if not self.domain or "." not in self.domain:
			frappe.throw(_("Enter a host name such as clinic-a.example.com."))
		if self.is_primary and frappe.db.exists(
			"Clinic Domain",
			{"company": self.company, "is_primary": 1, "name": ["!=", self.name]},
		):
			frappe.throw(_("{0} already has a primary domain.").format(self.company))
