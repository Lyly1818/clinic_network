# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicSignup(Document):
	"""One self-service signup and its provisioning state (specs/003-provisioning). Created by
	clinic_network.provisioning.signup and changed only by that module."""

	def onload(self):
		from clinic_network import provisioning

		# for the Resend Activation Link button: until the admin has a password, whatever
		# activated_on says (the link may have been used and Frappe's set-password key lapsed)
		self.set_onload("awaits_activation", provisioning.awaits_activation(self))
