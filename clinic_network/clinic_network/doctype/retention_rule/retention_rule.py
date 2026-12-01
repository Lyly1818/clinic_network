# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document

from clinic_network import gdpr


class RetentionRule(Document):
	"""How long the clinic must keep one kind of record (spec 5.1, 7 "Local law";
	specs/009-gdpr-records). Read by erasure and by the purge notices."""

	def validate(self):
		gdpr.validate_rule(self)
