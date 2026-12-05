# Copyright (c) 2026, Lumen Network and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicBillingChargeAttempt(Document):
	"""One charge attempt sent to a gateway that can read it again (specs/043-paystack-lost-charge).
	The name is `<gateway>:<idempotency key>`, so a retried or concurrent job finds the same row."""

	def autoname(self):
		self.name = f"{self.gateway}:{self.idempotency_key}"
