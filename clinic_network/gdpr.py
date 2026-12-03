"""GDPR records per clinic (spec 5.1 "GDPR records", 7 "GDPR baseline"; specs/009-gdpr-records).

Contract: specs/009-gdpr-records/contracts/gdpr.md. Four `direct` DocTypes the clinic keeps as
controller: Data Subject Request, Breach Record, Processing Record, Retention Rule. The platform,
as processor, adds two `platform` records: Clinic GDPR Settings (the Processing Record template)
and Clinic Breach Incident (a breach it found, told to each affected clinic separately).

- Data Subject Request: due 30 days after receipt; reminders before and after the due date;
  access and portability run B1's patient export and log the disclosure; erasure checks each of
  the patient's records against the clinic's Retention Rules, records what was kept and why, and
  deletes only what no rule keeps, with the admin's own permissions.
- Breach Record: the clinic's own, or one per clinic from a platform incident. The authority
  deadline is the hours of the clinic's country profile (72 without one) after the clinic became
  aware; `breach_notice` drafts the notices to the regulator and the people affected.
- Processing Record: one per clinic, pre-filled from the platform template at signup.
- Retention Rule: per DocType; read by erasure, and by the purge notices (the clinic keeps its
  export for as long as its rules say: the platform deletes at the end of the export window).
"""

import contextlib
import json
import os

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_to_date,
	add_years,
	cint,
	date_diff,
	escape_html,
	formatdate,
	get_datetime,
	getdate,
	now_datetime,
	today,
)

from clinic_network import api, audit, countries, lifecycle, tenancy, transaction
from clinic_network.data import clinic_doctypes, export, notices
from clinic_network.transaction import TransactionLost

DSR = "Data Subject Request"
BREACH = "Breach Record"
PROCESSING = "Processing Record"
RETENTION = "Retention Rule"
SETTINGS = "Clinic GDPR Settings"
INCIDENT = "Clinic Breach Incident"
INCIDENT_CLINIC = "Clinic Breach Incident Clinic"

DUE_DAYS = 30  # GDPR Art. 12(3): one month
AUTHORITY_HOURS = countries.DEFAULT_AUTHORITY_HOURS  # GDPR Art. 33(1); a profile may set others
OVERDUE_REMINDER_EVERY = 7  # days
DUE_SOON_DAYS = 7  # Clinic GDPR Settings.due_soon_days when unset
OPEN, IN_PROGRESS, COMPLETED, REFUSED = "Open", "In Progress", "Completed", "Refused"
CLOSED = (COMPLETED, REFUSED)
EXPORT_RIGHTS = ("Access", "Portability")
ERASURE = "Erasure"
CLINIC_SOURCE, PLATFORM_SOURCE = "Clinic", "Platform"
NOT_REQUIRED, REQUIRED = "Not required", "Required"
LAST_RECORD = "Patient's last record"
PLATFORM_ROLES = frozenset({"Platform Admin", "System Manager", "Administrator"})

# Records an erasure request never erases: the clinic's own account of what it did with the
# person's data and their requests (GDPR Art. 5(2), accountability), and the access audit trail.
ACCOUNTABILITY = (DSR, BREACH, PROCESSING, RETENTION, "Clinic Audit Log", "Clinic Data Export")
# Set only by this module: a client may not send them (REST, Data Import).
DSR_SYSTEM_FIELDS = (
	"due_on",
	"completed_on",
	"export",
	"disclosed_on",
	"erasure_review",
	"erasure_reviewed_on",
	"erased_on",
	"due_soon_reminded",
	"overdue_reminded_on",
)
# What the platform reported on a Breach Record it made; the clinic adds to the rest.
PLATFORM_BREACH_FIELDS = (
	"source",
	"incident",
	"detected_on",
	"aware_on",
	"clinic_notified_on",
	"description",
)
INCIDENT_ROW_SYSTEM_FIELDS = ("notified_on", "breach_record")

