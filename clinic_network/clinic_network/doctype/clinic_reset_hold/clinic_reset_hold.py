# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicResetHold(Document):
	"""A clinic's own domain that was withdrawn because it stopped verifying: its mail may be in
	other hands (specs/003-provisioning). While this record exists, no set-password link is made
	or accepted for users whose address is on the domain (clinic_network.passwords). Created only
	by clinic_network.domains; a Platform Admin deletes it once the addresses are confirmed."""
