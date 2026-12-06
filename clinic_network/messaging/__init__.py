"""Messages to a clinic's people: `api.send` and its internal `account` twin (ADR-005 §3-5;
specs/036-messaging: contracts/messaging.md, spec-a3a.md).

`send()` writes a Clinic Message Log, decides (lifecycle, plan feature, consent, channel) and queues
one delivery job, which gets only the log's name. Values exist only encrypted on the log until it
is final. Every log write is a platform write (class `all`, inside `api.cross_clinic`), so
suspension enforcement can't refuse the row that records a refusal.
"""

import json
import re
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from clinic_network import api, crypto, lifecycle, scope, tenancy
from clinic_network.messaging import providers, templates

LOG = "Clinic Message Log"
CHANNEL_DOCTYPE = "Clinic Message Channel"
CHANNEL_ROW = "Clinic Communication Channel"
QUEUED, SENT, DELIVERED, READ, FAILED, SKIPPED = "Queued", "Sent", "Delivered", "Read", "Failed", "Skipped"
FINAL = frozenset({DELIVERED, READ, FAILED, SKIPPED})
PURPOSES = ("reminder", "booking", "checkin", "followup")
ACCOUNT = "account"
CHANNELS = ("whatsapp", "email")
CONSENT_CHANNELS = ("whatsapp", "email", "sms")
# ADR-005 §3: one table, so a caller that forgets to check can't send a paid feature's messages.
FEATURE_FOR = {
	"reminder": "reminders",
	"checkin": "checkins",
	"booking": "booking_page",
	"followup": "messaging",
}
RETRY_MINUTES = (1, 5, 30)
MAX_ATTEMPTS = len(RETRY_MINUTES) + 1
VALUES_KEPT_HOURS = 72  # after Sent with no later status (contract §1)
NO_OUTCOME_MINUTES = 60  # an attempt that never reported back
LOST_JOB_MINUTES = 10  # a Queued log never attempted
MAX_JOB_ERRORS = 3  # delivery jobs that failed before any attempt: then the log is Failed (review L1)
MOBILE_FIELD = "mobile_e164"  # Patient: the mobile in E.164, indexed, for inbound matches (spec 048)
RESYNC_BATCH = 1000
RESYNC = "clinic_network.messaging.resync_mobile_numbers"
CONSENT_HOOK = "clinic_messaging_consent"
RECIPIENT_HOOK = "clinic_message_recipients"
ADMIN_ROLE = "Clinic Admin"
DELIVER = "clinic_network.messaging.deliver"


# --- public: api.send and send_account -------------------------------------------------------------


def send(
	company: str,
	to: tuple[str, str],
	purpose: str,
	template: str,
	context: dict,
	*,
	channel: str | None = None,
	key: str | None = None,
	reference: tuple[str, str] | None = None,
) -> str:
	"""See api.send (ADR-005 §3)."""
	_check_caller(company)
	if purpose not in PURPOSES:
		raise ValueError(f"Unknown purpose {purpose!r}")
	return _record(company, to, purpose, template, context, channel=channel, key=key, reference=reference)


def send_account(company: str | None, to: tuple[str, str], template: str, context: dict) -> str | None:
	"""An `account` message (a sign-in code, a receipt; contract §1): by email only (decision 1),
	no consent gate, lifecycle capability `sign_in`, no value stored anywhere, delivered now (the
	person is waiting for it). Internal: clinic_network's own code only, never through `api`.

	`company=None` with `to=("Email", address)` (a sign-in with no clinic) writes no log: the
	email is the only trace, redacted once sent. Returns the log name, or None without a clinic."""
	entry = _template(template, ACCOUNT, context)
	values = _values(entry, context)
	if company is None:
		doctype, address = _pair(to)
		if doctype != "Email":
			raise ValueError("Without a clinic, `to` is ('Email', address)")
		contact = {"email": address, "whatsapp": None, "language": None, "channels": set()}
		log = frappe._dict(name=None, company=None)
		rendered = templates.render(entry, templates.DEFAULT_LANGUAGE, values)
		provider = providers.get("email")
		if provider.available(None, contact):
			provider.deliver(log, contact, rendered)
		return None
	contact = _contact(company, to)
	doc = _new_log(company, to, ACCOUNT, entry, contact, channel="email", key=None, reference=None)
	reason, chosen = _decide(company, to, ACCOUNT, contact, "email", entry.name, doc.language)
	if reason:
		_mark_skipped(doc, reason)
	else:
		doc.channel = chosen
	_insert(doc)
	if not reason:
		# Delivered now, in the caller's transaction: the attempt commits it (contract §1).
		with api.cross_clinic("messaging: account message"):
			_attempt(doc, contact, values)
		# The outcome is on record too, whatever the caller does next: a rollback mustn't leave the
		# log in flight, later reported to the clinic's admins as a code that never went (review L5).
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	return doc.name