# The record of processing activities (GDPR Art. 30(1)), with the platform's defaults. Used where
# Clinic GDPR Settings leaves a field empty. {clinic_name} is replaced by the clinic's name.
ART30_FIELDS = (
	"controller",
	"dpo_contact",
	"purposes",
	"data_subjects",
	"personal_data",
	"recipients",
	"processors",
	"transfers",
	"retention",
	"security_measures",
)
DEFAULT_TEMPLATE = {
	"controller": "{clinic_name}",
	"dpo_contact": "",
	"purposes": (
		"Providing health care to the clinic's patients: appointments, clinical records, "
		"assessments, prescriptions, billing and communication with patients."
	),
	"data_subjects": "Patients and their guardians or emergency contacts; the clinic's staff.",
	"personal_data": (
		"Identification and contact details; health data (special category, Art. 9): clinical notes, "
		"assessments, diagnoses, medications, appointments; billing and payment details."
	),
	"recipients": (
		"The clinic's staff on a need-to-know basis; other providers and payers with the patient's "
		"consent or where the law requires it."
	),
	"processors": (
		"The platform operator (hosting, software, backups, support under clinic-approved grants), "
		"under its data processing agreement."
	),
	"transfers": "None, unless listed here by the clinic.",
	"retention": "As set in the clinic's Retention Rules after the country review.",
	"security_measures": (
		"Per-clinic isolation and encryption keys; field encryption of sensitive notes; access audit "
		"log with tamper evidence; two-factor sign-in for staff; encrypted, tested backups."
	),
}


# --- shared helpers --------------------------------------------------------------------------------


def due_on(received_on) -> str:
	return str(add_days(getdate(received_on), DUE_DAYS))


def _admin_clinic(capability: str | None = None) -> str:
	"""The request's clinic, if the caller is its admin on its address (the export's rule:
	export._clinic_for_admin; never from an argument), and the clinic may do `capability`."""
	company = export._clinic_for_admin()
	if capability and not lifecycle.can(company, capability):
		frappe.throw(_("This clinic can't do this in its current state."), frappe.PermissionError)
	return company


def _own_request(name: str, company: str):
	if not isinstance(name, str) or not name:
		frappe.throw(_("Data Subject Request not found."), frappe.PermissionError)
	doc = frappe.get_doc(DSR, name) if frappe.db.exists(DSR, name) else None
	if not doc or doc.company != company:
		frappe.throw(_("Data Subject Request not found."), frappe.PermissionError)
	return doc


def _system_set(doctype: str, name: str, values: dict) -> None:
	"""A field only this module sets, on a record of the caller's own clinic."""
	frappe.db.set_value(doctype, name, values)


def _alert(users: list[str], subject: str, message: str, doctype: str, name: str) -> None:
	for user in users:
		alert = frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
				"email_content": message,
				"document_type": doctype,
				"document_name": name,
			}
		)
		# The system tells a clinic's own users about their clinic's own record.
		alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _mail(to: list[str], subject: str, message: str, doctype: str, name: str) -> None:
	"""Email beside the in-app alert; a mail problem (no outgoing account) is logged, never fatal."""
	try:
		frappe.sendmail(
			recipients=to, subject=subject, message=message, reference_doctype=doctype, reference_name=name
		)
	except Exception as error:
		frappe.log_error(
			title=f"Clinic GDPR mail not sent: {type(error).__name__}", reference_doctype=doctype
		)
		frappe.clear_messages()


def _clinic_recipients(company: str) -> list[str]:
	return notices.recipients(company, frappe.db.get_value("Clinic Account", company, "primary_contact"))


def _clinic_name(company: str) -> str:
	return frappe.db.get_value("Clinic Account", company, "clinic_name") or company


def _restore(doc, fields) -> None:
	"""Put back what a client sent for fields only this module sets."""
	before = None if doc.is_new() else doc.get_doc_before_save()
	for field in fields:
		doc.set(field, before.get(field) if before else None)


# --- Data Subject Request --------------------------------------------------------------------------


def validate_request(doc) -> None:
	"""Data Subject Request.validate"""
	if not doc.flags.get("gdpr_system"):
		_restore(doc, DSR_SYSTEM_FIELDS)
	if not doc.received_on:
		doc.received_on = today()
	before = None if doc.is_new() else doc.get_doc_before_save()
	if before and str(getdate(before.received_on)) != str(getdate(doc.received_on)):
		# the 30 days run from the recorded receipt: an overdue request can't be made current again
		frappe.throw(_("The date a request was received can't be changed."))
	if getdate(doc.received_on) > getdate(today()):
		frappe.throw(_("A request can't be received in the future."))
	doc.due_on = due_on(doc.received_on)
	if doc.handled_by and tenancy.user_clinics(doc.handled_by) != {doc.company}:
		frappe.throw(_("The handler must be a member of this clinic."))
	if doc.status not in CLOSED:
		doc.completed_on = None
		return
	if not (doc.response or "").strip():
		frappe.throw(_("Write the response before closing the request."))
	if not doc.completed_on:
		doc.completed_on = today()
	if doc.status == COMPLETED and doc.export and not doc.disclosed_on:
		if frappe.db.get_value("Clinic Data Export", doc.export, "status") != export.READY:
			frappe.throw(_("The export for this request isn't ready yet."))
		doc.disclosed_on = now_datetime()
		doc.flags.gdpr_disclosed = True


