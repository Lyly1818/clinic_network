# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import gdpr


class BreachRecord(Document):
	"""A personal data breach as it concerns one clinic (spec 5.1, 7; specs/009-gdpr-records): the
	clinic's own, or made by the platform for each clinic of a Clinic Breach Incident."""

	def validate(self):
		gdpr.validate_breach(self)
