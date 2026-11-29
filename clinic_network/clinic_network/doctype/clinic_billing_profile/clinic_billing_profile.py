# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicBillingProfile(Document):
	"""A clinic's billing at the platform: Customer, Subscription, gateway customer and the last
	payment event applied (ordering). Written by clinic_network.billing only."""