def after_request_saved(doc) -> None:
	"""Data Subject Request.on_update"""
	if doc.flags.pop("gdpr_disclosed", None):
		audit.enqueue(
			doc,
			"export",
			f"Data subject request ({doc.right}): export {doc.export} disclosed to the data subject",
		)


@frappe.whitelist(methods=["POST"])
def request_export(request: str) -> str:
	"""Clinic admin: the patient export for an access or portability request (B1's
	export.export_patient). Allowed while the clinic may export (a Suspended clinic still answers
	its data subjects). Returns the export, the one already made for the request if usable."""
	company = _admin_clinic()
	doc = _own_request(request, company)
	if doc.right not in EXPORT_RIGHTS:
		frappe.throw(_("Only access and portability requests get an export."))
	if not doc.patient:
		frappe.throw(_("Link the request to the patient first."))
	if doc.status in CLOSED:
		frappe.throw(_("This request is closed."))
	frappe.db.get_value(DSR, doc.name, "name", for_update=True)  # one export per request
	current = frappe.db.get_value(DSR, doc.name, "export")
	if current and frappe.db.get_value("Clinic Data Export", current, "status") in (
		*export.PENDING,
		export.READY,
	):
		return current
	name = export.export_patient(company, doc.patient)
	_system_set(DSR, doc.name, {"export": name, "status": IN_PROGRESS if doc.status == OPEN else doc.status})
	audit.enqueue(doc, "export", f"Data subject request ({doc.right}): patient export {name} requested")
	return name


# --- erasure ---------------------------------------------------------------------------------------


def _rules(company: str) -> dict[str, frappe._dict]:
	rows = frappe.get_all(
		RETENTION,
		filters={"company": company, "disabled": 0},
		fields=["name", "document_type", "retention_years", "counted_from", "legal_basis", "country"],
	)
	return {r.document_type: r for r in rows}


def _linked_to_patient(doctype: str, company: str, patient: str) -> set[str]:
	"""Records of `doctype` with a Link field naming the patient (not carriers such as a Contact or
	Communication, which can hold other people's data too)."""
	names: set[str] = set()
	for df in frappe.get_meta(doctype).get_link_fields():
		if df.options == "Patient":
			names.update(
				frappe.get_all(doctype, filters={"company": company, df.fieldname: patient}, pluck="name")
			)
	return names


def erasure_plan(company: str, patient: str) -> list[dict]:
	"""Per DocType holding the patient's records: how many are kept and why, and which may be
	erased now. Never trusts a stored review: computed when asked."""
	builder = export._Builder(company, export.CLINIC)
	selected = builder._patient_selection(patient)
	rules = _rules(company)
	created = {
		dt: dict(
			frappe.get_all(dt, filters={"name": ["in", names]}, fields=["name", "creation"], as_list=True)
		)
		for dt, names in selected.items()
	}
	# The patient's last record: their care, not the clinic's own records about the request (M3).
	last = max(
		(c for dt, rows in created.items() if dt not in ACCOUNTABILITY for c in rows.values() if c),
		default=None,
	)
	on = getdate(today())
	plan = []
	for doctype, names in selected.items():
		row = {"doctype": doctype, "total": len(names), "kept": 0, "erasable": 0, "names": []}
		rule = rules.get(doctype)
		if doctype in ACCOUNTABILITY:
			row["kept"], row["reason"] = (
				len(names),
				_("The clinic's record of its processing (accountability)"),
			)
			plan.append(row)
			continue
		if doctype == "Patient":
			plan.append(row)  # decided once the other records are
			continue
		direct = _linked_to_patient(doctype, company, patient)
		carriers = [n for n in names if n not in direct]
		if carriers:
			row["kept"] += len(carriers)
			row["carriers"] = len(carriers)
		if not rule:
			row["kept"] += len(names) - len(carriers)
			row["reason"] = _("Kept: no Retention Rule for this DocType (set one after the country review)")
		else:
			until = None
			for name in sorted(direct):
				anchor = last if rule.counted_from == LAST_RECORD else created[doctype].get(name)
				keep_until = add_years(getdate(anchor), rule.retention_years or 0)
				if keep_until > on:
					row["kept"] += 1
					until = max(until or keep_until, keep_until)
				else:
					row["erasable"] += 1
					row["names"].append(name)
			row["reason"] = _rule_reason(rule, until)
			if until:
				row["keep_until"] = str(until)
		if carriers:
			row["reason"] += "; " + _(
				"{0} linked through another record (it may hold other people's data): review by hand"
			).format(len(carriers))
		plan.append(row)
	for doctype in builder.excluded:  # withheld by a clinical app (clinic_export_exclude)
		count = len(_linked_to_patient(doctype, company, patient))
		plan.append(
			{
				"doctype": doctype,
				"total": count,
				"kept": count,
				"erasable": 0,
				"names": [],
				"reason": _("Kept: withheld by its clinical app; review by hand"),
			}
		)
	_decide_patient(plan, rules.get("Patient"), created.get("Patient", {}), patient, on)
	return plan


