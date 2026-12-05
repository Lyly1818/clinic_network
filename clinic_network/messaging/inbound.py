"""A client's WhatsApp messages to a clinic (specs/036-messaging, contract §4; spec-a3c).

The webhook (`webhook.py`) stores each message once (`store`), as a Clinic Inbound Message with the
text encrypted for the clinic, and a bare Incoming WhatsApp Message. After the commit, one job per
message (`process`) hands it to the clinical apps' `clinic_messaging_inbound` hooks; a message no
hook handles is shown to the clinic's practitioners and admins on /clinic-inbound-message.
"""

import re
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from clinic_network import api, lifecycle, messaging, tenancy
from clinic_network.messaging import templates

INBOUND = "Clinic Inbound Message"
LOG = "Clinic Message Log"
MESSAGE = "WhatsApp Message"
HOOK = "clinic_messaging_inbound"  # fn(company: str, event: dict) -> bool (contract §4)
PROCESS = "clinic_network.messaging.inbound.process"
RETRY_MINUTES = messaging.RETRY_MINUTES  # 1, 5, 30: as delivery
MAX_ATTEMPTS = messaging.MAX_ATTEMPTS
LOST_JOB_MINUTES = 10  # a stored message whose job never ran
READER_ROLES = frozenset({"Physician", "Clinic Admin"})  # the clinic's practitioners and admins
PAGE = "/clinic-inbound-message"
SAVEPOINT = "clinic_inbound_hooks"
# A6's booking reference (`LM-` and six hex digits): to the hooks, an untrusted hint (contract §2)
BOOKING_REFERENCE = re.compile(r"\bLM-[0-9A-F]{6}\b", re.IGNORECASE)
# upstream's WhatsApp Message.content_type options
CONTENT_TYPES = frozenset(
	{"text", "document", "image", "video", "audio", "flow", "reaction", "location", "contact", "button"}
	| {"interactive", "order"}
)


class Dropped(Exception):
	"""An event the receiver can't attribute to a clinic, or can't read: counted, never stored."""

	def __init__(self, reason: str):
		super().__init__(reason)
		self.reason = reason


class Duplicate(Exception):
	"""Already stored (Meta redelivers): skipped silently."""


# --- storing ----------------------------------------------------------------------------------------


def already_stored(company: str, wamid: str) -> bool:
	return bool(frappe.db.exists(INBOUND, {"company": company, "wamid": wamid}))


def store(account, message: dict) -> str:
	"""One client message of `account`'s clinic. Inside the webhook's cross_clinic block and its
	savepoint for this event. Raises Dropped or Duplicate."""
	wamid, sender = message.get("id"), re.sub(r"\D", "", str(message.get("from") or ""))
	if not wamid or not sender:
		raise Dropped("malformed")
	company = account.company
	if already_stored(company, wamid):
		raise Duplicate
	from_number = "+" + sender
	kind, content_type, text, label = _content(message)
	reply_to = (message.get("context") or {}).get("id") or None
	log = _bound_log(company, reply_to, from_number)
	doc = frappe.get_doc(
		{
			"doctype": INBOUND,
			"company": company,
			"wamid": str(wamid)[:140],
			"whatsapp_account": account.name,
			"received_at": now_datetime(),
			"from_number": from_number,
			"reply_to": reply_to,
			"kind": kind,
			"content_type": content_type,
			"action": _action(log, label) if kind == "button" else None,
			"text_encrypted": api.encrypt(text, company) if text else None,
			"log": log,
			"patient": _patient(company, from_number),
		}
	)
	_insert(doc)
	_insert_whatsapp_row(doc, account, sender, content_type)
	return doc.name


def _insert(doc) -> None:
	doc.flags.clinic_messaging = True
	try:
		# A platform write inside the webhook's cross_clinic block (contract §4): no clinic role
		# writes inbound messages.
		doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	except frappe.UniqueValidationError, frappe.DuplicateEntryError:
		# a concurrent delivery stored it first (the unique (company, wamid) index decides)
		frappe.clear_last_message()
		raise Duplicate from None


