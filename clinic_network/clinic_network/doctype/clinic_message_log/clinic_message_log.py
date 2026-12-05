# Copyright (c) 2026, Lumen Network and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class ClinicMessageLog(Document):
	"""One message to a person of a clinic (ADR-005 §3-4; specs/036-messaging, contract §1). A
	`direct` clinic record. Only `clinic_network.messaging` writes it (send, delivery, the webhook),
	as class `all`: every other insert or save is refused, whoever makes it (Clinic Admin, System
	Manager, Administrator, REST, Desk, data import). A Clinic Admin may delete their clinic's final
	logs, as a GDPR erasure does with the admin's own permissions; a message still being delivered
	can't be deleted, or it could go out with no record (review L3). Deleting a final log frees its
	key: a caller sending with that key again sends again."""

	def validate(self):
		if not self.flags.get("clinic_messaging"):
			frappe.throw(_("Message logs are written by the platform only."), frappe.PermissionError)

	def on_trash(self):
		if self.status == "Queued" or self.in_flight:
			frappe.throw(_("A message that is still being delivered can't be deleted."))


def on_doctype_update():
	# Idempotency (ADR-005 §4): one log per clinic and key. Keyless logs store NULL, which never
	# collides in a unique index.
	frappe.db.add_unique(
		"Clinic Message Log", ["company", "idempotency_key"], constraint_name="clinic_message_key"
	)
