# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

# ERPNext's regional setups define the same Custom Fields differently for these pairs of countries
# (tax_rate, is_zero_rated): each Company insert of one rewrites the other's definition, a schema
# change in the middle of provisioning. Pinned against upstream by test_provisioning.
CONFLICTING_REGIONS = frozenset(
	{
		frozenset({"Italy", "United Arab Emirates"}),
		frozenset({"South Africa", "United Arab Emirates"}),
	}
)


class ClinicProvisioningSettings(Document):
	"""Platform settings of signup and domains (specs/003-provisioning data-model.md)."""

	def validate(self):
		from clinic_network import domains

		if self.platform_domain:
			self.platform_domain = domains.normalise(self.platform_domain)
			domains.validate_hostname(self.platform_domain)
		before = self.get_doc_before_save()
		old = domains.normalise(before.platform_domain) if before else ""
		if old and old != (self.platform_domain or ""):
			# Every clinic's subdomain under it would count as the clinic's own domain from then on:
			# no activation or support access there, and a verification record asked of each.
			if frappe.db.exists("Clinic Domain", {"domain": ["like", f"%.{old}"]}):
				frappe.throw(
					_(
						"Clinics have addresses under {0}: the platform domain can't be changed or cleared."
					).format(old)
				)
		for field in ("verification_hours", "domain_claim_days", "activation_days"):
			if cint(self.get(field)) < 1:
				frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label(field))))
		for country in (self.signup_countries or "").splitlines():
			if country.strip() and not frappe.db.exists("Country", country.strip()):
				frappe.throw(_("Unknown country {0}").format(frappe.bold(country.strip())))

		open_countries = {c.strip() for c in (self.signup_countries or "").splitlines()}
		for pair in CONFLICTING_REGIONS:
			if pair <= open_countries:
				first, second = sorted(pair)
				frappe.throw(
					_(
						"{0} and {1} can't be open together: ERPNext's regional setups for them conflict."
					).format(first, second)
				)

	def on_update(self):
		if self.has_value_changed("signup_countries"):
			from clinic_network import provisioning

			# schema for the newly opened countries now, never inside a clinic's build
			provisioning.ensure_regional_fields()