# --- who may send, and what ------------------------------------------------------------------------


def _check_caller(company: str) -> None:
	"""ADR-005 §1: class `all` any clinic; a clinic's staff only their own (in a request or in a job
	they enqueued); platform staff, support accounts under a grant, Guests, `nobody` and a clinic's
	portal clients (a client mustn't message other clients in the clinic's name; review L6): refused.
	A clinical app sends for a client through its own validated code inside cross_clinic."""
	kind, clinic = tenancy.access()
	if kind == tenancy.ALL:
		return
	user = frappe.session.user
	if (
		kind == tenancy.CLINIC
		and company == clinic
		and clinic in tenancy.user_clinics(user)
		and frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": company})
	):
		return
	frappe.throw(_("You can't send messages for this clinic."), frappe.PermissionError)


def _pair(value) -> tuple[str, str]:
	if not (
		isinstance(value, list | tuple) and len(value) == 2 and all(isinstance(v, str) and v for v in value)
	):
		raise ValueError("Expected a (doctype, name) pair")
	return value[0], value[1]


def _template(name: str, purpose: str, context: dict) -> templates.Template:
	entry = templates.get(name)
	if not entry or entry.purpose != purpose:
		raise ValueError(f"No {purpose} template named {name!r}")
	if not isinstance(context, dict) or set(context) != set(entry.variables):
		raise ValueError(f"The context of {name!r} must have exactly: {', '.join(entry.variables)}")
	return entry


def _values(entry: templates.Template, context: dict) -> dict[str, str]:
	values = {}
	for variable in entry.variables:
		value = context[variable]
		if not isinstance(value, str | int | float) or isinstance(value, bool):
			raise ValueError(f"{variable!r} must be text or a number")
		values[variable] = str(value)
	return values


def _contact(company: str, to) -> dict:
	"""The recipient's fields: company, whatsapp (E.164), email, language, channels (their own
	consent field). Raises PermissionError when the recipient isn't the clinic's, unknown or not,
	so a caller can't learn which names exist in another clinic."""
	doctype, name = _pair(to)
	contact = None
	if doctype == "Patient":
		row = frappe.db.get_value("Patient", name, ["company", "mobile", "email", "language"], as_dict=True)
		if row:
			contact = {
				"company": row.company,
				"whatsapp": row.mobile,
				"email": row.email,
				"language": row.language,
				"channels": set(
					frappe.get_all(
						CHANNEL_ROW,
						filters={
							"parenttype": "Patient",
							"parent": name,
							"parentfield": "communication_channels",
						},
						pluck="channel",
					)
				),
			}
	elif doctype == "User":
		row = frappe.db.get_value("User", name, ["mobile_no", "email", "language", "enabled"], as_dict=True)
		if row and row.enabled and company in tenancy.user_clinics(name):
			# Staff have no channel field of their own: only a consent hook can allow a channel.
			contact = {
				"company": company,
				"whatsapp": row.mobile_no,
				"email": row.email,
				"language": row.language,
				"channels": set(),
			}
	else:
		paths = (frappe.get_hooks(RECIPIENT_HOOK) or {}).get(doctype)
		if not paths:
			raise ValueError(f"{doctype} isn't a recipient kind")
		try:
			data = frappe.get_attr(paths[-1] if isinstance(paths, list) else paths)(name)
		except Exception:
			data = None  # unknown or not the clinic's: the same refusal either way (review Info 4)
		if data:
			contact = {
				"company": data.get("company"),
				"whatsapp": data.get("whatsapp"),
				"email": data.get("email"),
				"language": data.get("language"),
				"channels": set(data.get("channels") or ()),
			}
	if not contact or contact["company"] != company:
		frappe.throw(_("This recipient doesn't belong to the clinic."), frappe.PermissionError)
	contact["whatsapp"] = e164(contact["whatsapp"], company)
	return contact


