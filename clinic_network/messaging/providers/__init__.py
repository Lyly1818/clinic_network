"""Delivery providers (specs/036-messaging, contract §5).

A provider has a `channel`, `available(company, contact, template=None, language=None) -> bool`
(contact: the recipient's resolved fields, see messaging._contact; template: a registry name) and
`deliver(log, contact, rendered) -> str` (the provider's message id). `deliver` raises one of the errors below; anything else is handled as a temporary failure.
Errors carry a `code` and a short `text` from the provider, never message content.

Email, WhatsApp (frappe_whatsapp; spec-a3b) and Mock.
"""

import frappe


class DeliveryError(Exception):
	def __init__(self, code: str = "", text: str = ""):
		super().__init__(f"{code} {text}".strip())
		self.code, self.text = code, text


class TemporaryError(DeliveryError):
	"""Retried after 1, 5 and 30 minutes (4 attempts in all)."""


class PermanentError(DeliveryError):
	"""Not retried; a WhatsApp send the caller didn't pin to WhatsApp falls back to email once."""


class ProviderTimeout(DeliveryError):
	"""The message may have gone: not retried (contract §8, decision 4)."""


def get(channel: str):
	"""The provider for `channel`. Tests replace providers for the current request or job only
	(`frappe.local`), through `mock.use`."""
	replaced = getattr(frappe.local, "clinic_messaging_providers", None) or {}
	if channel in replaced:
		return replaced[channel]
	if channel == "email":
		from clinic_network.messaging.providers.email import EmailProvider

		return EmailProvider()
	if channel == "whatsapp":
		from clinic_network.messaging.providers.whatsapp import WhatsAppProvider

		return WhatsAppProvider()
	raise ValueError(f"Unknown channel {channel!r}")
