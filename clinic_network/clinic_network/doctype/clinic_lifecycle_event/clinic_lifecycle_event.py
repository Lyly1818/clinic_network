# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class ClinicLifecycleEvent(Document):
	"""One Clinic Account transition, purge notice or purge (append-only; written by
	clinic_network.lifecycle). Other features react with doc_events after_insert."""

	def before_insert(self):
		# Only the lifecycle records events, and the server sets who and when: a backdated purge
		# notice must never be able to unlock an early purge.
		if not self.flags.get("from_lifecycle"):
			frappe.throw(
				_("Clinic Lifecycle Events are recorded by the lifecycle only."), frappe.PermissionError
			)
		self.user = frappe.session.user
		self.timestamp = now_datetime()
