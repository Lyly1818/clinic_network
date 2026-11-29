# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicSignup(Document):
	"""One self-service signup and its provisioning state (specs/003-provisioning). Created by
	clinic_network.provisioning.signup and changed only by that module."""
