# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class ClinicDirectoryConsent(Document):
	"""A practitioner's consent to be listed in the public directory (specs/007-directory, FR-008).
	A `direct` clinic record. Only `directory.give_consent` and `directory.withdraw_consent`, acting
	for the practitioner's own user, write it: every other insert or save is refused, whoever makes
	it (Clinic Admin, System Manager, Administrator, REST, Desk, data import)."""

	def validate(self):
		if not self.flags.get("directory_consent"):
			frappe.throw(
				_("Only the provider can give or withdraw their own consent."), frappe.PermissionError
			)
