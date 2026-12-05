"""Gateway webhooks (spec 8: "Webhooks verify signatures, are idempotent, and resolve the clinic
from the payload, never from the request domain"). Contract: specs/004-billing/contracts/billing.md.
"""

import frappe
from frappe.utils import cint

from clinic_network import billing
from clinic_network.billing import gateway
from clinic_network.transaction import TransactionLost


# Reviewed: gateways call it without a session; nothing is read or changed before the signature
# over the exact body verifies against the secret in site config (contracts/billing.md).
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def receive() -> dict:
	"""POST /api/method/clinic_network.billing.webhook.receive. 401 unless the signature verifies."""
	return {"outcome": process_with_retry(frappe.request.get_data(), frappe.request.headers)}


# MariaDB errors that mean "start the transaction again": record changed since the transaction's
# snapshot (snapshot isolation, MariaDB 11.6+), deadlock. Not a lock wait timeout: it already
# waited innodb_lock_wait_timeout (50 s by default), and three of those would outlast the
# gateway's own timeout; the gateway retries a 500 later instead.
RETRYABLE = frozenset({1020, 1213})
ATTEMPTS = 3


def process_with_retry(body: bytes, headers) -> str:
	"""Process a webhook in its own transaction, restarting it when the database asks to.

	A webhook's first reads take the transaction's snapshot before it waits for the clinic's
	lock; if a concurrent webhook for the same clinic commits meanwhile, MariaDB refuses the
	locking reads that follow (error 1020). A fresh transaction reads the latest rows. The
	request has written nothing before this, so rolling back loses nothing; the failed
	attempt's messages are dropped too, so they don't reach the gateway."""
	for attempt in range(1, ATTEMPTS + 1):
		try:
			return process(body, headers)
		except Exception as e:
			if attempt == ATTEMPTS or not retryable(e):
				raise
			frappe.db.rollback()
			frappe.clear_messages()


def retryable(error: BaseException | None) -> bool:
	"""A deadlock surfaces as transaction.TransactionLost (atomic() found its savepoint gone, and
	outside a doc event has already rolled back); a changed record as the database error itself."""
	return isinstance(error, TransactionLost) or billing.db_error_code(error) in RETRYABLE


def process(body: bytes, headers) -> str:
	settings = billing.settings()
	# The adapter whose signature header the webhook carries, among the gateways in use: the
	# settings', their plan rows' and the clinics' own (a clinic keeps its gateway when a row moves on).
	names = {
		settings.gateway,
		*(row.gateway for row in settings.get("plans") or []),
		*frappe.get_all(billing.PROFILE, fields=["gateway"], distinct=True, pluck="gateway"),
	} - {None, ""}
	adapter = gateway.for_webhook(headers, names, cint(settings.webhook_tolerance) or None)
	event = adapter.parse_webhook(body, headers)  # raises WebhookRejected (HTTP 401)
	return billing.apply_event(event, adapter.name)
