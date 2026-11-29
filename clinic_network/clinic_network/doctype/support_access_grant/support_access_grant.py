# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class SupportAccessGrant(Document):
	"""A platform user's temporary, clinic-approved access to one clinic (spec 3.5, 5.1, 7).
	Written only by clinic_network.support_access: a grant's approval can't be forged by saving it."""

	def validate(self):
		if not self.flags.get("from_support_access"):
			frappe.throw(
				_("Support Access Grants are changed through support access requests only."),
				frappe.PermissionError,
			)

	def on_trash(self):
		frappe.throw(_("Support Access Grants can't be deleted."), frappe.PermissionError)