def _rule_reason(rule, until) -> str:
	text = _("Retention Rule {0}: {1} years from {2}; {3} ({4})").format(
		rule.name, rule.retention_years, rule.counted_from.lower(), rule.legal_basis, rule.country
	)
	return text + ("; " + _("kept until {0}").format(until) if until else "")


def _decide_patient(plan: list[dict], rule, created: dict, patient: str, on) -> None:
	row = next((r for r in plan if r["doctype"] == "Patient"), None)
	if not row:
		return
	others_kept = any(r["kept"] for r in plan if r["doctype"] not in (*ACCOUNTABILITY, "Patient"))
	if others_kept:
		row.update(kept=1, reason=_("Kept: other records of the patient are kept"))
	elif not rule:
		row.update(
			kept=1, reason=_("Kept: no Retention Rule for this DocType (set one after the country review)")
		)
	else:
		keep_until = add_years(getdate(created.get(patient)), rule.retention_years or 0)
		if keep_until > on:
			row.update(kept=1, reason=_rule_reason(rule, keep_until), keep_until=str(keep_until))
		else:
			row.update(erasable=1, names=[patient], reason=_rule_reason(rule, None))


def _not_deleted(error: Exception) -> str:
	"""Why a record wasn't deleted, without its message (it can quote record values)."""
	if isinstance(error, frappe.PermissionError):
		why = _("you have no permission to delete these records")
	elif isinstance(error, frappe.LinkExistsError):
		why = _("other records link to it")
	else:
		why = _("an error occurred")
	return _("not deleted ({0}): {1}").format(type(error).__name__, why)


def _erasure_request(request: str, capability: str):
	company = _admin_clinic(capability)
	doc = _own_request(request, company)
	if doc.right != ERASURE:
		frappe.throw(_("This isn't an erasure request."))
	if not doc.patient:
		frappe.throw(_("Link the request to the patient first."))
	if doc.status in CLOSED:
		frappe.throw(_("This request is closed."))
	if frappe.db.get_value("Patient", doc.patient, "company") != company:
		frappe.throw(_("This patient isn't a patient of the clinic."), frappe.PermissionError)
	frappe.db.get_value(DSR, doc.name, "name", for_update=True)  # one review or erasure at a time
	return doc


def _patient_exports(company: str, patient: str, statuses) -> list[str]:
	return frappe.get_all(
		"Clinic Data Export",
		filters={"company": company, "kind": export.PATIENT, "patient": patient, "status": ["in", statuses]},
		pluck="name",
	)


def _expire_patient_exports(company: str, patient: str) -> None:
	"""The ZIPs of the patient's ready exports hold what was just erased: their files go now, the
	records stay (accountability) as Expired (review L1)."""
	for name in _patient_exports(company, patient, (export.READY,)):
		with contextlib.suppress(FileNotFoundError):
			os.remove(export.export_path(frappe.get_doc("Clinic Data Export", name)))
		_system_set("Clinic Data Export", name, {"status": export.EXPIRED})


def _stored(plan: list[dict]) -> str:
	return json.dumps([{k: v for k, v in r.items() if k != "names"} for r in plan], indent=1, sort_keys=True)


@frappe.whitelist(methods=["POST"])
def review_erasure(request: str) -> list[dict]:
	"""Clinic admin: what an erasure would keep and why; recorded on the request."""
	doc = _erasure_request(request, "write")
	plan = erasure_plan(doc.company, doc.patient)
	_system_set(DSR, doc.name, {"erasure_review": _stored(plan), "erasure_reviewed_on": now_datetime()})
	return [{k: v for k, v in r.items() if k != "names"} for r in plan]


