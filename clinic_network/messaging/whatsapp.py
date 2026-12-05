"""frappe_whatsapp on a site that hosts clinics (specs/036-messaging: contract §2 and §6, spec-a3b).

- Only `send()` reaches Meta: the WhatsApp Message controller refuses an Outgoing message that the
  WhatsApp provider didn't flag (`flags.clinic_send`), whatever route inserted it.
- frappe_whatsapp's whitelisted functions and document methods are closed to everyone but
  unrestricted users (access class `all`); its two Guest endpoints are overridden with `closed`.
- Other senders' records (Notifications, Bulk messages, Flows) can't be created on a clinic site.
- A clinic has at most one Active WhatsApp Account, never a default one; the platform copies each
  registered template to it, named per clinic, and reads their review status from Meta hourly.
"""

import hashlib
import json
import re
from contextlib import contextmanager

import frappe
import requests
from frappe import _
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_message.whatsapp_message import WhatsAppMessage
from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_notification.whatsapp_notification import (
	WhatsAppNotification,
)

from clinic_network import api, dispatch, tenancy
from clinic_network.messaging import templates

ACCOUNT = "WhatsApp Account"
MESSAGE = "WhatsApp Message"
TEMPLATES = "WhatsApp Templates"
NOTIFICATION = "WhatsApp Notification"
SENDER_DOCTYPES = (NOTIFICATION, "Bulk WhatsApp Message", "WhatsApp Flow")
PACKAGES = ("frappe_whatsapp",)
ROLES = frozenset({"WhatsApp Manager"})  # upstream's Bulk WhatsApp role: never a clinic member's
APPROVED = "APPROVED"
CATEGORY = "UTILITY"
ACTIVE = "Active"
HTTP_TIMEOUT = 30  # seconds, for the status read (upstream's own calls have none)
# Meta's answer when a template of that name and language already exists in the business account
ALREADY_EXISTS_SUBCODES = frozenset({2388024})
ENSURE_JOB = "clinic_network.messaging.whatsapp.ensure_templates"
LOG = "Clinic Message Log"
MISMATCH = "MISMATCH"  # Meta's copy differs from the registry's text: never sent (review L4)


# --- only send() reaches Meta ----------------------------------------------------------------------


class ClinicWhatsAppMessage(WhatsAppMessage):
	"""override_doctype_class (rule 6): an Outgoing message is sent only when the WhatsApp provider
	flagged it. A document flag can't be set through REST, Desk or Data Import."""

	def before_insert(self):
		self._check_sender()
		super().before_insert()

	def send_outgoing(self):
		# upstream's bulk retry calls this on a stored message, without before_insert
		self._check_sender()
		super().send_outgoing()

	def _check_sender(self):
		if self.type == "Outgoing" and not self.flags.clinic_send:
			frappe.throw(_("WhatsApp messages are sent by the platform only."), frappe.PermissionError)

	def create_whatsapp_profile(self):
		"""Upstream keeps one WhatsApp Profiles row per number for the whole site, tied to the
		clinic's account: a record that the person is a clinic's client, outside the clinic's purge
		and the client's erasure (review M2). clinic_network doesn't use profiles: none is made."""
		return


class ClinicWhatsAppNotification(WhatsAppNotification):
	"""override_doctype_class: a WhatsApp Notification sends to Meta itself, around send()'s consent
	and log (review L5). On a site that hosts clinics none sends, whatever enabled it."""

	def send_template_message(self, *args, **kwargs):
		if not tenancy.clinic_companies():
			return super().send_template_message(*args, **kwargs)

	def send_scheduled_message(self, *args, **kwargs):
		if not tenancy.clinic_companies():
			return super().send_scheduled_message(*args, **kwargs)
		return {}

	def send_simple_template(self, *args, **kwargs):
		if not tenancy.clinic_companies():
			return super().send_simple_template(*args, **kwargs)

	def notify(self, *args, **kwargs):
		if not tenancy.clinic_companies():
			return super().notify(*args, **kwargs)


# --- closed routes ---------------------------------------------------------------------------------


def check_request():
	"""auth_hooks: a request that runs frappe_whatsapp code (by the name it calls, or where the
	called function or document method was written) only for unrestricted users, on a site that
	hosts clinics. A Guest is refused it too, whatever name reaches upstream's two Guest endpoints
	(which `closed` overrides by name)."""
	if not tenancy.in_request() or not tenancy.clinic_companies():
		return
	user = frappe.session.user
	method, _doc_method, functions = dispatch.resolve_request()
	if user in (None, "", "Guest"):
		# an unknown route is the other checks' business: a Guest reaches no whitelisted method by one
		refused = method != dispatch.UNRESOLVED and dispatch.runs_from(method, functions, PACKAGES)
	else:
		refused = not tenancy.unrestricted(user) and dispatch.runs_from(method, functions, PACKAGES)
	if refused:
		frappe.throw(_("WhatsApp is managed by the platform."), frappe.PermissionError)


