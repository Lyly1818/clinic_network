# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network import domains
from clinic_network.tenancy import normalise_host


class ClinicDomain(Document):
	def autoname(self):
		self.domain = normalise_host(self.domain)
		self.name = self.domain

	def validate(self):
		self.domain = normalise_host(self.domain)
		# host name syntax, platform domain and reserved labels, company immutable (specs/003)
		domains.validate_clinic_domain(self)
		if self.is_primary and frappe.db.exists(
			"Clinic Domain",
			{"company": self.company, "is_primary": 1, "name": ["!=", self.name]},
		):
			frappe.throw(_("{0} already has a primary domain.").format(self.company))

	def on_update(self):
		# a verified domain of the clinic's own that nobody claimed (created by hand) gets its claim
		domains.ensure_claim(self)