@frappe.whitelist(methods=["POST"])
def erase(request: str) -> list[dict]:
	"""Clinic admin: delete the records no Retention Rule keeps (plan computed again now), with the
	admin's own delete permissions, permanently (no Deleted Document copy). What can't be deleted
	is kept, with the error class as its reason. The Patient goes last, only if nothing else of
	theirs is kept."""
	doc = _erasure_request(request, "write")
	if _patient_exports(doc.company, doc.patient, export.PENDING):
		frappe.throw(_("An export of this patient is being prepared: erase once it is ready."))
	plan = erasure_plan(doc.company, doc.patient)
	patient_row = next((r for r in plan if r["doctype"] == "Patient"), None)
	for row in sorted(plan, key=lambda r: r["doctype"] == "Patient"):
		row["erased"] = 0
		others = [r for r in plan if r is not row and r["doctype"] not in ACCOUNTABILITY]
		if row is patient_row and any(r["kept"] or r.get("failed") for r in others):
			if row["erasable"]:
				row.update(kept=1, erasable=0, reason=_("Kept: other records of the patient are kept"))
			continue
		errors: dict[str, Exception] = {}
		for name in row.pop("names"):
			try:
				with transaction.atomic("clinic_gdpr_erase"):
					frappe.delete_doc(row["doctype"], name, delete_permanently=True)
					_remove_traces(row["doctype"], name)
				row["erased"] += 1
			except TransactionLost:
				raise
			except Exception as error:
				row["failed"] = row.get("failed", 0) + 1
				row["kept"] += 1
				errors.setdefault(type(error).__name__, error)
				frappe.clear_messages()
		for error in errors.values():
			row["reason"] = f"{row.get('reason', '')}; " + _not_deleted(error)
		row["erasable"] = 0
		row.pop("names", None)
	for row in plan:
		row.pop("names", None)
	if any(r.get("erased") for r in plan):
		_expire_patient_exports(doc.company, doc.patient)
	_system_set(DSR, doc.name, {"erasure_review": _stored(plan), "erased_on": now_datetime()})
	return plan


def _remove_traces(doctype: str, name: str) -> None:
	"""Versions and Comments of an erased record, now and in the same savepoint: Frappe removes
	them in a job after the commit, which may fail and leave the values in a Version (review L2)."""
	frappe.db.delete("Version", {"ref_doctype": doctype, "docname": name})
	frappe.db.delete("Comment", {"reference_doctype": doctype, "reference_name": name})


# --- Breach Record ---------------------------------------------------------------------------------


def validate_breach(doc) -> None:
	"""Breach Record.validate"""
	platform = doc.flags.get("gdpr_platform")
	if doc.is_new() and not platform:
		if doc.source not in (None, "", CLINIC_SOURCE) or doc.incident or doc.clinic_notified_on:
			frappe.throw(_("Only the platform records a breach it reported."))
		doc.source = CLINIC_SOURCE
	before = None if doc.is_new() else doc.get_doc_before_save()
	if before and not platform:
		# decided on the stored record, so clearing `source` unlocks nothing (review M1)
		locked = PLATFORM_BREACH_FIELDS if before.source == PLATFORM_SOURCE else ("source", "incident")
		changed = [f for f in locked if str(before.get(f) or "") != str(doc.get(f) or "")]
		if changed:
			frappe.throw(_("What the platform reported can't be changed: {0}").format(", ".join(changed)))
	if get_datetime(doc.detected_on) > now_datetime():
		frappe.throw(_("A breach can't be detected in the future."))
	if not doc.aware_on:
		doc.aware_on = doc.clinic_notified_on if doc.source == PLATFORM_SOURCE else doc.detected_on
	if before and (before.status != "Open" or before.authority_notified_on):
		# settled: a later profile change doesn't rewrite a past deadline (review L2)
		doc.authority_deadline = before.authority_deadline
	else:
		hours = countries.authority_hours(doc.company)
		doc.authority_deadline = add_to_date(get_datetime(doc.aware_on), hours=hours)
	if doc.authority_notification == NOT_REQUIRED and not (doc.not_required_reason or "").strip():
		frappe.throw(_("Record why the authority doesn't need to be notified."))
	if doc.status == "Closed" and doc.authority_notification == REQUIRED and not doc.authority_notified_on:
		frappe.throw(_("Record when the authority was notified before closing."))