def closed(*args, **kwargs):
	"""override_whitelisted_methods for upstream's Guest endpoints (the webhook until A3c, the Flow
	data exchange). Deliberately not whitelisted: Frappe refuses to call it for anyone (403), and
	check_request refuses those names first."""
	frappe.throw(_("This endpoint is closed."), frappe.PermissionError)


# --- other senders' records ------------------------------------------------------------------------


def refuse_senders(doc, method=None):
	"""doc_events before_insert / validate of SENDER_DOCTYPES: on a site that hosts clinics nothing
	sends around send()'s consent and log. A Notification may still be saved disabled."""
	if not tenancy.clinic_companies():
		return
	if doc.doctype == NOTIFICATION and not doc.is_new() and doc.get("disabled"):
		return
	frappe.throw(
		_("{0} isn't available on a site that hosts clinics.").format(_(doc.doctype)), frappe.PermissionError
	)


def report_senders() -> None:
	"""after_migrate: a Notification enabled before the site hosted clinics, or written past the
	hooks (a restore, a direct write), is disabled and reported for a person."""
	if not tenancy.clinic_companies() or not frappe.db.exists("DocType", NOTIFICATION):
		return
	enabled = frappe.get_all(NOTIFICATION, filters={"disabled": 0}, pluck="name")
	if not enabled:
		return
	with api.cross_clinic("messaging: disable WhatsApp Notifications"):
		for name in enabled:
			frappe.db.set_value(NOTIFICATION, name, "disabled", 1)
	frappe.log_error(
		title="WhatsApp Notifications disabled",
		message="Disabled on a site that hosts clinics: " + ", ".join(enabled),
	)


def delete_messages(doc, method=None):
	"""Clinic Message Log on_trash: its WhatsApp Message rows go with it (an erasure, a purge)."""
	if frappe.db.exists("DocType", MESSAGE) and frappe.get_meta(MESSAGE).has_field("clinic_message_log"):
		with api.cross_clinic("messaging: delete a log's WhatsApp rows"):
			frappe.db.delete(MESSAGE, {"clinic_message_log": doc.name})


# --- accounts --------------------------------------------------------------------------------------


def validate_account(doc, method=None):
	"""WhatsApp Account validate: one per clinic, never a default (review L2: upstream falls back to
	the default for any row that names no account)."""
	if not tenancy.clinic_companies():
		return
	if doc.get("is_default_incoming") or doc.get("is_default_outgoing"):
		frappe.throw(_("A WhatsApp Account can't be a default on a site that hosts clinics."))
	if doc.get("company") not in tenancy.clinic_companies():
		frappe.throw(_("A WhatsApp Account must belong to a clinic."), frappe.MandatoryError)
	if doc.status == ACTIVE and frappe.db.exists(
		ACCOUNT, {"company": doc.company, "status": ACTIVE, "name": ["!=", doc.name]}
	):
		frappe.throw(_("{0} already has an active WhatsApp Account.").format(doc.company))


def account_changed(doc, method=None):
	"""WhatsApp Account on_update: an Active account gets the clinic's template copies."""
	if doc.status == ACTIVE and doc.get("company") and tenancy.clinic_companies():
		frappe.enqueue(
			ENSURE_JOB,
			account=doc.name,
			queue="short",
			job_id=f"clinic-whatsapp-templates::{doc.name}",
			deduplicate=True,
			enqueue_after_commit=True,
		)


def active_account(company: str | None) -> str | None:
	if not company:
		return None
	return frappe.db.get_value(ACCOUNT, {"company": company, "status": ACTIVE}, "name")


# --- template copies -------------------------------------------------------------------------------


def clinic_code(company: str) -> str:
	abbr = frappe.db.get_value("Company", company, "abbr") or ""
	return re.sub(r"[^a-z0-9]+", "_", abbr.lower()).strip("_")


def copy_name(entry: templates.Template, company: str, account: str, language: str) -> str:
	"""`<registry name>_<clinic code>_<account tag>_<language>`. The tag (from the account's name,
	unique on the site) keeps names unique when two clinics' codes collide or a clinic changes
	accounts (review M1, L2); the clinic code is there for people reading Meta's list."""
	tag = hashlib.sha1(account.encode()).hexdigest()[:6]
	return "_".join(p for p in (entry.name, clinic_code(company), tag, language) if p)


