# Copyright (c) 2026, Lumen Network and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class ClinicInboundMessage(Document):
	"""A client's WhatsApp message to a clinic (specs/036-messaging, contract §4; spec-a3c). A `direct`
	clinic record, written only by the webhook and its hand-off job (`clinic_network.messaging`), as
	class `all`. The text is encrypted for the clinic; the clinic's practitioners and admins read it
	on /clinic-inbound-message. A Clinic Admin may delete it (an erasure, through `patient`), with its
	WhatsApp Message row."""

	def validate(self):
		if not self.flags.get("clinic_messaging"):
			frappe.throw(_("Inbound messages are written by the platform only."), frappe.PermissionError)

	def on_trash(self):
		from clinic_network.messaging import inbound

		inbound.delete_whatsapp_row(self.name)


def on_doctype_update():
	# Idempotency (contract §4, review M2): Meta redelivers; one row per clinic and wamid.
	frappe.db.add_unique(
		"Clinic Inbound Message", ["company", "wamid"], constraint_name="clinic_inbound_wamid"
	)
