# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt


class ClinicBillingSettings(Document):
	"""Platform billing: who invoices the clinics, at what price, through which gateway
	(specs/004-billing data-model.md). The webhook secret lives in site config, not here."""

	def validate(self):
		if flt(self.monthly_price) <= 0:
			frappe.throw(_("The monthly price must be above zero."))
		if not 30 <= cint(self.webhook_tolerance) <= 3600:
			frappe.throw(_("The webhook tolerance must be between 30 and 3600 seconds."))
		if not self.platform_company:
			return
		if frappe.db.exists("Clinic Account", {"company": self.platform_company}):
			frappe.throw(_("The platform Company can't be a clinic."))
		company_currency = frappe.get_cached_value("Company", self.platform_company, "default_currency")
		if self.currency and company_currency and self.currency != company_currency:
			frappe.throw(_("Invoices are in the platform Company's currency ({0}).").format(company_currency))

	def on_update(self):
		if self.enabled and self.platform_company:
			from clinic_network import billing

			billing.ensure_plan(self)
