# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicStaffInvite(Document):
	"""One invitation of one email to one clinic (specs/011-staff-invites). Created and changed only
	by clinic_network.staff; nothing exists for the invitee until the link is used."""

	pass
