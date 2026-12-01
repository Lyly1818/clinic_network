# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import gdpr


class ProcessingRecord(Document):
	"""The clinic's record of processing activities (GDPR Art. 30), one per clinic, pre-filled from
	the platform template at signup (spec 5.1, 7; specs/009-gdpr-records)."""

	def validate(self):
		gdpr.validate_processing_record(self)
