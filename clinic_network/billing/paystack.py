"""Paystack, the ZAR provider of platform billing (A1d; specs/034-solo-plans/a1d-paystack.md).

Lumen's one Paystack account bills each paid clinic's card. Paystack keeps a card only after a
first successful charge, so adding a card is a **card check**: a charge of Paystack's recommended
minimum, refunded once its `charge.success` webhook has stored the card's authorization. Invoices
are then charged with Charge Authorization, whose answer is already final for most cards.

Secrets come from site config only: `paystack_secret_key` (API) and `paystack_webhook_secret` (the
webhook signing secret, `whsec_...`). Webhooks must carry `Paystack-Signature`; the legacy
`x-paystack-signature` has no timestamp, so a captured event could be replayed: not accepted.
"""

import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime
from urllib.parse import quote

import frappe
import requests
from frappe import _

from clinic_network import crypto
from clinic_network.billing import gateway
from clinic_network.billing.gateway import (
	DISPUTE_OPENED,
	DISPUTE_REMINDER,
	DISPUTE_RESOLVED,
	MAX_ID_LENGTH,
	PAYMENT_FAILED,
	PAYMENT_METHOD_ATTACHED,
	PAYMENT_SUCCEEDED,
	Charge,
	GatewayEvent,
	WebhookRejected,
)

BASE_URL = "https://api.paystack.co"
SECRET_KEY = "paystack_secret_key"  # site config
WEBHOOK_SECRET_KEY = "paystack_webhook_secret"  # site config
TIMEOUT = 30  # seconds, per call
CARD_CHECK = "card_check"  # metadata.purpose of the card check
INVOICE = "invoice"  # metadata.purpose of an invoice's charge
# Paystack's recommended minimum first charge, in subunits (Recurring Charges, "Minimum charge amount")
CARD_CHECK_AMOUNTS = {"ZAR": 100, "USD": 200, "NGN": 5000, "GHS": 10, "KES": 300}
# Paystack's dispute webhooks (specs/044); `data` is the Dispute API's dispute object
DISPUTE_EVENTS = {
	"charge.dispute.create": DISPUTE_OPENED,
	"charge.dispute.remind": DISPUTE_REMINDER,
	"charge.dispute.resolve": DISPUTE_RESOLVED,
}


class PaystackError(gateway.GatewayError):
	"""A refused or failed API call. Carries Paystack's message, never the request or the key."""

	def __init__(self, http_status: int | None = None, message: str | None = None):
		self.http_status = http_status
		self.paystack_message = message or ""
		super().__init__(
			_("Paystack refused the request ({0}): {1}").format(http_status, self.paystack_message)
		)

	@property
	def duplicate_reference(self) -> bool:
		return self.http_status == 400 and "duplicate" in self.paystack_message.lower()

	@property
	def not_found(self) -> bool:
		"""Verify's answer for a reference Paystack has no transaction for."""
		return self.http_status in (400, 404) and "not found" in self.paystack_message.lower()


class PaystackNotThisCharge(PaystackError, gateway.NotThisCharge):
	"""A transaction found by reference that isn't this clinic's charge of this invoice."""


