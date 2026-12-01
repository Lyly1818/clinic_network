# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import gdpr


class DataSubjectRequest(Document):
	"""A data subject's request to the clinic (spec 5.1, 7; specs/009-gdpr-records). Due 30 days
	after receipt; system fields are set only by clinic_network.gdpr."""

	def validate(self):
		gdpr.validate_request(self)

	def on_update(self):
		gdpr.after_request_saved(self)
