# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import countries


class ClinicCountryProfile(Document):
	"""The legal values a clinic in one country inherits (specs/037-za-country). Platform only."""

	def validate(self):
		countries.validate_profile(self)