def _insert_whatsapp_row(doc, account, sender: str, content_type: str) -> None:
	"""upstream's thread keeps the message, without its content (contract §4.5)."""
	row = frappe.get_doc(
		{
			"doctype": MESSAGE,
			"type": "Incoming",
			"from": sender,
			"message": "",
			"message_id": doc.wamid,
			"content_type": content_type if content_type in CONTENT_TYPES else None,
			"is_reply": 1 if doc.reply_to else 0,
			"reply_to_message_id": doc.reply_to,
			"whatsapp_account": account.name,
			"company": doc.company,
			"clinic_inbound_message": doc.name,
		}
	)
	# A platform write inside the webhook's cross_clinic block; WhatsApp Message grants clinic roles
	# nothing (review M4).
	row.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _content(message: dict) -> tuple[str, str, str | None, str | None]:
	"""(kind, content type, text, button label). Media keep their type only (contract §4.5)."""
	kind = str(message.get("type") or "unknown")[:40]
	if kind == "text":
		return "text", "text", (message.get("text") or {}).get("body") or None, None
	if kind == "button":
		button = message.get("button") or {}
		return "button", "button", None, button.get("text") or button.get("payload")
	if kind == "interactive":
		reply = (message.get("interactive") or {}).get("button_reply") or {}
		if reply:
			return "button", "button", None, reply.get("title") or reply.get("id")
	return "other", kind, None, None


def _bound_log(company: str, reply_to: str | None, from_number: str) -> str | None:
	"""Review L7: only the clinic's own log, sent to this very number."""
	if not reply_to:
		return None
	return frappe.db.get_value(
		LOG, {"provider_message_id": reply_to, "company": company, "recipient_number": from_number}, "name"
	)


def _action(log: str | None, label: str | None) -> str | None:
	"""A quick reply's label, mapped back through the log's template and language (review H1)."""
	if not log or not label:
		return None
	template, language = frappe.db.get_value(LOG, log, ["template", "language"])
	entry = templates.TEMPLATES.get(template)
	if not entry:
		return None
	for action, labels in entry.buttons:
		if label in (
			labels.get(language or templates.DEFAULT_LANGUAGE),
			labels.get(templates.DEFAULT_LANGUAGE),
		):
			return action
	return None


def _patient(company: str, from_number: str) -> str | None:
	"""The clinic's one Patient whose mobile is this number; None for none or several."""
	# Every one of the clinic's patients with a mobile, normalised here (review L5: no cap, which
	# would miss a match or a second one); an indexed normalised number is on the Later list.
	rows = frappe.get_all(
		"Patient", filters={"company": company, "mobile": ["is", "set"]}, fields=["name", "mobile"], limit=0
	)
	matches = [r.name for r in rows if messaging.e164(r.mobile, company) == from_number]
	return matches[0] if len(matches) == 1 else None


