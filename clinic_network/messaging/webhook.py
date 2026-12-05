"""The WhatsApp webhook Meta calls (specs/036-messaging, contract §4; spec-a3c).

`receive` is a Guest endpoint. GET is Meta's verification; a POST is read only once its
X-Hub-Signature-256 is the HMAC of the raw body under the platform's app secret. Each event is
attributed to a clinic from the payload (never the request's host), handled in its own savepoint,
and either stored, applied, or dropped and counted. Nothing of the payload is kept beyond what the
contract lists; a client's text is encrypted for the clinic.
"""

import hashlib
import hmac
import json
import re
from collections import Counter
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_system_timezone, now_datetime
from frappe.utils.password import get_decrypted_password
from werkzeug.wrappers import Response

from clinic_network import api, lifecycle, messaging, tenancy
from clinic_network.messaging import inbound, providers, whatsapp
from clinic_network.messaging.inbound import Dropped, Duplicate

SETTINGS = "Clinic Messaging Settings"
LOG = messaging.LOG
SAVEPOINT = "clinic_webhook"
EVENT_SAVEPOINT = "clinic_webhook_event"
CHALLENGE = re.compile(r"\d{1,64}")
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
STATUS_FOR = {"sent": messaging.SENT, "delivered": messaging.DELIVERED, "read": messaging.READ}
RANK = {messaging.SENT: 1, messaging.DELIVERED: 2, messaging.READ: 3}  # statuses only move forward
TIME_FIELD = {messaging.SENT: "sent_at", messaging.DELIVERED: "delivered_at", messaging.READ: "read_at"}
TRANSIENT = ("OperationalError", "InterfaceError")  # the database away


class Retry(Exception):
	"""Meta should send the POST again later (503)."""


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])  # nosemgrep: guest-whitelisted-method
def receive():
	"""Meta's webhook (contract §4). Guest: the signature, not a session, says who is calling."""
	# Frappe put the parsed body (a client's text) in form_dict, which every Error Log of the request
	# copies: it's read from the raw body below, never from there (review L3).
	frappe.local.form_dict = frappe._dict()
	request = frappe.local.request
	if request.method == "GET":
		return _verify(request.args)  # the query string: hub.mode, hub.verify_token, hub.challenge
	return _receive(request)


def _answer(status: int, text: str = "") -> Response:
	return Response(text or str(status), status=status, mimetype="text/plain")


def _secret(field: str) -> str | None:
	return get_decrypted_password(SETTINGS, SETTINGS, field, raise_exception=False) or None


# --- verification -----------------------------------------------------------------------------------


def _verify(query) -> Response:
	token = _secret("verify_token")
	given = str(query.get("hub.verify_token") or "")
	challenge = str(query.get("hub.challenge") or "")
	if (
		query.get("hub.mode") != "subscribe"
		or not token
		or not hmac.compare_digest(given.encode(), token.encode())
		or not CHALLENGE.fullmatch(challenge)
	):
		return _answer(403)
	return _answer(200, challenge)


def _signed(body: bytes, header: str, secret: str) -> bool:
	if not header.startswith("sha256="):
		return False
	given = header[len("sha256=") :].strip().lower()
	if not HEX_DIGEST.fullmatch(given):
		return False
	expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected.encode(), given.encode())


# --- events -----------------------------------------------------------------------------------------


def _receive(request) -> Response:
	secret = _secret("app_secret")
	body = request.get_data(cache=True)
	if not secret or not _signed(body, request.headers.get("X-Hub-Signature-256") or "", secret):
		return _answer(403)  # nothing read, nothing stored
	try:
		data = json.loads(body)
	except ValueError:
		return _answer(400)
	counts: Counter = Counter()
	stored: list[str] = []
	previous = frappe.session.user
	frappe.db.savepoint(SAVEPOINT)
	try:
		# Reviewed: a signed Meta event is a platform write (contract §4), as delivery is; the
		# session user is restored.
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
		with api.cross_clinic("whatsapp webhook"):
			for entry, change in _changes(data):
				_change(entry, change, counts, stored)
	except Exception as error:
		_rollback_to(SAVEPOINT)
		frappe.clear_messages()
		if not isinstance(error, Retry):
			frappe.log_error(title="WhatsApp webhook", message=f"retry: {type(error).__name__}")
		return _answer(503)
	finally:
		frappe.set_user(previous)  # nosemgrep: frappe-setuser
	if counts:
		# A counter, never the payload (contract §4.3)
		frappe.log_error(
			title="WhatsApp webhook: events dropped",
			message=", ".join(f"{reason}: {n}" for reason, n in sorted(counts.items())),
		)
	for name in stored:
		inbound.enqueue(name)
	return _answer(200, "OK")


