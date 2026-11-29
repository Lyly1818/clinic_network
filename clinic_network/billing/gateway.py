"""Payment gateway adapters for platform billing (spec 8: "Platform billing"; rules for every adapter).

An adapter creates gateway customers, hands out the hosted page where a clinic adds a card, starts
charges, and verifies and parses webhooks. Charges are asynchronous: their outcome arrives only by
webhook. Secrets are read from site config, never from the database or the repository.

Only `TestGateway` ships: a Stripe-like double for tests and staging that makes no network call.
A real provider is a subclass added to GATEWAYS by a person (specs/004-billing "Decisions for you").
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass

import frappe

PAYMENT_SUCCEEDED = "payment.succeeded"
PAYMENT_FAILED = "payment.failed"
PAYMENT_METHOD_ATTACHED = "payment_method.attached"

SECRET_KEY = "clinic_billing_webhook_secret"  # site config
ALLOW_TEST_KEY = "clinic_billing_allow_test_gateway"  # site config, staging only
DEFAULT_TOLERANCE = 300  # seconds
MAX_ID_LENGTH = 100  # the event id is part of Clinic Billing Event's name (140 characters)


class WebhookRejected(frappe.AuthenticationError):
	"""The webhook isn't provably from the gateway (signature, timestamp, secret or body). One
	generic message whatever the reason, so a caller learns nothing about which check failed."""

	def __init__(self, *args):
		super().__init__("Webhook rejected")


def test_gateway_allowed() -> bool:
	"""The Test gateway runs only on developer sites, in tests, or where a site's config says it's
	staging (`clinic_billing_allow_test_gateway`)."""
	return bool(frappe.conf.get("developer_mode") or frappe.conf.get(ALLOW_TEST_KEY) or frappe.in_test)


@dataclass(frozen=True)
class GatewayEvent:
	id: str
	type: str
	created: int
	customer: str
	invoice: str | None = None
	payment: str | None = None
	amount: int | None = None  # minor units
	currency: str | None = None
	reason: str | None = None


class Gateway:
	"""The interface every payment provider implements."""

	name = ""

	def create_customer(self, *, reference: str, name: str, email: str | None, idempotency_key: str) -> str:
		raise NotImplementedError

	def payment_method_url(self, *, customer: str, return_url: str) -> str:
		raise NotImplementedError

	def charge(
		self, *, customer: str, amount: int, currency: str, reference: str, idempotency_key: str
	) -> str:
		"""Start collecting `amount` (minor units). Returns the gateway payment id."""
		raise NotImplementedError

	def parse_webhook(self, body: bytes, headers) -> GatewayEvent:
		"""Verify and parse a webhook; raise WebhookRejected if it can't be trusted."""
		raise NotImplementedError


def webhook_secret() -> str | None:
	return frappe.conf.get(SECRET_KEY) or None


