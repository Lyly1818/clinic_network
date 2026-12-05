# Copyright (c) 2026, Lumen Network and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicBillingDispute(Document):
	"""A customer's dispute of a platform charge at the gateway (specs/044-paystack-disputes),
	recorded from the gateway's webhooks. The name is `<gateway>:<dispute id>`, so each of its
	events finds the same row."""

	def autoname(self):
		self.name = f"{self.gateway}:{self.dispute_id}"
