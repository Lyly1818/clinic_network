# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicBillingEvent(Document):
	"""One gateway webhook event and what billing did with it (append-only). The name is
	`<gateway>:<event id>`, so the primary key deduplicates deliveries."""

	def autoname(self):
		self.name = f"{self.gateway}:{self.event_id}"
