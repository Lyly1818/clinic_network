# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicAuthCode(Document):
	"""A sign-in code sent to a clinic's portal client (specs/050-code-sign-in). Holds only keyed
	hashes of the client's identifier and of the code; created and changed only by
	clinic_network.auth.code. Platform scope: no clinic member reads it."""

	pass