def e164(number: str | None, company: str | None) -> str | None:
	"""`number` in E.164, a national number (leading 0) taking the clinic's country code; None when
	it can't be read as one."""
	if not number:
		return None
	digits = re.sub(r"[\s\-().]", "", str(number))
	if digits.startswith("00"):
		digits = "+" + digits[2:]
	if not digits.startswith("+"):
		code = _country_code(company)
		if not (code and digits.startswith("0")):
			return None
		digits = code + digits[1:]
	return digits if re.fullmatch(r"\+[1-9]\d{7,14}", digits) else None


def set_mobile_number(doc, method=None):
	"""Patient validate (spec 048): `mobile_e164` follows `mobile` on every save; nobody types it."""
	if doc.meta.has_field(MOBILE_FIELD):
		doc.set(MOBILE_FIELD, e164(doc.get("mobile"), doc.get("company")))


def resync_mobile_numbers(company: str | None = None) -> None:
	"""Daily, and for one clinic when its country changes (spec 048): set `mobile_e164` where it no
	longer follows `mobile`, after writes that skip the controller (a restore, a direct write) or a
	new country code. Right rows, and every row's `modified`, are left alone; each batch commits."""
	meta = frappe.get_meta("Patient")
	if not (meta.has_field(MOBILE_FIELD) and meta.has_field("company")):
		return  # before migrate, or during install: setup adds Patient.company after this app's part
	last = ""
	while True:
		with api.cross_clinic("messaging: resync patients' mobile numbers"):
			filters = [["name", ">", last]] + ([["company", "=", company]] if company else [])
			rows = frappe.get_all(
				"Patient",
				filters=filters,
				fields=["name", "company", "mobile", MOBILE_FIELD],
				order_by="name asc",
				limit=RESYNC_BATCH,
			)
			for row in rows:
				value = e164(row.mobile, row.company)
				if (row.get(MOBILE_FIELD) or None) != value:
					# Only if the mobile is still the one read: a save since then set it already
					# (review L1).
					same = ["mobile", "=", row.mobile] if row.mobile else ["mobile", "is", "not set"]
					frappe.db.set_value(
						"Patient",
						[["name", "=", row.name], same],
						MOBILE_FIELD,
						value,
						update_modified=False,
					)
		if not rows:
			return
		last = rows[-1].name
		# One batch's fixes at a time: a long run neither holds its locks nor loses them all (review L2).
		frappe.db.commit()  # nosemgrep: frappe-manual-commit


def company_changed(doc, method=None):
	"""Company on_update: a new country gives the clinic's national numbers another code (spec 048,
	review M1)."""
	if doc.has_value_changed("country"):
		frappe.enqueue(
			RESYNC,
			company=doc.name,
			queue="long",
			job_id=f"clinic-mobile-resync::{doc.name}",
			deduplicate=True,
			enqueue_after_commit=True,
		)


def _country_code(company: str | None) -> str | None:
	country = company and frappe.get_cached_value("Company", company, "country")
	if not country:
		return None
	from frappe.geo.country_info import get_country_info

	return (get_country_info(country) or {}).get("isd")


def _check_reference(company: str, reference) -> tuple[str | None, str | None]:
	if reference is None:
		return None, None
	doctype, name = _pair(reference)
	if scope.company_of(doctype, name) != company:
		frappe.throw(_("The message's reference doesn't belong to the clinic."), frappe.PermissionError)
	return doctype, name


# --- deciding ----------------------------------------------------------------------------------------


