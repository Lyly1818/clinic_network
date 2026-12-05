# Copyright (c) 2026, Lumen Network and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicMessagingSettings(Document):
	"""The platform's Meta app (specs/036-messaging, contract §4; spec-a3c): the webhook's verify token
	and the app secret that signs every webhook POST. Platform-scoped, System Manager only."""
