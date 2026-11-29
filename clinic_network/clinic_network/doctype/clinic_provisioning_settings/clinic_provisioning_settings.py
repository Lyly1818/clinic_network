# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class ClinicProvisioningSettings(Document):
	"""Platform settings of signup and domains (specs/003-provisioning data-model.md)."""

	def validate(self):
		from clinic_network import domains

		if self.platform_domain:
			self.platform_domain = domains.normalise(self.platform_domain)
			domains.validate_hostname(self.platform_domain)
		for field in ("verification_hours", "domain_claim_days"):
			if cint(self.get(field)) < 1:
				frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label(field))))