def body(entry: templates.Template, language: str) -> str:
	"""The text with Meta's positional placeholders, numbered in the order of the variables."""
	index = {variable: i for i, variable in enumerate(entry.variables, 1)}
	return templates.PLACEHOLDER.sub(lambda m: "{{%d}}" % index[m.group(1)], entry.text[language])


def copyable() -> list[templates.Template]:
	"""Every registered template but `account` ones, which go by email only (decision 1)."""
	return [t for t in templates.TEMPLATES.values() if t.purpose != "account"]


def approved_copy(company: str | None, template: str | None, language: str | None):
	"""(row name, account) of the clinic's approved copy of `template`, or None."""
	account = active_account(company)
	if not account or not template:
		return None
	row = frappe.db.get_value(
		TEMPLATES,
		{
			"company": company,
			"whatsapp_account": account,
			"clinic_template": template,
			"language": language or templates.DEFAULT_LANGUAGE,
		},
		["name", "status"],
		as_dict=True,
	)
	if not row or (row.status or "").upper() != APPROVED:
		return None
	return row.name, account


def ensure_templates(account: str) -> list[str]:
	"""One copy per registered template and language for the account's clinic; safe to run again.
	Returns the names created."""
	created = []
	with api.cross_clinic("messaging: WhatsApp template copies"):
		row = frappe.db.get_value(ACCOUNT, account, ["company", "status"], as_dict=True)
		if not row or row.status != ACTIVE or not row.company:
			return created
		for entry in copyable():
			for language in entry.text:
				if frappe.db.exists(
					TEMPLATES,
					{
						"company": row.company,
						"whatsapp_account": account,
						"clinic_template": entry.name,
						"language": language,
					},
				):
					continue
				if name := _create_copy(entry, language, row.company, account):
					created.append(name)
	return created


def _create_copy(entry: templates.Template, language: str, company: str, account: str) -> str | None:
	doc = frappe.get_doc(
		{
			"doctype": TEMPLATES,
			"template_name": copy_name(entry, company, account, language),
			"template": body(entry, language),
			"language": language,
			"language_code": language,
			"category": CATEGORY,
			"sample_values": ",".join(templates.SAMPLES[v] for v in entry.variables),
			"field_names": ",".join(entry.variables),
			"whatsapp_account": account,
			"company": company,
			"clinic_template": entry.name,
			"buttons": [
				{"button_type": "Quick Reply", "button_label": labels.get(language, labels.get("en"))}
				for _action, labels in entry.buttons
			],
		}
	)
	savepoint = "clinic_whatsapp_template"
	frappe.db.savepoint(savepoint)
	frappe.flags.integration_request = None  # upstream reads it after a failed call
	try:
		doc.insert()  # upstream's after_insert submits it to Meta
		return doc.name
	except Exception as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		if not _already_exists():
			frappe.log_error(
				title="WhatsApp template copy", message=f"{doc.template_name}: {type(error).__name__}"
			)
			return None
	# Meta has it already (an earlier run lost its row): record it without upstream's hooks, which
	# would submit it again; the status read sets its real status (spec-a3b, difference 2).
	doc.actual_name, doc.status, doc.id = doc.template_name, "PENDING", None
	# A WhatsApp Templates row and its buttons, not a Clinic Account: the rule can't tell.
	doc.db_insert()  # nosemgrep: clinic-lifecycle-fields-outside-lifecycle
	for child in doc.get_all_children():
		child.db_insert()  # nosemgrep: clinic-lifecycle-fields-outside-lifecycle
	return doc.name


def _already_exists() -> bool:
	response = frappe.flags.get("integration_request")
	try:
		error = (response.json() or {}).get("error") or {}
	except Exception:
		return False
	return error.get("error_subcode") in ALREADY_EXISTS_SUBCODES


# --- template status -------------------------------------------------------------------------------


def sync() -> None:
	"""Hourly: every Active clinic account has its copies, and their review status from Meta."""
	if not tenancy.clinic_companies() or not http_allowed():
		return
	for account in frappe.get_all(
		ACCOUNT, filters={"status": ACTIVE, "company": ["is", "set"]}, pluck="name"
	):
		# Committed apart: a failed status read mustn't roll back copies Meta has accepted (review L3).
		for name, step in (("copies", ensure_templates), ("status", read_status)):
			try:
				step(account)
			except Exception as error:
				frappe.db.rollback()
				frappe.log_error(
					title=f"WhatsApp templates: {name}", message=f"{account}: {type(error).__name__}"
				)
			else:
				frappe.db.commit()  # nosemgrep: frappe-manual-commit