def _rollback_to(save_point: str) -> None:
	try:
		frappe.db.rollback(save_point=save_point)
	except Exception:
		# the database already ended the transaction (a deadlock, a lost connection; review L1)
		frappe.db.rollback()


def _changes(data):
	if not isinstance(data, dict):
		return
	for entry in data.get("entry") or []:
		if not isinstance(entry, dict):
			continue
		for change in entry.get("changes") or []:
			if isinstance(change, dict):
				yield entry, change


def _change(entry: dict, change: dict, counts: Counter, stored: list[str]) -> None:
	"""Every event of the change on its own (review M1), each in its own savepoint."""
	value = change.get("value") if isinstance(change.get("value"), dict) else {}
	field = change.get("field")
	if field == "message_template_status_update":
		events = [("template", value)]
	elif field == "messages":
		events = [("status", s) for s in value.get("statuses") or []]
		events += [("message", m) for m in value.get("messages") or []]
	else:
		return  # other fields (account updates, ...) aren't used
	for kind, event in events:
		frappe.db.savepoint(EVENT_SAVEPOINT)
		try:
			if not isinstance(event, dict):
				raise Dropped("malformed")
			if kind == "template":
				_template_status(entry, event)
				continue
			account = _account(entry, value)
			if kind == "status":
				_status(account, event)
			else:
				stored.append(inbound.store(account, event))
		except Duplicate:
			frappe.db.rollback(save_point=EVENT_SAVEPOINT)
		except Dropped as dropped:
			frappe.db.rollback(save_point=EVENT_SAVEPOINT)
			frappe.clear_messages()
			counts[dropped.reason] += 1
		except Exception as error:
			if isinstance(error, Retry) or _transient(error):
				raise
			frappe.db.rollback(save_point=EVENT_SAVEPOINT)
			frappe.clear_messages()
			counts[f"error {type(error).__name__}"] += 1


def _transient(error: Exception) -> bool:
	return (
		isinstance(error, frappe.QueryDeadlockError | frappe.QueryTimeoutError)
		or frappe.db.is_deadlocked(error)
		or frappe.db.is_timedout(error)
		or type(error).__name__ in TRANSIENT
	)


def _account(entry: dict, value: dict):
	"""The one Active account with the event's phone number id, a clinic's, and named by `entry.id`
	(contract §4.3). Never upstream's get_whatsapp_account, which falls back to a default."""
	phone = (value.get("metadata") or {}).get("phone_number_id")
	if not phone:
		raise Dropped("no_clinic")
	clinics = tenancy.clinic_companies()
	rows = [
		r
		for r in frappe.get_all(
			whatsapp.ACCOUNT,
			filters={"phone_id": str(phone), "status": whatsapp.ACTIVE},
			fields=["name", "company", "business_id"],
		)
		if r.company in clinics
	]
	if len(rows) != 1:
		raise Dropped("no_clinic")
	account = rows[0]
	if not account.business_id or str(entry.get("id") or "") != account.business_id:
		raise Dropped("business")
	if not lifecycle.can(account.company, "read"):
		raise Dropped("lifecycle")
	return account