def validate_incident(doc) -> None:
	"""Clinic Breach Incident.validate (platform record)."""
	before = None if doc.is_new() else doc.get_doc_before_save()
	old_rows = {r.name: r for r in (before.clinics if before else [])}
	notified_before = [r for r in old_rows.values() if r.breach_record]
	if not doc.flags.get("gdpr_system"):
		for row in doc.clinics:
			old = old_rows.get(row.name)
			for field in INCIDENT_ROW_SYSTEM_FIELDS:
				row.set(field, old.get(field) if old else None)
		kept = {r.name for r in doc.clinics}
		for old in notified_before:
			current = next((r for r in doc.clinics if r.name == old.name), None)
			if old.name not in kept or current.company != old.company:
				frappe.throw(_("A clinic that was notified stays on the incident."))
		if notified_before and before and (before.description or "") != (doc.description or ""):
			frappe.throw(_("The description was sent to the clinics and can't change."))
	seen = set()
	for row in doc.clinics:
		if row.company in seen:
			frappe.throw(_("Clinic {0} is listed twice.").format(row.company))
		seen.add(row.company)
		account = frappe.db.get_value(
			"Clinic Account", row.company, ["clinic_name", "purged_on"], as_dict=True
		)
		if not account:
			frappe.throw(_("{0} isn't a clinic.").format(row.company))
	_refuse_clinic_names(doc)


def _refuse_clinic_names(doc) -> None:
	"""What one clinic is told must not name another: the description goes to every listed clinic."""
	text = " ".join(
		str(doc.get(f) or "") for f in ("title", "description", "data_affected", "actions")
	).casefold()
	for row in doc.clinics:
		names = {row.company, _clinic_name(row.company)}
		if any(n and n.casefold() in text for n in names):
			frappe.throw(_("Don't name a clinic in what is sent to the clinics: {0}").format(row.company))


@frappe.whitelist(methods=["POST"])
def notify_breach(incident: str) -> list[str]:
	"""Platform: give each listed clinic not yet told its own Breach Record, and tell its admins.
	Each clinic sees only its own record. Returns the Breach Records made now."""
	tenancy.only_platform(PLATFORM_ROLES)  # access class too, not a deny-list (PR #49 review L3)
	if not isinstance(incident, str) or not frappe.db.exists(INCIDENT, incident):
		frappe.throw(_("Breach incident not found."), frappe.PermissionError)
	frappe.db.get_value(INCIDENT, incident, "name", for_update=True)
	doc = frappe.get_doc(INCIDENT, incident)
	doc.check_permission("write")
	made = []
	now = now_datetime()
	for row in doc.clinics:
		if row.breach_record:
			continue
		if frappe.db.get_value("Clinic Account", row.company, "purged_on"):
			continue  # nothing of the clinic is left to breach, and nobody to tell
		description = doc.description
		if doc.actions:
			description += "\n\n" + _("Actions taken by the platform:") + "\n" + doc.actions
		with api.cross_clinic("breach notification to an affected clinic"):
			record = frappe.get_doc(
				{
					"doctype": BREACH,
					"company": row.company,
					"source": PLATFORM_SOURCE,
					"incident": doc.name,
					"detected_on": doc.detected_on,
					"clinic_notified_on": now,
					"aware_on": now,
					"description": description,
					"data_affected": doc.data_affected,
					"people_affected": row.people_affected,
				}
			)
			record.flags.gdpr_platform = True
			record.insert(
				ignore_permissions=True
			)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
			_tell_clinic(record)
		row.breach_record, row.notified_on = record.name, now
		made.append(record.name)
	if made and doc.status == "Open":
		doc.status = "Notified"
	doc.flags.gdpr_system = True
	doc.save()
	return made


def _regulator(profile) -> str:
	return profile.regulator_name if profile else _("your supervisory authority")


def _tell_clinic(record) -> None:
	to = list(_clinic_recipients(record.company))
	officer = countries.information_officer(record.company)
	if officer and officer not in to:
		to.append(officer)
	if not to:
		frappe.log_error(title=f"Breach notice has no recipient: {record.company}", reference_doctype=BREACH)
		return
	deadline = frappe.utils.format_datetime(record.authority_deadline)
	hours = countries.authority_hours(record.company)
	regulator = _regulator(countries.profile_of(record.company))
	subject = _("{0}: a personal data breach may affect your clinic").format(_clinic_name(record.company))
	message = "".join(
		[
			"<p>",
			_("The platform has found a personal data breach that may affect your clinic's data."),
			"</p><p>",
			escape_html(record.description or "").replace("\n", "<br>"),
			"</p><p>",
			_(
				"Your clinic is the data controller (responsible party). If the breach must be reported, "
				"notify {0} by {1} ({2} hours from this notice), and record what you did in Breach "
				"Record {3}. The Breach Record drafts the notices to the regulator and to the people "
				"affected."
			).format(escape_html(regulator), deadline, hours, record.name),
			"</p>",
		]
	)
	_mail(to, subject, message, BREACH, record.name)
	_alert(to, subject, message, BREACH, record.name)