@gateway.register
class PaystackGateway(gateway.Gateway):
	name = "Paystack"
	HEADER = "Paystack-Signature"
	needs_payment_method = True
	can_verify = True

	def __init__(self, tolerance: int = gateway.DEFAULT_TOLERANCE):
		self.tolerance = tolerance

	# --- API -----------------------------------------------------------------------------------

	def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
		"""One API call; Paystack's `data`. Raises PaystackError for any refusal (`status` false or
		an HTTP error), and before sending anything if no secret key is configured."""
		key = frappe.conf.get(SECRET_KEY)
		if not key:
			raise PaystackError(None, "no secret key in site config")
		try:
			response = requests.request(
				method,
				BASE_URL + path,
				json=payload,
				headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
				timeout=TIMEOUT,
			)
		except requests.RequestException as e:
			raise PaystackError(None, type(e).__name__) from None  # the message may hold the URL only
		try:
			body = response.json()
		except ValueError:
			body = {}
		if response.status_code >= 400 or not isinstance(body, dict) or not body.get("status"):
			message = body.get("message") if isinstance(body, dict) else None
			raise PaystackError(response.status_code, str(message or ""))
		return body.get("data") or {}

	def create_customer(self, *, reference: str, name: str, email: str | None, idempotency_key: str) -> str:
		if not email:
			frappe.throw(_("Paystack needs the clinic's email address: set the account's primary contact."))
		data = self._request("POST", "/customer", {"email": email, "metadata": {"clinic": reference}})
		return str(data["customer_code"])

	def payment_method_url(self, *, customer: str, return_url: str, currency: str | None = None) -> str:
		"""Paystack's checkout for the card check, in the clinic's billing currency."""
		amount = CARD_CHECK_AMOUNTS.get((currency or "").upper())
		if not amount:
			frappe.throw(_("Paystack can't check a card in {0}.").format(currency))
		email = self._request("GET", f"/customer/{quote(customer, safe='')}")["email"]
		data = self._request(
			"POST",
			"/transaction/initialize",
			{
				"email": email,
				"amount": str(amount),
				"currency": currency.upper(),
				"channels": ["card"],
				"callback_url": return_url,
				"reference": "cn-chk-" + secrets.token_hex(12),
				"metadata": json.dumps({"purpose": CARD_CHECK, "customer": customer}),
			},
		)
		return str(data["authorization_url"])

	def charge(
		self,
		*,
		customer: str,
		amount: int,
		currency: str,
		reference: str,
		idempotency_key: str,
		payment_method_secret: str | None = None,
	) -> Charge:
		# "authorization" in the name: Frappe masks it in a traceback's variables (developer mode)
		authorization = _card(payment_method_secret)
		ref = transaction_reference(idempotency_key)
		try:
			data = self._request(
				"POST",
				"/transaction/charge_authorization",
				{
					"authorization_code": authorization["authorization_code"],
					"email": authorization["email"],  # only the email the card was saved with can charge it
					"amount": str(amount),
					"currency": currency,
					"reference": ref,
					"metadata": json.dumps({"purpose": INVOICE, "invoice": reference}),
				},
			)
		except PaystackError as e:
			if not e.duplicate_reference:
				raise
			# A retried job: the first attempt's transaction, never a second charge. Booked only if
			# it is this clinic's charge of this invoice.
			data = self._request("GET", f"/transaction/verify/{quote(ref, safe='')}")
			_check_ours(data, customer, reference)
			_another_card_answered(data, authorization, reference, ref)
		return Charge(ref, _answer_event(data, customer, reference, ref))

	def payment_reference(self, idempotency_key: str) -> str:
		return transaction_reference(idempotency_key)

	def verify(
		self, *, customer: str, invoice: str, idempotency_key: str, payment: str | None
	) -> gateway.Verified:
		"""Verify Transaction for the attempt's reference (specs/043): a GET, never a charge. The
		recorded reference must be the one this site makes for the key: after a restore with another
		master key, asking for the new one would read "not found" for a card that was charged."""
		ref = transaction_reference(idempotency_key)
		if payment != ref:
			raise PaystackNotThisCharge(None, "the recorded reference isn't this site's for the attempt")
		try:
			data = self._request("GET", f"/transaction/verify/{quote(ref, safe='')}")
		except PaystackError as e:
			if e.not_found:
				return gateway.Verified(found=False)
			raise
		_check_ours(data, customer, invoice)
		return gateway.Verified(found=True, event=_answer_event(data, customer, invoice, ref))

	def refund(self, *, payment: str, idempotency_key: str) -> None:
		reference = "cnr-" + _keyed_hash(idempotency_key)
		try:
			self._request("POST", "/refund", {"transaction": payment, "reference": reference})
		except PaystackError as e:
			if not e.duplicate_reference:
				raise  # a repeated reference: this refund was already made (a retried job)

	# --- webhooks ------------------------------------------------------------------------------

	@classmethod
	def sign(cls, body: bytes, secret: str, timestamp: int, key_id: str = "whk_test") -> str:
		digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha512).hexdigest()
		return f"t={timestamp},v1={key_id}:{digest}"

	@classmethod
	def signed(cls, event: dict, secret: str, timestamp: int | None = None) -> tuple[bytes, dict]:
		"""(body, headers) of a webhook as Paystack sends it. For tests and staging."""
		body = json.dumps(event, separators=(",", ":")).encode()
		timestamp = int(time.time()) if timestamp is None else timestamp
		return body, {cls.HEADER: cls.sign(body, secret, timestamp), "Content-Type": "application/json"}

	def parse_webhook(self, body: bytes, headers) -> GatewayEvent:
		secret = frappe.conf.get(WEBHOOK_SECRET_KEY)
		if not secret:
			raise WebhookRejected  # no signing secret configured
		timestamp, signatures = _signature_header(headers.get(self.HEADER))
		expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha512).hexdigest()
		if not any(hmac.compare_digest(expected.encode(), s) for s in signatures):
			raise WebhookRejected  # bad signature
		if abs(time.time() - timestamp) > self.tolerance:
			raise WebhookRejected  # outside the tolerance (replay window)
		try:
			return _event_from(json.loads(body), timestamp)
		except (ValueError, TypeError, KeyError, AttributeError) as e:
			raise WebhookRejected from e