def consents(to, channel: str, purpose: str, contact: dict) -> bool:
	"""ADR-005 §5: any hook's False refuses; otherwise any True allows; all None falls back to the
	recipient's own channel field, which never allows `followup` (it needs an explicit opt-in)."""
	answers = [frappe.get_attr(path)(tuple(to), channel, purpose) for path in frappe.get_hooks(CONSENT_HOOK)]
	if any(a is False for a in answers):
		return False
	if any(a is True for a in answers):
		return True
	return purpose != "followup" and channel in contact["channels"]


def _decide(
	company: str, to, purpose: str, contact: dict, channel: str | None, template: str, language: str
) -> tuple[str | None, str | None]:
	"""(reason it is Skipped, None) or (None, the channel to use). The checks of ADR-005 §3, in order."""
	account = purpose == ACCOUNT
	if not lifecycle.can(company, "sign_in" if account else "send_messages"):
		return f"lifecycle:{lifecycle.status_of(company)}", None
	if not account:
		from clinic_network.billing import plans

		feature = FEATURE_FOR[purpose]
		if not plans.has_feature(company, feature):
			return f"feature_off:{feature}", None
	refused = None
	for candidate in [channel] if channel else list(CHANNELS):
		if not providers.get(candidate).available(company, contact, template, language):
			continue
		if account or consents(to, candidate, purpose, contact):
			return None, candidate
		refused = refused or candidate
	return (f"no_consent:{refused}" if refused else "no_channel"), None


# --- recording ---------------------------------------------------------------------------------------


def _record(company, to, purpose, template, context, *, channel, key, reference) -> str:
	if channel is not None and channel not in CHANNELS:
		raise ValueError(f"Unknown channel {channel!r}")
	if key is not None and not (isinstance(key, str) and key.strip() and len(key) <= 140):
		raise ValueError("A key is non-empty text of 140 characters at most")
	entry = _template(template, purpose, context)
	values = _values(entry, context)
	if not frappe.db.exists("Company", company):
		raise ValueError(f"No clinic {company!r}")
	contact = _contact(company, to)
	reference = _check_reference(company, reference)
	if key and (existing := _by_key(company, key)):
		return _same(existing, to, purpose, template)
	doc = _new_log(company, to, purpose, entry, contact, channel=channel, key=key, reference=reference)
	reason, chosen = _decide(company, to, purpose, contact, channel, entry.name, doc.language)
	if reason:
		_mark_skipped(doc, reason)
	else:
		doc.channel = chosen
		doc.values_encrypted = crypto.encrypt(json.dumps(values), company)
		if chosen == "whatsapp":
			doc.recipient_number = contact["whatsapp"]
	name = _insert(doc, key=key, to=to, purpose=purpose, template=template)
	if name == doc.name and doc.status == QUEUED:
		frappe.enqueue(DELIVER, log=doc.name, queue="short", enqueue_after_commit=True)
	return name


def _new_log(company, to, purpose, entry, contact, *, channel, key, reference):
	return frappe.get_doc(
		{
			"doctype": LOG,
			"company": company,
			"recipient_doctype": to[0],
			"recipient": to[1],
			"purpose": purpose,
			"template": entry.name,
			"language": templates.language_for(entry, contact.get("language")),
			"variables": ",".join(entry.variables),
			"status": QUEUED,
			"channel_fixed": int(bool(channel)),
			"attempts": 0,
			"idempotency_key": key or None,
			"reference_doctype": reference[0] if reference else None,
			"reference_name": reference[1] if reference else None,
		}
	)


def _mark_skipped(doc, reason: str) -> None:
	doc.status, doc.reason, doc.values_encrypted = SKIPPED, reason, None


def _by_key(company: str, key: str, *, for_update: bool = False):
	return frappe.db.get_value(
		LOG,
		{"company": company, "idempotency_key": key},
		["name", "recipient_doctype", "recipient", "purpose", "template"],
		as_dict=True,
		for_update=for_update,
	)


def _same(existing, to, purpose, template) -> str:
	if (existing.recipient_doctype, existing.recipient, existing.purpose, existing.template) != (
		to[0],
		to[1],
		purpose,
		template,
	):
		raise ValueError("This key was used for another message")
	return existing.name