NOTICE_AUDIENCES = ("authority", "people")


def _notice_rows(rows) -> str:
	cells = []
	for label, value in rows:
		value = str(value or "").strip()
		if value:
			text = escape_html(value).replace("\n", "<br>")
			cells.append(f"<tr><th>{escape_html(label)}</th><td>{text}</td></tr>")
	return "<table class='table table-bordered'>" + "".join(cells) + "</table>"


@frappe.whitelist()
def breach_notice(record: str, audience: str) -> str:
	"""A draft of the clinic's notice about a Breach Record, as HTML for the clinic to send itself:
	to the regulator (`audience` "authority") or to the people affected ("people"). Every value is
	escaped. The caller needs read permission on the record; anyone else gets "not found"."""
	if audience not in NOTICE_AUDIENCES:
		frappe.throw(_("Choose a notice to the regulator or to the people affected."))
	if (
		not isinstance(record, str)
		or not frappe.db.exists(BREACH, record)
		or not frappe.has_permission(BREACH, "read", doc=record)
	):
		frappe.clear_messages()  # has_permission's own message would tell "exists" from "not found"
		frappe.throw(_("Breach Record not found."), frappe.PermissionError)
	doc = frappe.get_doc(BREACH, record)
	profile = countries.profile_of(doc.company)
	officer = countries.information_officer(doc.company)
	officer_text = f"{frappe.utils.get_fullname(officer)} <{officer}>" if officer else ""
	regulator = _regulator(profile)
	people = doc.people_affected and str(doc.people_affected)
	if doc.people_description:
		people = f"{people or ''} {doc.people_description}".strip()
	facts = [
		(_("What happened"), doc.description),
		(_("Detected on"), frappe.utils.format_datetime(doc.detected_on)),
		(_("Personal information involved"), doc.data_affected),
		(_("Possible consequences"), doc.consequences),
		(_("Measures taken"), doc.actions),
		(_("What you can do"), doc.recommendations),
		(_("Who may have the information, if known"), doc.unauthorised_party),
	]
	if audience == "authority":
		title = _("Notice of a personal data breach to {0}").format(regulator)
		rows = [
			(_("Regulator"), regulator),
			(_("How to notify"), profile and profile.regulator_contact),
			(_("Law"), profile and profile.law_name),
			(_("Responsible party"), _clinic_name(doc.company)),
			(_("Information Officer"), officer_text),
			(_("Became aware on"), frappe.utils.format_datetime(doc.aware_on)),
			(_("People affected"), people),
			*facts,
		]
	else:
		title = _("A personal data breach that may affect you")
		rows = [
			(_("From"), _clinic_name(doc.company)),
			*facts,
			(_("Who to contact"), officer_text),
			(
				_("Your right to complain"),
				regulator
				+ (f" ({profile.regulator_contact})" if profile and profile.regulator_contact else ""),
			),
		]
	return f"<h3>{escape_html(title)}</h3>" + _notice_rows(rows)


# --- Processing Record -----------------------------------------------------------------------------


def template() -> dict:
	settings = frappe.get_cached_doc(SETTINGS)
	values = {f: settings.get(f) or DEFAULT_TEMPLATE[f] for f in ART30_FIELDS}
	return {"template_version": settings.template_version or "1", **values}


def ensure_processing_record(company: str) -> str | None:
	"""The clinic's Processing Record, made from the platform template if it has none."""
	if existing := frappe.db.get_value(PROCESSING, {"company": company}):
		return existing
	values = template()
	clinic = _clinic_name(company)
	for field in ART30_FIELDS:
		values[field] = (values[field] or "").replace("{clinic_name}", clinic)
	with api.cross_clinic("processing record pre-filled from the platform template"):
		doc = frappe.get_doc({"doctype": PROCESSING, "company": company, **values})
		doc.flags.gdpr_system = True
		doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return doc.name


def validate_processing_record(doc) -> None:
	"""Processing Record.validate: made only from the template (one per clinic)."""
	if doc.is_new() and not doc.flags.get("gdpr_system"):
		frappe.throw(
			_("Each clinic has one Processing Record, made for it at signup."), frappe.PermissionError
		)
	if not doc.flags.get("gdpr_system"):
		_restore(doc, ("template_version",))


# --- Retention Rule --------------------------------------------------------------------------------