def enqueue(name: str) -> None:
	frappe.enqueue(
		PROCESS,
		message=name,
		queue="short",
		job_id=f"clinic-inbound::{name}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def text_of(doc) -> str | None:
	return api.decrypt(doc.text_encrypted, doc.company) if doc.text_encrypted else None


def unbind_log(doc, method=None):
	"""Clinic Message Log on_trash: the replies bound to it keep their text but lose the binding, so
	a log can be deleted (an erasure, a purge; review M3)."""
	if frappe.db.exists(INBOUND, {"log": doc.name}):
		with api.cross_clinic("messaging: unbind replies from a deleted log"):
			frappe.db.set_value(INBOUND, {"log": doc.name}, "log", None, update_modified=False)


def delete_whatsapp_row(name: str) -> None:
	"""Clinic Inbound Message on_trash: its WhatsApp Message row goes with it (an erasure, a purge)."""
	if frappe.db.exists("DocType", MESSAGE) and frappe.get_meta(MESSAGE).has_field("clinic_inbound_message"):
		with api.cross_clinic("messaging: delete an inbound message's WhatsApp row"):
			frappe.db.delete(MESSAGE, {"clinic_inbound_message": name})


# --- the hand-off -----------------------------------------------------------------------------------


def process(message: str) -> None:
	"""The job (contract §4): as Administrator inside cross_clinic. It catches its own exceptions and
	records only the message name and the error class."""
	previous = frappe.session.user
	# Reviewed: the job runs clinical apps' hooks as a platform write (contract §4), like delivery.
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
	try:
		try:
			with api.cross_clinic("inbound message"):
				_process(message)
			# The hand-off's outcome, per message (contract §4: its own retries).
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		except Exception as error:
			# The whole attempt goes, a failing hook's after-commit work too (review L2)
			frappe.db.rollback()
			frappe.clear_messages()
			frappe.log_error(title="Clinic inbound message", message=f"{message}: {type(error).__name__}")
			_after_failure(message)
	finally:
		frappe.set_user(previous)  # nosemgrep: frappe-setuser


def _process(name: str) -> None:
	doc = _due(name)
	if not doc:
		return
	if cint(doc.attempts) >= MAX_ATTEMPTS:
		return _finish(doc, handled=False)  # its last attempt never finished (a job killed, timed out)
	# The attempt is counted, and the next one scheduled, before any hook runs, in its own commit
	# (review M2): a job that fails anywhere, dies or times out has used it.
	doc.attempts = cint(doc.attempts) + 1
	doc.next_attempt_at = add_to_date(now_datetime(), minutes=_retry_minutes(doc.attempts))
	_save(doc)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	doc = frappe.get_doc(INBOUND, name, for_update=True)  # locked again; the schedule keeps others out
	if doc.processed:
		return
	event = _event(doc)
	frappe.db.savepoint(SAVEPOINT)
	try:
		handled = False
		for path in frappe.get_hooks(HOOK) or []:
			if frappe.get_attr(path)(doc.company, dict(event)) is True:
				handled = True
				break  # one app handles it (spec-a3c, difference 4)
	except Exception:
		frappe.db.rollback(save_point=SAVEPOINT)  # the failing hook's writes go; process() ends the rest
		raise
	_finish(doc, handled)


def _due(name: str):
	"""The message, locked, when it is unprocessed and due; else None."""
	if not frappe.db.exists(INBOUND, name):
		return None
	doc = frappe.get_doc(INBOUND, name, for_update=True)
	if doc.processed or (doc.next_attempt_at and get_datetime(doc.next_attempt_at) > now_datetime()):
		return None
	return doc


def _retry_minutes(attempts: int) -> int:
	"""After attempt n: 1, 5, 30 minutes (as delivery); after the last, when a lost one is final."""
	return RETRY_MINUTES[attempts - 1] if attempts <= len(RETRY_MINUTES) else LOST_JOB_MINUTES


def _after_failure(name: str) -> None:
	"""After a failed attempt's rollback, in its own transaction: the attempt was counted when it
	started; after the last one the message is unhandled."""
	try:
		with api.cross_clinic("inbound message: after a failed attempt"):
			if frappe.db.exists(INBOUND, name):
				doc = frappe.get_doc(INBOUND, name, for_update=True)
				if not doc.processed and cint(doc.attempts) >= MAX_ATTEMPTS:
					_finish(doc, handled=False)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception as error:
		frappe.db.rollback()
		frappe.log_error(title="Clinic inbound message", message=f"{name}: {type(error).__name__}")


def _finish(doc, handled: bool) -> None:
	doc.processed, doc.handled, doc.next_attempt_at = 1, int(handled), None
	_save(doc)
	if handled:
		return
	frappe.db.savepoint(SAVEPOINT)
	try:
		_notify(doc)
	except Exception as error:
		# The message stays processed: one missing alert, not the hand-off run again
		frappe.db.rollback(save_point=SAVEPOINT)
		frappe.log_error(title="Clinic inbound message", message=f"{doc.name}: alert {type(error).__name__}")


def _event(doc) -> dict:
	"""What a hook gets (contract §4). Hooks trust only `company` and the names resolved here."""
	reference = None
	if doc.log:
		pair = frappe.db.get_value(LOG, doc.log, ["reference_doctype", "reference_name"])
		reference = tuple(pair) if pair and all(pair) else None
	found = BOOKING_REFERENCE.search(text_of(doc) or "") if doc.kind == "text" else None
	return {
		"kind": doc.kind,
		"message": doc.name,
		"from_number": doc.from_number,
		"patient": doc.patient or None,
		"action": doc.action or None,
		"log": doc.log or None,
		"reference": reference,
		"booking_reference": found.group(0).upper() if found else None,
	}


def _save(doc) -> None:
	doc.flags.clinic_messaging = True
	# A platform write, inside the job's cross_clinic block.
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def readers(company: str) -> list[str]:
	"""The clinic's enabled practitioners and Clinic Admins who are staff of that clinic only."""
	users = frappe.get_all(
		"Has Role", filters={"role": ["in", sorted(READER_ROLES)], "parenttype": "User"}, pluck="parent"
	)
	staff = frappe.get_all(
		"User Permission",
		filters={"allow": "Company", "for_value": company, "user": ["in", sorted(set(users)) or [""]]},
		pluck="user",
	)
	enabled = frappe.get_all(
		"User",
		filters={"name": ["in", sorted(set(staff)) or [""]], "enabled": 1},
		pluck="name",
		order_by="name",
	)
	return [user for user in enabled if tenancy.user_clinics(user) == {company}]


def _notify(doc) -> None:
	"""Unhandled (contract §4): the clinic's practitioners and admins, with a link to the page. The
	subject names the client or the number, never the text."""
	who = frappe.db.get_value("Patient", doc.patient, "patient_name") if doc.patient else None
	subject = _("New WhatsApp message from {0}").format(who or doc.from_number)
	for user in readers(doc.company):
		alert = frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
				"link": f"{PAGE}?name={doc.name}",
			}
		)
		# The platform tells a clinic's staff about their own clinic's message (inside the job's
		# cross_clinic block).
		alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def run_due() -> None:
	"""Every minute: queue the messages whose retry is due, and the ones whose job was lost."""
	now = now_datetime()
	due = frappe.get_all(
		INBOUND,
		filters=[
			["processed", "=", 0],
			["next_attempt_at", "is", "set"],
			["next_attempt_at", "<=", now],
		],
		pluck="name",
		limit=500,
	)
	lost = frappe.get_all(
		INBOUND,
		filters={
			"processed": 0,
			"attempts": 0,
			"next_attempt_at": ["is", "not set"],
			"creation": ["<", now - timedelta(minutes=LOST_JOB_MINUTES)],
		},
		pluck="name",
		limit=500,
	)
	for name in dict.fromkeys(due + lost):
		frappe.enqueue(
			PROCESS, message=name, queue="short", job_id=f"clinic-inbound::{name}", deduplicate=True
		)


# --- the page ---------------------------------------------------------------------------------------


def page_context(name: str | None) -> dict:
	"""/clinic-inbound-message: one message, decrypted, for the clinic's practitioners and admins
	(staff of that one clinic) only. Any other viewer, and an unknown name, gets the same refusal."""
	user = frappe.session.user
	company = frappe.db.get_value(INBOUND, name, "company") if name and isinstance(name, str) else None
	allowed = (
		user not in (None, "", "Guest")
		and company
		and tenancy.user_clinics(user) == {company}
		and set(frappe.get_roles(user)) & READER_ROLES
		and lifecycle.can(company, "read")
	)
	if not allowed:
		frappe.throw(_("You can't open this message."), frappe.PermissionError)
	doc = frappe.get_doc(INBOUND, name)
	return {
		"name": doc.name,
		"from_number": doc.from_number,
		"patient": doc.patient,
		"patient_name": frappe.db.get_value("Patient", doc.patient, "patient_name") if doc.patient else None,
		"received_at": doc.received_at,
		"kind": doc.kind,
		"content_type": doc.content_type,
		"action": doc.action,
		"text": text_of(doc),
		"template": frappe.db.get_value(LOG, doc.log, "template") if doc.log else None,
	}
