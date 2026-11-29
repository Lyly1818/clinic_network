"""Gateway webhooks (spec 8: "Webhooks verify signatures, are idempotent, and resolve the clinic
from the payload, never from the request domain"). Contract: specs/004-billing/contracts/billing.md.
"""

import frappe
from frappe.utils import cint

from clinic_network import billing
from clinic_network.billing import gateway


# Reviewed: gateways call it without a session; nothing is read or changed before the signature
# over the exact body verifies against the secret in site config (contracts/billing.md).
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def receive() -> dict:
	"""POST /api/method/clinic_network.billing.webhook.receive. 401 unless the signature verifies."""
	return {"outcome": process(frappe.request.get_data(), frappe.request.headers)}


def process(body: bytes, headers) -> str:
	settings = billing.settings()
	adapter = gateway.get(settings.gateway, cint(settings.webhook_tolerance) or None)
	event = adapter.parse_webhook(body, headers)  # raises WebhookRejected (HTTP 401)
	return billing.apply_event(event, adapter.name)