def validate_rule(doc) -> None:
	"""Retention Rule.validate"""
	if doc.document_type not in clinic_doctypes():
		frappe.throw(_("{0} doesn't hold clinic records.").format(doc.document_type))
	if (doc.retention_years or 0) < 0:
		frappe.throw(_("The retention period can't be negative."))
	if not doc.disabled and frappe.db.exists(
		RETENTION,
		{"company": doc.company, "document_type": doc.document_type, "disabled": 0, "name": ["!=", doc.name]},
	):
		frappe.throw(_("The clinic already has a Retention Rule for {0}.").format(doc.document_type))


def _remind_retention(company: str) -> None:
	"""At each purge notice: the clinic's rules that still run tell it what its export must keep."""
	rules = frappe.get_all(
		RETENTION,
		filters={"company": company, "disabled": 0},
		fields=["document_type", "retention_years", "legal_basis", "country"],
		order_by="document_type asc",
	)
	if not rules:
		return
	to = _clinic_recipients(company)
	if not to:
		return
	subject = _("{0}: keep your export for your retention duties").format(_clinic_name(company))
	items = "".join(
		"<li>"
		+ _("{0}: {1} years ({2}, {3})").format(
			escape_html(_(r.document_type)),
			r.retention_years,
			escape_html(r.legal_basis),
			escape_html(r.country),
		)
		+ "</li>"
		for r in rules
	)
	message = (
		"<p>"
		+ _(
			"The platform deletes all of your clinic's records at the end of the export window. Your "
			"clinic's Retention Rules say these records must be kept longer; keep your export for as "
			"long as they require:"
		)
		+ f"</p><ul>{items}</ul>"
	)
	_alert(to, subject, message, "Clinic Account", company)


# --- lifecycle listener and daily job --------------------------------------------------------------


def on_lifecycle_event(event, method=None):
	"""Clinic Lifecycle Event after_insert: inside the transition, quick, never raises for a GDPR
	problem (the daily job repairs a missing Processing Record)."""
	if event.event == lifecycle.TRANSITION and not event.from_status:
		_safely(ensure_processing_record, event.company)
	elif event.event == lifecycle.PURGE_NOTICE:
		_safely(_remind_retention, event.company)


def _safely(fn, *args) -> None:
	try:
		with transaction.atomic("clinic_gdpr_listener"):
			fn(*args)
	except TransactionLost:
		raise
	except Exception:
		frappe.log_error(title=f"Clinic GDPR: {fn.__name__} failed")


def daily() -> None:
	"""Scheduler: reminders for open requests, and a Processing Record for every live clinic."""
	_remind_requests()
	accounts = frappe.get_all(
		"Clinic Account",
		filters={"status": ["not in", (lifecycle.ARCHIVED,)], "purged_on": ["is", "not set"]},
		pluck="name",
	)
	for company in accounts:
		_safely(ensure_processing_record, company)


def _remind_requests() -> None:
	# An unset Int of a Single reads as 0: 0 means the default.
	soon = cint(frappe.db.get_single_value(SETTINGS, "due_soon_days")) or DUE_SOON_DAYS
	on = getdate(today())
	requests = frappe.get_all(
		DSR,
		filters={"status": ["in", (OPEN, IN_PROGRESS)]},
		fields=["name", "company", "due_on", "handled_by", "due_soon_reminded", "overdue_reminded_on"],
	)
	for r in requests:
		due = getdate(r.due_on)
		if due < on:
			if r.overdue_reminded_on and date_diff(on, r.overdue_reminded_on) < OVERDUE_REMINDER_EVERY:
				continue
			subject = _("Data Subject Request {0} is overdue (due {1})").format(r.name, formatdate(due))
			values = {"overdue_reminded_on": on}
		elif date_diff(due, on) <= soon and not r.due_soon_reminded:
			subject = _("Data Subject Request {0} is due on {1}").format(r.name, formatdate(due))
			values = {"due_soon_reminded": 1}
		else:
			continue
		_safely(_send_reminder, r, subject, values)


def _send_reminder(r, subject: str, values: dict) -> None:
	to = set(_clinic_recipients(r.company))
	if r.handled_by and tenancy.user_clinics(r.handled_by) == {r.company}:
		if frappe.db.get_value("User", r.handled_by, "enabled"):
			to.add(r.handled_by)
	frappe.db.set_value(DSR, r.name, values, update_modified=False)
	if not to:
		frappe.log_error(
			title=f"Data subject request reminder has no recipient: {r.company}", reference_doctype=DSR
		)
		return
	message = (
		"<p>" + _("A data subject must be answered within one month of the request (GDPR Art. 12).") + "</p>"
	)
	_alert(sorted(to), subject, message, DSR, r.name)
	_mail(sorted(to), subject, message, DSR, r.name)