def _insert(doc, *, key=None, to=None, purpose=None, template=None) -> str:
	"""Insert as a platform write. Two calls racing on one key: the second hits the unique index and
	gets the first one's log, read with a lock, so it sees the winner's committed row under REPEATABLE
	READ (review M3). With MariaDB's snapshot isolation on, that read raises Frappe's
	QueryDeadlockError instead, which a background job retries."""
	doc.flags.clinic_messaging = True
	with api.cross_clinic("messaging: record a message"):
		frappe.db.savepoint("clinic_message_log")
		try:
			# A platform write (contract §1): suspension enforcement mustn't refuse the row
			# that records a refusal, and no clinic role may write the log.
			doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
		except frappe.UniqueValidationError, frappe.DuplicateEntryError:
			frappe.db.rollback(save_point="clinic_message_log")
			frappe.clear_last_message()  # Frappe's "must be unique" message
			existing = key and _by_key(doc.company, key, for_update=True)
			if not existing:
				raise
			return _same(existing, to, purpose, template)
	return doc.name


def _in_cross_clinic() -> None:
	"""The `nosemgrep` writes below rely on their caller's cross_clinic block (review Info 2)."""
	if not frappe.flags.get("cross_clinic"):
		raise RuntimeError("A message log is written inside api.cross_clinic only")


def _save(doc) -> None:
	_in_cross_clinic()
	doc.flags.clinic_messaging = True
	# A platform write, inside the caller's cross_clinic block (see _insert).
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


# --- delivery ----------------------------------------------------------------------------------------


def deliver(log: str) -> None:
	"""The delivery job (contract §1): only the log's name, as Administrator, inside cross_clinic.
	It catches its own exceptions and records only the log name and the error class, so Frappe's
	job error log never holds anything else."""
	previous = frappe.session.user
	# Reviewed: a job a clinic member enqueued (a fallback their send set off) runs as them; delivery
	# is a platform write (contract §1). The session user is restored.
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
	try:
		with api.cross_clinic("messaging delivery"):
			_deliver(log)
	except Exception as error:
		frappe.db.rollback()
		frappe.log_error(title="Clinic message delivery", message=f"{log}: {type(error).__name__}")
		_count_job_error(log)
	finally:
		frappe.set_user(previous)  # nosemgrep: frappe-setuser


def _count_job_error(name: str) -> None:
	"""A job that failed before any attempt (a hook raised, the values can't be decrypted) leaves the
	log Queued, and run_due would queue it every minute: after MAX_JOB_ERRORS it is Failed (review L1).
	A log in flight is tidy()'s."""
	try:
		with api.cross_clinic("messaging: count a failed delivery job"):
			if not frappe.db.exists(LOG, name):
				return
			doc = frappe.get_doc(LOG, name, for_update=True)
			if doc.status != QUEUED or doc.in_flight:
				return
			doc.job_errors = cint(doc.job_errors) + 1
			if doc.job_errors >= MAX_JOB_ERRORS:
				_final(doc, FAILED, "job_error")
			else:
				_save(doc)
		# Its own outcome, after the failed job's rollback (contract §1: platform writes).
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception as error:
		frappe.db.rollback()
		frappe.log_error(title="Clinic message delivery", message=f"{name}: {type(error).__name__}")


def _deliver(name: str) -> None:
	if not frappe.db.exists(LOG, name):
		return
	doc = frappe.get_doc(LOG, name, for_update=True)  # one worker at a time (review Info 1)
	if doc.status != QUEUED or doc.in_flight:
		return
	if doc.purpose == ACCOUNT:
		# Delivered by send_account itself, with values no log keeps: a job never sends one.
		return _final(doc, FAILED, "no_outcome")
	if doc.next_attempt_at and get_datetime(doc.next_attempt_at) > now_datetime():
		return
	to = (doc.recipient_doctype, doc.recipient)
	try:
		contact = _contact(doc.company, to)
	except frappe.PermissionError:
		frappe.clear_messages()
		return _final(doc, SKIPPED, "no_recipient")
	reason, _channel = _decide(doc.company, to, doc.purpose, contact, doc.channel, doc.template, doc.language)
	if reason:
		return _final(doc, SKIPPED, reason)
	values = json.loads(crypto.decrypt(doc.values_encrypted, doc.company) or "{}")
	_attempt(doc, contact, values)