class TestGateway(Gateway):
	"""Stripe-like test double: in-memory customers and charges, HMAC-SHA256 signed webhooks.

	Signature header: ``Clinic-Billing-Signature: t=<unix seconds>,v1=<hex>`` with
	``v1 = HMAC-SHA256(secret, f"{t}.".encode() + body)``.
	"""

	name = "Test"
	HEADER = "Clinic-Billing-Signature"
	customers: dict[str, dict] = {}  # noqa: RUF012  (shared in-memory state, like a remote account)
	charges: list[dict] = []  # noqa: RUF012

	def __init__(self, tolerance: int = DEFAULT_TOLERANCE):
		self.tolerance = tolerance

	@classmethod
	def reset(cls):
		cls.customers.clear()
		cls.charges.clear()

	def create_customer(self, *, reference: str, name: str, email: str | None, idempotency_key: str) -> str:
		customer = "cus_" + hashlib.sha256(reference.encode()).hexdigest()[:16]
		self.customers.setdefault(customer, {"reference": reference, "name": name, "email": email})
		return customer

	def payment_method_url(self, *, customer: str, return_url: str) -> str:
		return f"https://gateway.test/setup/{customer}"

	def charge(
		self, *, customer: str, amount: int, currency: str, reference: str, idempotency_key: str
	) -> str:
		for charge in self.charges:
			if charge["idempotency_key"] == idempotency_key:
				return charge["payment"]  # the gateway returns the first charge for a repeated key
		payment = "pay_" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:16]
		self.charges.append(
			{
				"payment": payment,
				"customer": customer,
				"amount": amount,
				"currency": currency,
				"reference": reference,
				"idempotency_key": idempotency_key,
			}
		)
		return payment

	# --- webhooks ------------------------------------------------------------------------------

	@classmethod
	def sign(cls, body: bytes, secret: str, timestamp: int) -> str:
		digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
		return f"t={timestamp},v1={digest}"

	@classmethod
	def signed(cls, event: dict, secret: str, timestamp: int | None = None) -> tuple[bytes, dict]:
		"""(body, headers) of a webhook as the gateway would send it. For tests and staging."""
		body = json.dumps(event, separators=(",", ":")).encode()
		timestamp = int(time.time()) if timestamp is None else timestamp
		return body, {cls.HEADER: cls.sign(body, secret, timestamp), "Content-Type": "application/json"}

	def parse_webhook(self, body: bytes, headers) -> GatewayEvent:
		secret = webhook_secret()
		if not secret or not test_gateway_allowed():
			raise WebhookRejected  # no secret configured, or the Test gateway on a production site
		timestamp, signatures = _parse_signature_header(headers.get(self.HEADER))
		expected = self.sign(body, secret, timestamp).split("v1=", 1)[1].encode()
		if not any(hmac.compare_digest(expected, s) for s in signatures):
			raise WebhookRejected  # bad signature
		if abs(time.time() - timestamp) > self.tolerance:
			raise WebhookRejected  # outside the tolerance (replay window)
		return _event_from(body)


def _parse_signature_header(value) -> tuple[int, list[bytes]]:
	"""Signatures as bytes: compare_digest on a non-ASCII str raises TypeError."""
	timestamp, signatures = None, []
	for part in (value or "").split(","):
		key, _sep, item = part.strip().partition("=")
		if key == "t" and item.isascii() and item.isdigit():
			timestamp = int(item)
		elif key == "v1" and item:
			try:
				signatures.append(item.encode("utf-8"))
			except UnicodeError:
				raise WebhookRejected from None
	if timestamp is None or not signatures:
		raise WebhookRejected  # missing or malformed signature header
	return timestamp, signatures


def _event_from(body: bytes) -> GatewayEvent:
	try:
		payload = json.loads(body)
		data = payload.get("data") or {}
		event = GatewayEvent(
			id=str(payload["id"]),
			type=str(payload["type"]),
			created=_integer(payload["created"]),
			customer=str(data["customer"]),
			invoice=_text(data.get("invoice")),
			payment=_text(data.get("payment")),
			amount=None if data.get("amount") is None else _integer(data["amount"]),
			currency=_text(data.get("currency")),
			reason=_text(data.get("reason")),
		)
	except (ValueError, TypeError, KeyError, AttributeError) as e:
		raise WebhookRejected from e
	if not event.id or not event.customer or len(event.id) > MAX_ID_LENGTH:
		raise WebhookRejected
	if any(len(v or "") > 140 for v in (event.customer, event.invoice, event.payment, event.type)):
		raise WebhookRejected
	return event


def _integer(value) -> int:
	"""A JSON integer, exactly: a float or a string would be truncated or coerced."""
	if not isinstance(value, int) or isinstance(value, bool):
		raise ValueError("not an integer")
	return value


def _text(value) -> str | None:
	return None if value in (None, "") else str(value)


GATEWAYS = {TestGateway.name: TestGateway}


def get(name: str | None = None, tolerance: int | None = None) -> Gateway:
	name = name or "Test"
	if name not in GATEWAYS:
		frappe.throw(f"Unknown payment gateway {name!r}")
	return GATEWAYS[name](tolerance=tolerance or DEFAULT_TOLERANCE)