def _status(account, event: dict) -> None:
	"""A message status (contract §4.6): the clinic's own log only, forward only."""
	wamid, state = event.get("id"), event.get("status")
	if not wamid or state not in (*STATUS_FOR, "failed"):
		raise Dropped("malformed")
	row = frappe.db.get_value(LOG, {"provider_message_id": str(wamid)}, ["name", "company"], as_dict=True)
	if not row:
		if _in_flight(account.company, event.get("recipient_id")):
			raise Retry  # its wamid is committed a moment after Meta's answer (spec-a3c, difference 2)
		raise Dropped("unknown")
	if row.company != account.company:
		raise Dropped("mismatch")
	doc = frappe.get_doc(LOG, row.name, for_update=True)
	if doc.channel != "whatsapp":
		return  # it went to email (a fallback): the old WhatsApp statuses don't apply
	if state == "failed":
		return _failed(doc, account, event)
	new = STATUS_FOR[state]
	if doc.status not in RANK or RANK[doc.status] >= RANK[new]:
		return
	doc.status = new
	doc.set(TIME_FIELD[new], _time(event.get("timestamp")))
	if new in messaging.FINAL:
		doc.values_encrypted = None  # contract §1: the values go when the log is final
	messaging._save(doc)
	_whatsapp_status(account.company, doc.provider_message_id, state)


def _in_flight(company: str, recipient) -> bool:
	"""A WhatsApp send of the clinic to this very number is in flight (review M1: not any of its logs,
	so one clinic's send can't hold up every event of a POST)."""
	number = re.sub(r"\D", "", str(recipient or ""))
	return bool(
		number
		and frappe.db.exists(
			LOG, {"company": company, "in_flight": 1, "channel": "whatsapp", "recipient_number": "+" + number}
		)
	)


def _failed(doc, account, event: dict) -> None:
	"""A failure Meta reports later (contract §1): by email from the same log when the send allows
	it, else Failed. Only after Sent (spec-a3c, difference 6)."""
	if doc.status != messaging.SENT:
		return
	errors = event.get("errors") or [{}]
	first = errors[0] if isinstance(errors[0], dict) else {}
	error = providers.PermanentError(str(first.get("code") or ""), str(first.get("title") or "")[:80])
	_whatsapp_status(account.company, doc.provider_message_id, "failed")
	contact = None
	try:
		contact = messaging._contact(doc.company, (doc.recipient_doctype, doc.recipient))
	except frappe.PermissionError, frappe.DoesNotExistError:
		frappe.clear_messages()
	if contact and doc.values_encrypted and messaging._may_fall_back(doc, contact):
		doc.status = messaging.QUEUED  # the one move back (contract §1)
		return messaging._fall_back(doc, error)
	messaging._final(doc, messaging.FAILED, "provider_error", error)


def _whatsapp_status(company: str, wamid: str | None, state: str) -> None:
	if wamid:
		frappe.db.set_value(
			whatsapp.MESSAGE,
			{"message_id": wamid, "company": company, "type": "Outgoing"},
			"status",
			state,
			update_modified=False,
		)


def _time(timestamp) -> datetime:
	"""Meta's Unix timestamp, in the system's time zone (as Frappe stores datetimes)."""
	try:
		moment = datetime.fromtimestamp(int(timestamp), tz=UTC)
	except TypeError, ValueError, OverflowError:
		return now_datetime()
	return moment.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def _template_status(entry: dict, value: dict) -> None:
	"""A template's review status (contract §4.3): the clinic's copy, named by its account's
	business, set without saving the row (upstream's validate posts it to Meta again)."""
	template_id, event = value.get("message_template_id"), value.get("event")
	if not template_id or not event:
		raise Dropped("malformed")
	row = frappe.db.get_value(
		whatsapp.TEMPLATES,
		{"id": str(template_id)},
		["name", "company", "whatsapp_account", "status"],
		as_dict=True,
	)
	if not row or row.company not in tenancy.clinic_companies():
		raise Dropped("no_clinic")
	business = frappe.db.get_value(whatsapp.ACCOUNT, row.whatsapp_account, "business_id")
	if not business or str(entry.get("id") or "") != business:
		raise Dropped("business")
	if (row.status or "").upper() == whatsapp.MISMATCH:
		return  # A3b: the hourly read decides when the text is right again
	frappe.db.set_value(
		whatsapp.TEMPLATES, row.name, "status", str(event).upper()[:140], update_modified=False
	)