def _attempt(doc, contact: dict, values: dict) -> None:
	"""One provider call. The attempt is committed first (contract §1): a crash between the call
	and its outcome stays visible (in_flight), and no second worker sends the same log."""
	entry = templates.get(doc.template)
	try:
		# Rendered before the attempt is on record: a template that can't be rendered is certainly
		# not sent, so it isn't reported as "may have gone" (review L2).
		rendered = templates.render(entry, doc.language or templates.DEFAULT_LANGUAGE, values)
	except Exception as error:
		return _final(doc, FAILED, "template_error", error)
	doc.attempts = cint(doc.attempts) + 1
	doc.in_flight, doc.next_attempt_at = 1, None
	_save(doc)
	# The attempt is on record before the provider is called (contract §1): a crash leaves it
	# visible, and the in_flight mark keeps another worker from sending the log again.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	try:
		message_id = providers.get(doc.channel).deliver(doc, contact, rendered)
	except providers.ProviderTimeout as error:
		return _final(doc, FAILED, "provider_timeout", error)
	except providers.PermanentError as error:
		if _may_fall_back(doc, contact):
			return _fall_back(doc, error)
		return _final(doc, FAILED, "provider_error", error)
	except Exception as error:  # TemporaryError, and anything the provider didn't classify
		if doc.attempts < MAX_ATTEMPTS and doc.purpose != ACCOUNT:
			doc.in_flight = 0
			doc.next_attempt_at = add_to_date(now_datetime(), minutes=RETRY_MINUTES[doc.attempts - 1])
			doc.error = _error_text(error)
			_save(doc)
			return
		return _final(doc, FAILED, "provider_error", error)
	doc.in_flight, doc.status, doc.sent_at, doc.provider_message_id = 0, SENT, now_datetime(), message_id
	if doc.channel == "email" or doc.purpose == ACCOUNT:
		doc.values_encrypted = None  # email has no later status: Sent is final (spec-a3a, difference 1)
	_save(doc)


def _may_fall_back(doc, contact: dict) -> bool:
	if doc.channel != "whatsapp" or doc.channel_fixed or doc.fell_back:
		return False
	to = (doc.recipient_doctype, doc.recipient)
	return providers.get("email").available(doc.company, contact, doc.template, doc.language) and consents(
		to, "email", doc.purpose, contact
	)


def _fall_back(doc, error) -> None:
	"""Once per log: the same log, the same key, now by email (contract §1)."""
	doc.channel, doc.fell_back, doc.in_flight, doc.attempts = "email", 1, 0, 0
	doc.recipient_number, doc.error = None, _error_text(error)
	_save(doc)
	frappe.enqueue(DELIVER, log=doc.name, queue="short", enqueue_after_commit=True)


def _final(doc, status: str, reason: str, error: Exception | None = None) -> None:
	doc.status, doc.reason, doc.in_flight, doc.next_attempt_at = status, reason, 0, None
	doc.values_encrypted = None
	if error is not None:
		doc.error = _error_text(error)
	if status == FAILED:
		doc.failed_at = now_datetime()
	_save(doc)
	if status == FAILED and doc.company:
		_notify_admins(doc)


def _error_text(error: Exception) -> str:
	"""The provider's code and short text, or the error class: never message content."""
	if isinstance(error, providers.DeliveryError):
		return f"{error.code} {error.text}".strip()[:140]
	return type(error).__name__


# --- the dead-letter list ----------------------------------------------------------------------------


def clinic_admins(company: str) -> list[str]:
	"""The clinic's enabled Clinic Admins (staff of that clinic only)."""
	admins = frappe.get_all("Has Role", filters={"role": ADMIN_ROLE, "parenttype": "User"}, pluck="parent")
	staff = frappe.get_all(
		"User Permission",
		filters={"allow": "Company", "for_value": company, "user": ["in", sorted(set(admins)) or [""]]},
		pluck="user",
	)
	return frappe.get_all(
		"User",
		filters={"name": ["in", sorted(set(staff)) or [""]], "enabled": 1},
		pluck="name",
		order_by="name",
	)