def transaction_reference(idempotency_key: str) -> str:
	"""A Paystack reference (letters, digits, `-`, `.`, `=`) that is the same for the same key on
	this site, and not on another site sharing the Paystack account (same invoice names)."""
	return "cn-" + _keyed_hash(idempotency_key)


def _keyed_hash(value: str) -> str:
	key = crypto.derived_key("paystack-reference")  # from this site's master key
	return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:40]


def _check_ours(data: dict, customer: str, invoice: str) -> None:
	"""Refuse a transaction found by reference that isn't this clinic's charge of this invoice."""
	owner = data.get("customer") if isinstance(data.get("customer"), dict) else {}
	if owner.get("customer_code") != customer or _metadata(data.get("metadata")).get("invoice") != invoice:
		raise PaystackNotThisCharge(None, "the transaction with this reference is not this invoice's charge")


def _another_card_answered(data: dict, authorization: dict, invoice: str, reference: str) -> None:
	"""The transaction found for a re-sent reference was made with another card (review of 047, I1:
	the earlier card's call was still in flight when the new card's job read it). Its answer is
	applied as usual; a decline means the card just added wasn't charged, so a person is told."""
	used = data.get("authorization") if isinstance(data.get("authorization"), dict) else {}
	if data.get("status") == "success" or used.get("authorization_code") in (
		None,
		authorization["authorization_code"],
	):
		return
	frappe.log_error(
		title=_("Clinic billing: a new card wasn't charged"),
		message=_(
			"Invoice {0}: Paystack payment {1} was made with an earlier card while the new card's charge "
			"was being sent, so the new card wasn't charged. Charge the invoice again (adding the card "
			"again queues it) or book the payment by hand."
		).format(invoice, reference),
		reference_doctype="Sales Invoice",
		reference_name=invoice,
	)


def _card(payment_method_secret: str | None) -> dict:
	try:
		authorization = json.loads(payment_method_secret or "")
		if authorization.get("authorization_code") and authorization.get("email"):
			return authorization
	except ValueError, AttributeError:
		pass
	frappe.throw(_("No card on file for Paystack."))


def _signature_header(value) -> tuple[int, list[bytes]]:
	"""`t=<unix>,v1=<key id>:<hex>[,v1=...]`: the timestamp and every signature, as bytes."""
	timestamp, signatures = None, []
	for part in (value or "").split(","):
		key, _sep, item = part.strip().partition("=")
		if key == "t":
			if timestamp is not None or not (item.isascii() and item.isdigit()):
				raise WebhookRejected
			timestamp = int(item)
		elif key == "v1":
			_kid, colon, digest = item.partition(":")
			if colon and digest.isascii() and len(digest) == 128:
				signatures.append(digest.encode())
	if timestamp is None or not signatures:
		raise WebhookRejected  # missing or malformed signature header
	return timestamp, signatures


def _metadata(value) -> dict:
	"""Paystack's metadata: an object, a JSON string, or empty (0, "", null)."""
	if isinstance(value, dict):
		return value
	if isinstance(value, str) and value.strip():
		try:
			parsed = json.loads(value)
		except ValueError:
			return {}
		return parsed if isinstance(parsed, dict) else {}
	return {}


def _epoch(value, default: int) -> int:
	try:
		return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
	except TypeError, ValueError:
		return default


def _integer(value) -> int | None:
	if value is None:
		return None
	if not isinstance(value, int) or isinstance(value, bool):
		raise ValueError("not an integer")
	return value


def _is_integer(value) -> bool:
	return isinstance(value, int) and not isinstance(value, bool)


def _text(value) -> str | None:
	return None if value in (None, "") else str(value)


