"""The Mock provider (contract §5): records deliveries in memory; its outcomes can be set."""

from contextlib import contextmanager

import frappe

from clinic_network.messaging.providers import PermanentError, ProviderTimeout, TemporaryError

OUTCOMES = {
	"temporary": TemporaryError("503", "temporary"),
	"permanent": PermanentError("131026", "permanent"),
	"timeout": ProviderTimeout("timeout", "timed out"),
}


class MockProvider:
	def __init__(self, channel: str):
		self.channel = channel
		self.sent: list[dict] = []  # {"log", "to", "subject", "text"}
		self.outcomes: list[str] = []  # popped one per deliver: "ok", "temporary", "permanent", ...
		self.unavailable = False

	def available(self, company: str, contact: dict, template=None, language=None) -> bool:
		return not self.unavailable and bool(contact.get(self.channel))

	def deliver(self, log, contact: dict, rendered) -> str:
		outcome = self.outcomes.pop(0) if self.outcomes else "ok"
		if outcome == "crash":
			raise RuntimeError("provider crashed")
		if outcome != "ok":
			raise OUTCOMES[outcome]
		self.sent.append(
			{"log": log.name, "to": contact[self.channel], "subject": rendered.subject, "text": rendered.text}
		)
		return f"mock-{self.channel}-{len(self.sent)}"


@contextmanager
def use(*channels: str):
	"""Replace the providers of `channels` (default: both) with Mocks; yields {channel: mock}."""
	mocks = {c: MockProvider(c) for c in channels or ("whatsapp", "email")}
	previous = getattr(frappe.local, "clinic_messaging_providers", None)
	frappe.local.clinic_messaging_providers = {**(previous or {}), **mocks}
	try:
		yield mocks
	finally:
		frappe.local.clinic_messaging_providers = previous