def read_status(account: str) -> int:
	"""Set the status of the account's copies from Meta's list of its templates (one GET per page,
	with a timeout). A copy whose text at Meta differs from the registry's is MISMATCH, never sent
	(review L4: anyone managing the business account at Meta can edit it). The rows are not saved:
	upstream's validate would submit them again. Returns the number of rows changed."""
	with api.cross_clinic("messaging: WhatsApp template status"):
		doc = frappe.get_doc(ACCOUNT, account)
		rows = frappe.get_all(
			TEMPLATES,
			filters={"whatsapp_account": account, "company": doc.company, "clinic_template": ["is", "set"]},
			fields=[
				"name",
				"template_name",
				"actual_name",
				"language_code",
				"language",
				"clinic_template",
				"status",
				"id",
			],
		)
		if not rows:
			return 0
		remote = _remote_templates(doc)
		changed, mismatched = 0, []
		for row in rows:
			found = remote.get(((row.actual_name or row.template_name).lower(), row.language_code))
			entry = templates.get(row.clinic_template)
			if not found or not entry or row.language not in entry.text:
				continue
			status = found.get("status")
			if _remote_body(found) != body(entry, row.language):
				status = MISMATCH
				mismatched.append(row.template_name)
			values = {"status": status, "id": found.get("id")}
			if values != {"status": row.status, "id": row.id}:
				frappe.db.set_value(TEMPLATES, row.name, values, update_modified=False)
				changed += 1
		if mismatched:
			frappe.log_error(
				title="WhatsApp template text differs at Meta",
				message=f"{account}: " + ", ".join(sorted(mismatched)),
			)
		return changed


def _remote_body(template: dict) -> str | None:
	for component in template.get("components") or []:
		if component.get("type") == "BODY":
			return component.get("text")
	return None


def _remote_templates(account) -> dict:
	url = f"{account.url}/{account.version}/{account.business_id}/message_templates"
	params = {"fields": "name,language,status,id,components", "limit": 100}
	headers = {"authorization": f"Bearer {account.get_password('token')}"}
	found = {}
	for _page in range(50):
		response = requests.get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
		response.raise_for_status()
		data = response.json()
		for item in data.get("data") or []:
			found[(item.get("name"), item.get("language"))] = item
		url, params = (data.get("paging") or {}).get("next"), None
		if not url:
			break
	return found


# --- tests -----------------------------------------------------------------------------------------


def http_allowed() -> bool:
	"""In tests, frappe_whatsapp's HTTP is reached only inside allow_http_in_tests (contract §5)."""
	return not frappe.flags.in_test or bool(getattr(frappe.local, "clinic_whatsapp_http", False))


@contextmanager
def allow_http_in_tests():
	previous = getattr(frappe.local, "clinic_whatsapp_http", False)
	frappe.local.clinic_whatsapp_http = True
	try:
		yield
	finally:
		frappe.local.clinic_whatsapp_http = previous


# --- install and migrate ---------------------------------------------------------------------------


def ensure_setup() -> None:
	"""The Custom Fields that tie a template copy to its registry entry and a message to its log (or,
	for a client's message, to its Clinic Inbound Message)."""
	if not frappe.db.exists("DocType", TEMPLATES):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			MESSAGE: [
				{
					"fieldname": "clinic_message_log",
					"label": "Clinic Message Log",
					"fieldtype": "Link",
					"options": LOG,
					"read_only": 1,
					"insert_after": "reference_name",
					"search_index": 1,
					"description": "The platform's log of this message (an erasure deletes both).",
					"module": "Clinic Network",
				},
				{
					"fieldname": "clinic_inbound_message",
					"label": "Clinic Inbound Message",
					"fieldtype": "Link",
					"options": "Clinic Inbound Message",
					"read_only": 1,
					"insert_after": "clinic_message_log",
					"search_index": 1,
					"description": "The client's message this row records, without its content (deleted with it).",
					"module": "Clinic Network",
				},
			],
			TEMPLATES: [
				{
					"fieldname": "clinic_template",
					"label": "Clinic Template",
					"fieldtype": "Data",
					"read_only": 1,
					"insert_after": "template_name",
					"search_index": 1,
					"description": "The platform's template this row copies, for its clinic.",
					"module": "Clinic Network",
				}
			],
		},
		update=True,
	)


def parameter(value) -> str:
	"""A template parameter as Meta takes it: no newline or tab, no run of more than three spaces
	(spec-a3b, difference 7)."""
	text = re.sub(r"[\r\n\t]+", " ", str(value if value is not None else ""))
	return re.sub(r" {4,}", "   ", text).strip()


def as_body_param(entry: templates.Template, values) -> str:
	"""WhatsApp Message.body_param: a JSON object of the variables, in order (upstream sends the
	values in that order)."""
	return json.dumps({v: parameter(x) for v, x in zip(entry.variables, values, strict=True)})
