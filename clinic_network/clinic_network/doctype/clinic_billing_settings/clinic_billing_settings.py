# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt
from frappe.utils.number_format import NumberFormat


class ClinicBillingSettings(Document):
	"""Platform billing: who invoices the clinics, at what price, through which gateway
	(specs/004-billing data-model.md). The webhook secret lives in site config, not here."""

	def validate(self):
		from clinic_network.billing import plans

		# Before the plan rows (A1a), the one price; afterwards each row has its own.
		if not self.get("plans") and flt(self.monthly_price) <= 0:
			frappe.throw(_("The monthly price must be above zero."))
		if not 30 <= cint(self.webhook_tolerance) <= 3600:
			frappe.throw(_("The webhook tolerance must be between 30 and 3600 seconds."))
		self.validate_currency()
		plans.validate_settings(self)
		if self.platform_company:
			self.validate_platform_company()
		if self.enabled:
			self.validate_enabling()

	def validate_currency(self):
		"""Gateway amounts are sent in cents (x100): only currencies with two decimal places."""
		if not self.currency:
			return
		fraction_units, number_format = frappe.get_cached_value(
			"Currency", self.currency, ["fraction_units", "number_format"]
		)
		try:
			precision = NumberFormat.from_string(number_format or "#,###.##").precision
		except KeyError:
			precision = None
		if cint(fraction_units) != 100 or precision != 2:
			frappe.throw(_("Billing supports only currencies with two decimal places."))

	def validate_platform_company(self):
		if frappe.db.exists("Clinic Account", {"company": self.platform_company}):
			frappe.throw(_("The platform Company can't be a clinic."))
		company_currency = frappe.get_cached_value("Company", self.platform_company, "default_currency")
		if self.currency and company_currency and self.currency != company_currency:
			frappe.throw(_("Invoices are in the platform Company's currency ({0}).").format(company_currency))
		for field, doctype in (
			("deposit_account", "Account"),
			("sales_tax_template", "Sales Taxes and Charges Template"),
		):
			value = self.get(field)
			if value and frappe.db.get_value(doctype, value, "company") != self.platform_company:
				frappe.throw(
					_("{0} must belong to the platform Company.").format(_(self.meta.get_label(field)))
				)

	def validate_enabling(self):
		from clinic_network.billing import gateway

		if not self.platform_company:
			frappe.throw(_("Set the platform Company before enabling billing."))
		# ERPNext would cancel an unpaid Subscription by itself; the lifecycle decides instead.
		if cint(frappe.db.get_single_value("Subscription Settings", "cancel_after_grace")):
			frappe.throw(
				_("Turn off Subscription Settings > Cancel After Grace Period before enabling billing.")
			)
		if gateway.test_gateway_allowed():
			return
		# A new clinic's gateway is its plan row's, so a paid row on Test is refused as the settings are.
		on_test = [
			r.plan_code
			for r in self.get("plans") or []
			if r.gateway == gateway.TestGateway.name and flt(r.monthly_price) > 0
		]
		if self.gateway == gateway.TestGateway.name or on_test:
			frappe.throw(_("The Test gateway is for developer and staging sites only."))

	def on_update(self):
		from clinic_network import billing
		from clinic_network.billing import plans

		if self.enabled and self.platform_company:
			billing.ensure_plans(self)
		plans.clear_feature_cache()