def _event_from(payload: dict, timestamp: int) -> GatewayEvent:
	name = str(payload["event"])
	data = payload.get("data") or {}
	if not isinstance(data, dict):
		raise ValueError("data is not an object")
	customer_data = data.get("customer") if isinstance(data.get("customer"), dict) else {}
	customer = _text(customer_data.get("customer_code")) or ""
	metadata = _metadata(data.get("metadata"))
	data_id = data.get("id")
	event_id = (
		f"{name}:{data_id}"
		if data_id not in (None, "")
		else f"{name}:{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]}"
	)
	values = {
		"id": event_id,
		"type": name,  # recorded as ignored unless mapped below
		"created": _epoch(data.get("paid_at") or data.get("created_at"), timestamp),
		"customer": customer,
		"payment": _text(data.get("reference")),
		"amount": _integer(data.get("amount")),
		"currency": _text(data.get("currency")),
		"reason": _text(data.get("gateway_response")),
	}
	if name == "charge.success" and metadata.get("purpose") == CARD_CHECK:
		values.update(type=PAYMENT_METHOD_ATTACHED, refund_payment=values["payment"], **_saved_card(data))
	elif name == "charge.success":
		values.update(type=PAYMENT_SUCCEEDED, invoice=_text(metadata.get("invoice")))
	elif name == "charge.failed":
		values.update(type=PAYMENT_FAILED, invoice=_text(metadata.get("invoice")))
	elif name in DISPUTE_EVENTS:
		values.update(_dispute(name, data, timestamp))
	event = GatewayEvent(**values)
	if len(event.id) > MAX_ID_LENGTH or any(
		len(v or "") > 140
		for v in (
			event.customer,
			event.invoice,
			event.payment,
			event.type,
			event.dispute,
			event.dispute_status,
			event.dispute_resolution,
			event.dispute_category,
			event.currency,
		)
	):
		raise ValueError("value too long")
	return event


def _dispute(name: str, data: dict, timestamp: int) -> dict:
	"""A dispute event: the disputed charge (its reference and our invoice from its metadata), the
	amount in dispute, and the dispute's own state. Never the card or the card holder's details.
	A reminder's id carries the day it was signed: each day's reminder is told once, while
	Paystack's retries of it stay duplicates."""
	if data.get("id") in (None, "") or len(str(data["id"])) > 120:  # name `Paystack:<id>`, 140 at most
		raise ValueError("a dispute without a usable id")
	transaction = data.get("transaction") if isinstance(data.get("transaction"), dict) else {}
	event_id = f"{name}:{data['id']}"
	if name == "charge.dispute.remind":
		event_id += ":" + datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d")
	due = data.get("dueAt") or data.get("due_at")
	return {
		"id": event_id,
		"type": DISPUTE_EVENTS[name],
		"invoice": _text(_metadata(transaction.get("metadata")).get("invoice")),
		"payment": _text(transaction.get("reference") or data.get("transaction_reference")),
		# shown to a person, never booked: an amount that can't be read is "not given", not a forgery
		"amount": data["refund_amount"] if _is_integer(data.get("refund_amount")) else None,
		"currency": _text(data.get("currency") or transaction.get("currency")),
		"reason": _text(data.get("category")),
		"dispute": str(data["id"]),
		"dispute_status": _text(data.get("status")),
		"dispute_resolution": _text(data.get("resolution")),
		"dispute_category": _text(data.get("category")),
		"respond_by": _epoch(due, None) if due else None,
	}


def _saved_card(data: dict) -> dict:
	"""The card's authorization, if Paystack says it can be charged again; else nothing is kept."""
	authorization = data.get("authorization") if isinstance(data.get("authorization"), dict) else {}
	email = (data.get("customer") or {}).get("email") if isinstance(data.get("customer"), dict) else None
	if authorization.get("reusable") is not True or authorization.get("channel", "card") != "card":
		return {}
	if not email or not authorization.get("authorization_code"):
		return {}
	brand = (authorization.get("brand") or authorization.get("card_type") or "card").strip()
	label = f"{brand} {authorization.get('last4') or ''}"
	saved = {"authorization_code": authorization["authorization_code"], "email": email}
	if _text(data.get("reference")):
		# Which card check saved it: each card add is told apart (specs/047), even for the same card,
		# whose authorization Paystack may give again. Not sent with a charge.
		saved["card_check"] = str(data["reference"])
	return {
		"payment_method": json.dumps(saved),
		"payment_method_label": label.strip()[:140],
	}


def _answer_event(data: dict, customer: str, invoice: str, reference: str) -> GatewayEvent | None:
	"""The charge's outcome from Charge Authorization's (or Verify's) answer, as the webhook would
	report it (same event id). None while Paystack is still processing."""
	status = data.get("status")
	if status not in ("success", "failed") or data.get("id") in (None, ""):
		return None
	return GatewayEvent(
		id=f"charge.{status}:{data['id']}",
		type=PAYMENT_SUCCEEDED if status == "success" else PAYMENT_FAILED,
		created=_epoch(data.get("paid_at") or data.get("transaction_date"), int(time.time())),
		customer=customer,
		invoice=invoice,
		payment=_text(data.get("reference")) or reference,
		amount=_integer(data.get("amount")),
		currency=_text(data.get("currency")),
		reason=_text(data.get("gateway_response")),
	)
