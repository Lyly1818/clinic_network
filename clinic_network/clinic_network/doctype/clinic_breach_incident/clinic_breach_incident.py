# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import gdpr


class ClinicBreachIncident(Document):
	"""A breach found by the platform, affecting one or more clinics (spec 7 "Breaches";
	specs/009-gdpr-records). gdpr.notify_breach gives each clinic its own Breach Record."""

	def validate(self):
		gdpr.validate_incident(self)