def _notify_admins(doc) -> None:
	_in_cross_clinic()
	for user in clinic_admins(doc.company):
		if tenancy.user_clinics(user) != {doc.company}:
			continue  # staff of several clinics see no clinic's data
		alert = frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": _("A message could not be delivered"),
				"document_type": LOG,
				"document_name": doc.name,
			}
		)
		# The platform tells a clinic's admins about their own clinic's log (inside the delivery
		# job's cross_clinic block).
		alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


# --- scheduled ---------------------------------------------------------------------------------------


def run_due() -> None:
	"""Every minute: queue the logs whose retry is due, and the ones whose job was lost."""
	now = now_datetime()
	due = frappe.get_all(
		LOG,
		filters=[
			["status", "=", QUEUED],
			["in_flight", "=", 0],
			["purpose", "!=", ACCOUNT],
			# Frappe compares NULL as the oldest date: a log with no retry time isn't a due retry
			["next_attempt_at", "is", "set"],
			["next_attempt_at", "<=", now],
		],
		pluck="name",
		limit=500,
	)
	lost = frappe.get_all(
		LOG,
		filters={
			"status": QUEUED,
			"in_flight": 0,
			"purpose": ["!=", ACCOUNT],
			"attempts": 0,
			"next_attempt_at": ["is", "not set"],
			"creation": ["<", now - timedelta(minutes=LOST_JOB_MINUTES)],
		},
		pluck="name",
		limit=500,
	)
	for name in dict.fromkeys(due + lost):
		# One waiting job per log, however long the backlog (review Info 3).
		frappe.enqueue(DELIVER, log=name, queue="short", job_id=f"clinic-message::{name}", deduplicate=True)


def tidy() -> None:
	"""Hourly: an attempt with no outcome after an hour is Failed `no_outcome` (it may have gone, so
	it isn't retried); a Sent log's values go 72 hours after Sent (contract §1)."""
	now = now_datetime()
	with api.cross_clinic("messaging: close stale logs"):
		for name in frappe.get_all(
			LOG,
			filters={
				"status": QUEUED,
				"in_flight": 1,
				"modified": ["<", now - timedelta(minutes=NO_OUTCOME_MINUTES)],
			},
			pluck="name",
		):
			_final(frappe.get_doc(LOG, name), FAILED, "no_outcome")
		for name in frappe.get_all(
			LOG,
			filters={
				"status": SENT,
				"values_encrypted": ["is", "set"],
				"sent_at": ["<", now - timedelta(hours=VALUES_KEPT_HOURS)],
			},
			pluck="name",
		):
			doc = frappe.get_doc(LOG, name)
			doc.values_encrypted = None
			_save(doc)


# --- install and migrate ---------------------------------------------------------------------------


def ensure_setup() -> None:
	"""The channel records, Patient.communication_channels (contract §3) and Patient.mobile_e164
	(spec 048)."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	for channel in CONSENT_CHANNELS:
		if not frappe.db.exists(CHANNEL_DOCTYPE, channel):
			frappe.get_doc({"doctype": CHANNEL_DOCTYPE, "channel": channel}).insert()
	create_custom_fields(
		{
			"Patient": [
				{
					"fieldname": "communication_channels",
					"label": "Message Channels",
					"fieldtype": "Table MultiSelect",
					"options": CHANNEL_ROW,
					"insert_after": "email",
					"description": "Channels the client agreed to get reminders, booking messages and "
					"check-ins on.",
					"module": "Clinic Network",
				},
				{
					"fieldname": MOBILE_FIELD,
					"label": "Mobile (E.164)",
					"fieldtype": "Data",
					"insert_after": "mobile",
					"read_only": 1,
					"hidden": 1,
					"search_index": 1,
					"no_copy": 1,
					"print_hide": 1,
					"report_hide": 1,
					"description": "The mobile in international form, to find the client a WhatsApp "
					"message is from (spec 048).",
					"module": "Clinic Network",
				},
			]
		},
		update=True,
	)
