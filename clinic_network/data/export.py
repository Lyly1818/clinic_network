"""Per-clinic and per-patient export (spec 3.5, 3.6, 7 "Access requests", 12 Phase 2).

Contract: specs/006-export-purge/contracts/export-purge.md. A ZIP of JSON and CSV per DocType,
files and a manifest, built by a background job from the scope registry, decrypted for the clinic,
downloadable by the clinic's admins only, every request and download logged in Clinic Audit Log.
"""

import contextlib
import csv
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
import zipfile

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, formatdate, getdate, now_datetime, today

from clinic_network import api, audit, crypto, lifecycle, tenancy, transaction
from clinic_network.classification import REFERENCE_FIELDS
from clinic_network.data import (
	BATCH,
	batches,
	child_rows,
	child_tables,
	clinic_doctypes,
	company_folder,
	files,
	log_failure,
	rows,
)
from clinic_network.data.pdf import text_pdf

EXPORT = "Clinic Data Export"
ADMIN_ROLE = "Clinic Admin"
FORMAT = 1
KEEP_DAYS = 7
CLINIC, PATIENT = "Clinic", "Patient"
QUEUED, RUNNING, READY, FAILED, EXPIRED = "Queued", "Running", "Ready", "Failed", "Expired"
PENDING = (QUEUED, RUNNING)
CANCELLATION = "Cancellation"
JOB_TIMEOUT = 6 * 3600
# A Queued or Running export older than this lost its job (worker killed, queue flushed, deploy).
STALE_HOURS = JOB_TIMEOUT // 3600 + 1
PLATFORM_ADMIN = "Platform Admin"
ADMIN_SOURCE = "Clinic Admin"
MAX_ATTEMPTS = 3  # automatic tries of one export before only the platform can act
CLOSED = "ClinicClosed"  # error of an export whose clinic may no longer export
FOLDER_NAME = re.compile(r"[0-9a-f]{16}")  # data.company_folder
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
# DocTypes a clinical app withholds from every export (author-only content such as psychotherapy
# notes, spec 7), and those withheld from patient exports only. Either hook lists the app's own
# DocTypes; records pointing at a withheld record (its Files, Comments, ...) are withheld too.
EXCLUDE_HOOK, PATIENT_EXCLUDE_HOOK = "clinic_export_exclude", "clinic_patient_export_exclude"


def excluded_doctypes(kind: str) -> set[str]:
	hooks = (EXCLUDE_HOOK, PATIENT_EXCLUDE_HOOK) if kind == PATIENT else (EXCLUDE_HOOK,)
	return {dt for hook in hooks for dt in frappe.get_hooks(hook) or []}


# --- where exports live ----------------------------------------------------------------------------


def folder_path(company: str) -> str:
	"""Outside the public and private file folders: served only by `download`."""
	return frappe.get_site_path("private", "clinic_exports", company_folder(company))


def export_path(doc) -> str:
	return os.path.join(folder_path(doc.company), f"{doc.name}.zip")


# --- who may export -------------------------------------------------------------------------------


def _clinic_for_admin() -> str:
	"""The request's clinic, if the caller is its admin (Clinic Admin or the account's primary
	contact, member of that clinic only) and the clinic may export. Never from an argument."""
	clinic, user = api.current_clinic(), frappe.session.user
	kind, member_of = tenancy.access(user)
	# A support user under a grant gets the clinic's access class too (tenancy.access), but isn't a
	# member: only members export (support access also refuses these methods by name).
	member = tenancy.user_clinics(user) == {clinic}
	if (
		clinic
		and kind == tenancy.CLINIC
		and member_of == clinic
		and member
		and lifecycle.can(clinic, "export")
	):
		if ADMIN_ROLE in frappe.get_roles(user):
			return clinic
		if frappe.db.get_value("Clinic Account", clinic, "primary_contact") == user:
			return clinic
	frappe.throw(_("Only the clinic's admin can export its data."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def request_export() -> str:
	"""Clinic admin: export the whole clinic. Returns the export already queued, if any."""
	company = _clinic_for_admin()
	# One request at a time per clinic: two concurrent POSTs would both find nothing pending.
	frappe.db.get_value("Clinic Account", company, "name", for_update=True)
	for stale in _stale(company, CLINIC):
		_fail_stale(stale.name)
	pending = frappe.get_all(
		EXPORT, filters={"company": company, "kind": CLINIC, "status": ["in", PENDING]}, pluck="name", limit=1
	)
	if pending:
		return pending[0]
	return _queue(company, CLINIC, ADMIN_SOURCE, requested_by=frappe.session.user)


@frappe.whitelist(methods=["GET"])
def download(export: str | None = None):
	"""Clinic admin: stream a ready export of the clinic (the newest full one by default)."""
	company = _clinic_for_admin()
	filters = {"company": company, "status": READY}
	if export:
		filters["name"] = export  # another clinic's export is simply not found
	else:
		filters["kind"] = CLINIC
	found = frappe.get_all(EXPORT, filters=filters, pluck="name", order_by="finished_on desc", limit=1)
	if not found and export:
		frappe.throw(_("This export isn't available."), frappe.PermissionError)
	if not found:
		frappe.respond_as_web_page(
			_("Your export is being prepared"),
			_("Your clinic's export isn't ready yet. Please come back to this page later."),
			http_status_code=404,
		)
		return
	doc = frappe.get_doc(EXPORT, found[0])
	path = export_path(doc)
	# The path is built from the export's own name and a hash of its clinic, never from a request.
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		content = f.read()
	audit.enqueue(doc, "export", "Clinic data export downloaded")
	frappe.local.response.filename = f"clinic-export-{doc.name}.zip"
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"


def export_patient(company: str, patient: str) -> str:
	"""One patient's records as JSON plus a PDF summary (spec 7 "Access requests"), for the Data
	Subject Request task. Callers authorise their actor. Returns the export's name."""
	if not patient or frappe.db.get_value("Patient", patient, "company") != company:
		frappe.throw(_("This patient isn't a patient of the clinic."), frappe.PermissionError)
	return _queue(company, PATIENT, "Patient Request", requested_by=frappe.session.user, patient=patient)


def queue_cancellation_export(company: str) -> str:
	"""Lifecycle listener (Transition to Cancelled): a Cancelled clinic can't reach Desk, so its
	full export is prepared now and kept until purge. Undone with the transition if it rolls back."""
	return _queue(company, CLINIC, CANCELLATION, audit_request=False)


def _queue(company, kind, source, requested_by=None, patient=None, audit_request=True) -> str:
	# The clinic's own record of its request, written by the system: a Suspended or Cancelled
	# clinic can't `write`, and clinic roles hold no create right on exports.
	with api.cross_clinic("clinic data export requested"):
		doc = frappe.get_doc(
			{
				"doctype": EXPORT,
				"company": company,
				"kind": kind,
				"source": source,
				"patient": patient,
				"requested_by": requested_by if requested_by not in (None, "Guest") else None,
				"status": QUEUED,
			}
		)
		doc.insert(ignore_permissions=True)
	if audit_request:
		audit.enqueue(doc, "export", "Clinic data export requested")
	frappe.enqueue(
		"clinic_network.data.export.run_export",
		queue="long",
		timeout=JOB_TIMEOUT,
		export=doc.name,
		enqueue_after_commit=True,
	)
	return doc.name


def _stale(company: str | None = None, kind: str | None = None) -> list[frappe._dict]:
	cutoff = add_to_date(now_datetime(), hours=-STALE_HOURS)
	base = {"company": company} if company else {}
	if kind:
		base["kind"] = kind
	fields = ["name", "company", "kind", "source", "patient", "requested_by"]
	queued = frappe.get_all(
		EXPORT, filters={**base, "status": QUEUED, "creation": ["<", cutoff]}, fields=fields
	)
	running = frappe.get_all(
		EXPORT, filters={**base, "status": RUNNING}, fields=[*fields, "started_on", "creation"]
	)
	return queued + [e for e in running if (e.started_on or e.creation) < cutoff]


def _fail_stale(name: str) -> None:
	_set(name, status=FAILED, error="LostJob", finished_on=now_datetime())


def may_export(company: str) -> bool:
	"""lifecycle.can(company, "export"), read from the database now (not the document cache)."""
	status = frappe.db.get_value("Clinic Account", company, "status")
	return status is None or "export" in lifecycle.ALLOWED[status]


def fail_pending(company: str) -> None:
	"""Purge, before it starts: the clinic's queued or running exports are Failed, so none is
	retried; a job still running drops its ZIP when it ends (run_export)."""
	frappe.db.set_value(
		EXPORT,
		{"company": company, "status": ["in", PENDING]},
		{"status": FAILED, "error": CLOSED, "finished_on": now_datetime()},
	)


def check_exports() -> None:
	"""Daily: an export whose job was lost is marked Failed and, unless an admin asked for it (they
	can ask again), queued again; a Cancelled clinic always has its cancellation export ready or on
	the way. Retries stop after MAX_ATTEMPTS failures, and only while the clinic may export. The
	platform hears of each failed cancellation export, and once when retries stop."""
	for e in _stale():
		_fail_stale(e.name)
		clean_leftovers(e.company)
		if e.source != ADMIN_SOURCE:
			_retry(e.company, e.kind, e.source, e.requested_by, e.patient)
	cancelled = frappe.get_all("Clinic Account", filters={"status": lifecycle.CANCELLED}, pluck="name")
	for company in cancelled:
		latest = frappe.get_all(
			EXPORT,
			filters={"company": company, "source": CANCELLATION},
			fields=["status"],
			order_by="creation desc",
			limit=1,
		)
		if not latest:
			queue_cancellation_export(company)  # a clinic cancelled before exports existed
		elif latest[0].status in (FAILED, EXPIRED):
			_retry(company, CLINIC, CANCELLATION)


def sweep_folders() -> None:
	"""Daily (its own step): decrypted exports nothing points at any more. A purged (or unknown)
	clinic's folder goes whole; in another clinic's folder, a ZIP whose export isn't Ready or
	Running goes (a job that ended after its row was deleted or failed). Only what is older than
	the stale limit: a job moves its ZIP into place before it marks the row Ready, and this step's
	reads may predate that. Each ZIP's row is read again, locked, just before it goes. Folders
	that aren't a clinic folder's name (16 hex digits) are left alone."""
	root = frappe.get_site_path("private", "clinic_exports")
	if not os.path.isdir(root):
		return
	cutoff = time.time() - STALE_HOURS * 3600  # file times are epoch seconds, not the site's zone
	accounts = frappe.get_all("Clinic Account", fields=["name", "purged_on"])
	by_folder = {company_folder(a.name): a for a in accounts}
	for entry in os.scandir(root):
		if not entry.is_dir(follow_symlinks=False) or not FOLDER_NAME.fullmatch(entry.name):
			continue
		account = by_folder.get(entry.name)
		if not account or account.purged_on:
			if _newest(entry.path) <= cutoff:
				shutil.rmtree(entry.path, ignore_errors=True)
			continue
		try:
			with os.scandir(entry.path) as listing:
				items = list(listing)
		except FileNotFoundError:
			# a running purge's remove_folder (it sets purged_on only when it ends)
			continue
		for item in items:
			if not (item.is_file(follow_symlinks=False) and item.name.endswith(".zip")):
				continue
			try:
				if item.stat(follow_symlinks=False).st_mtime > cutoff:
					continue
			except FileNotFoundError:
				continue  # removed after the scan listed it
			row = frappe.db.get_value(
				EXPORT, item.name[:-4], ["status", "company"], as_dict=True, for_update=True
			)
			if not row or row.company != account.name or row.status not in (READY, RUNNING):
				with contextlib.suppress(FileNotFoundError):
					os.remove(item.path)


def _newest(folder: str) -> float:
	"""The latest modification time in a folder, itself included. A folder removed meanwhile (a
	purge's remove_folder) counts as new: there is nothing left to sweep."""
	try:
		times = [os.stat(folder, follow_symlinks=False).st_mtime]
	except FileNotFoundError:
		return math.inf
	for current, dirs, names in os.walk(folder):
		for n in dirs + names:
			with contextlib.suppress(FileNotFoundError):  # removed meanwhile
				times.append(os.stat(os.path.join(current, n), follow_symlinks=False).st_mtime)
	return max(times)


def _retry(company, kind, source, requested_by=None, patient=None) -> None:
	if not may_export(company):
		return
	filters = {"company": company, "kind": kind, "source": source, "status": FAILED}
	filters["patient"] = patient if patient else ["is", "not set"]
	if frappe.db.count(EXPORT, filters) >= MAX_ATTEMPTS:
		# given up: say so once, on the day of the last failure
		latest = frappe.get_all(
			EXPORT, filters=filters, pluck="finished_on", order_by="finished_on desc", limit=1
		)
		if (
			source == CANCELLATION
			and latest
			and latest[0]
			and latest[0] > add_to_date(now_datetime(), days=-1)
		):
			_alert_platform(company, gave_up=True)
		return
	_queue(company, kind, source, requested_by=requested_by, patient=patient, audit_request=False)
	if source == CANCELLATION:
		_alert_platform(company)


def clean_leftovers(company: str) -> None:
	"""Temporary CSVs and partial ZIPs a killed job left in the clinic's export folder (decrypted
	data), unless an export of the clinic is running now."""
	folder = folder_path(company)
	if not os.path.isdir(folder) or frappe.db.exists(EXPORT, {"company": company, "status": RUNNING}):
		return
	for entry in os.scandir(folder):
		if entry.is_dir(follow_symlinks=False) and entry.name.startswith("tmp"):
			shutil.rmtree(entry.path, ignore_errors=True)
		elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".part"):
			with contextlib.suppress(FileNotFoundError):
				os.remove(entry.path)


def _alert_platform(company: str, gave_up: bool = False) -> None:
	clinic = frappe.db.get_value("Clinic Account", company, "clinic_name") or company
	if gave_up:
		subject = _("The cancellation export of {0} failed {1} times and won't be retried").format(
			clinic, MAX_ATTEMPTS
		)
	else:
		subject = _("The cancellation export of {0} failed and was queued again").format(clinic)
	holders = frappe.qb.get_query(
		"Has Role", fields=["parent"], filters={"role": PLATFORM_ADMIN, "parenttype": "User"}
	).run(pluck=True)
	admins = (
		tenancy.platform_staff(
			frappe.get_all("User", filters={"name": ["in", holders], "enabled": 1}, pluck="name")
		)
		if holders
		else []
	)
	if not admins:
		frappe.log_error(title=f"Clinic cancellation export failed: {company}", reference_doctype=EXPORT)
	for user in admins:
		alert = frappe.get_doc(
			{"doctype": "Notification Log", "for_user": user, "type": "Alert", "subject": subject}
		)
		# The system tells platform staff about a platform job; no clinic data involved.
		alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


# --- the job ---------------------------------------------------------------------------------------


def _commit() -> None:
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def run_export(export: str) -> None:
	# Locked, and Running committed with its start time: a second job for the same export finds
	# it taken, and a lost job is recognised by its age (check_exports).
	row = frappe.db.get_value(EXPORT, export, ["status", "company"], as_dict=True, for_update=True)
	if not row or row.status != QUEUED:
		return
	if not may_export(row.company):  # Archived (being purged): no decrypted copy is made
		_set(export, status=FAILED, error=CLOSED, finished_on=now_datetime())
		_commit()
		return
	_set(export, status=RUNNING, started_on=now_datetime())
	_commit()
	doc = frappe.get_doc(EXPORT, export)
	path = export_path(doc)
	partial = f"{path}.part"
	builder = _Builder(doc.company, doc.kind)
	try:
		# Reads every record of the clinic whatever the requesting member may see now (a
		# Cancelled clinic's members see nothing): the export is the clinic's own data.
		with api.cross_clinic("clinic data export"):
			os.makedirs(os.path.dirname(path), exist_ok=True)
			with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
				if doc.kind == PATIENT:
					builder.write_patient(zf, doc.patient)
				else:
					builder.write_clinic(zf)
			os.replace(partial, path)
	except transaction.TransactionLost:
		raise
	except Exception as error:
		with contextlib.suppress(FileNotFoundError):
			os.remove(partial)
		log_failure("Clinic data export failed", error, EXPORT, doc.name)
		_set(doc.name, status=FAILED, error=type(error).__name__, finished_on=now_datetime())
		return
	# Hours may have passed: if the clinic was archived (and is being purged) meanwhile, the ZIP
	# goes now, since the purge may already have removed the clinic's export folder. The commit
	# ends the job's read snapshot, so the status is read as it is now.
	_commit()
	# Under the row's lock: the purge marks pending exports Failed (fail_pending) before it starts.
	still_running = frappe.db.get_value(EXPORT, doc.name, "status", for_update=True) == RUNNING
	if not still_running or not may_export(doc.company):
		with contextlib.suppress(FileNotFoundError):
			os.remove(path)
		_set(doc.name, status=FAILED, error=CLOSED, finished_on=now_datetime())
		return
	_set(
		doc.name,
		status=READY,
		finished_on=now_datetime(),
		expires_on=None if doc.source == CANCELLATION else add_days(today(), KEEP_DAYS),
		record_count=sum(builder.counts.values()),
		file_size=os.path.getsize(path),
		sha256=_sha256(path),
	)


def _set(name: str, **values) -> None:
	frappe.db.set_value(EXPORT, name, values)


def _sha256(path: str) -> str:
	digest = hashlib.sha256()
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()


def expire_exports() -> None:
	"""Daily: delete export files after KEEP_DAYS. The cancellation export stays until purge, or
	until KEEP_DAYS after it was made once the clinic is reactivated."""
	on = getdate(today())
	for e in frappe.get_all(
		EXPORT, filters={"status": READY}, fields=["name", "company", "expires_on", "finished_on"]
	):
		if e.expires_on:
			due = getdate(e.expires_on) < on
		else:
			closing = lifecycle.status_of(e.company) in (lifecycle.CANCELLED, lifecycle.ARCHIVED)
			due = not closing and getdate(add_days(e.finished_on, KEEP_DAYS)) < on
		if not due:
			continue
		try:
			with contextlib.suppress(FileNotFoundError):
				os.remove(os.path.join(folder_path(e.company), f"{e.name}.zip"))
		except OSError as error:  # one unremovable file doesn't stop the others; retried tomorrow
			log_failure("Clinic data export expiry failed", error, EXPORT, e.name)
			continue
		_set(e.name, status=EXPIRED)


def remove_folder(company: str) -> None:
	"""Purge: every export file of the clinic."""
	path = folder_path(company)
	shutil.rmtree(path, ignore_errors=True)
	if os.path.exists(path):
		frappe.throw(_("The clinic's export folder couldn't be removed."))


def on_trash(doc, method=None) -> None:
	"""doc_events Clinic Data Export on_trash: its ZIP goes with it."""
	with contextlib.suppress(FileNotFoundError):
		os.remove(export_path(doc))


# --- building the ZIP ------------------------------------------------------------------------------


class _Builder:
	def __init__(self, company: str, kind: str = CLINIC):
		self.company = company
		self.withhold = excluded_doctypes(kind)
		self.counts: dict[str, int] = {}
		self.undecryptable: list[dict] = []
		# DocType -> fields holding a value this export decrypted: a restore encrypts exactly these
		# again (specs/010-restore, review H2)
		self.decrypted: dict[str, set[str]] = {}
		self.missing_files: list[str] = []
		self.external_files: list[str] = []
		self.excluded: list[str] = []
		self.files = 0
		# Files attached to the exported records but not stamped with a clinic: the purge
		# deletes them with those records, so the clinic receives them here.
		self.attached: set[str] = set()

	# whole clinic
	def write_clinic(self, zf) -> None:
		for doctype in clinic_doctypes():
			if not rows(doctype, {"company": self.company}, limit=1):
				continue
			if doctype in self.withhold:
				self.excluded.append(doctype)
				continue
			self._write_doctype(zf, doctype, batches(doctype, {"company": self.company}))
		for chunk in batches("File", {"company": self.company, "is_folder": 0}):
			self._write_files(zf, [f for f in chunk if not self._points_at_withheld("File", f)])
		self._write_attached(zf)
		self._write_manifest(zf, CLINIC)

	# one patient
	def write_patient(self, zf, patient: str) -> None:
		selected = self._patient_selection(patient)
		for doctype, names in selected.items():
			self._write_doctype(zf, doctype, self._chunks(doctype, names))
		if names := selected.get("File"):
			for chunk in self._chunks("File", names):
				self._write_files(zf, chunk)
		self._write_attached(zf)
		zf.writestr("summary.pdf", self._summary(patient, selected))
		self._write_manifest(zf, PATIENT, patient)

	def _chunks(self, doctype: str, names: list[str]):
		for start in range(0, len(names), 500):
			yield rows(doctype, {"company": self.company, "name": ["in", names[start : start + 500]]})

	def _patient_selection(self, patient: str) -> dict[str, list[str]]:
		"""The Patient, every clinic record linking to it, and the carriers (Files, Comments,
		Contacts, ...) that reference one of those (contracts/export-purge.md). DocTypes in the
		`clinic_patient_export_exclude` hook are withheld before carriers are looked for, so what
		is attached to a withheld record is withheld too. A carrier is exported whole: a Contact or
		Communication linking two patients goes in both patients' exports."""
		company = self.company
		excluded = self.withhold
		withheld: set[str] = set()
		doctypes = clinic_doctypes()
		selected: dict[str, set[str]] = {"Patient": {patient}}
		for dt in doctypes:
			for df in frappe.get_meta(dt).get_link_fields():
				if df.options == "Patient":
					names = frappe.get_all(
						dt, filters={"company": company, df.fieldname: patient}, pluck="name"
					)
					if names and dt in excluded:
						withheld.add(dt)
					elif names:
						selected.setdefault(dt, set()).update(names)
		targets: dict[str, list[str]] = {dt: sorted(n) for dt, n in selected.items() if n}
		for dt in doctypes:
			meta = frappe.get_meta(dt)
			pairs = [(df.options, df.fieldname) for df in meta.get_dynamic_link_fields()]
			if pair := REFERENCE_FIELDS.get(dt):
				pairs.append(pair)
			found = set()
			for type_field, name_field in pairs:
				for ref_dt, names in targets.items():
					found.update(
						frappe.get_all(
							dt,
							filters={"company": company, type_field: ref_dt, name_field: ["in", names]},
							pluck="name",
						)
					)
			for _fieldname, child in child_tables(dt):
				for df in frappe.get_meta(child).get_dynamic_link_fields():
					for ref_dt, names in targets.items():
						parents = frappe.qb.get_query(
							child,
							fields=["parent"],
							filters={"parenttype": dt, df.options: ref_dt, df.fieldname: ["in", names]},
						).run(pluck=True)
						if parents:
							found.update(
								frappe.get_all(
									dt, filters={"company": company, "name": ["in", parents]}, pluck="name"
								)
							)
			if found and dt in excluded:
				withheld.add(dt)
			elif found:
				selected.setdefault(dt, set()).update(found)
		self.excluded = sorted(withheld)
		return {dt: sorted(n) for dt, n in sorted(selected.items()) if n}

	def _plain(self, doctype: str, row: dict) -> dict:
		for field, value in row.items():
			if isinstance(value, str) and value.startswith(crypto.PREFIX):
				try:
					row[field] = api.decrypt(value, self.company)
					self.decrypted.setdefault(doctype, set()).add(field)
				except api.ClinicDecryptionError:
					self.undecryptable.append({"doctype": doctype, "name": row.get("name"), "field": field})
		return row

	def _write_doctype(self, zf, doctype: str, chunks) -> None:
		tables = child_tables(doctype)
		columns = {doctype: frappe.db.get_table_columns(doctype)}
		columns.update({f"{doctype}.{f}": frappe.db.get_table_columns(c) for f, c in tables})
		count = 0
		# Decrypted rows: next to the export (on the encrypted site disk), not in the system's /tmp.
		with tempfile.TemporaryDirectory(dir=folder_path(self.company)) as tmp:
			writers: dict[str, tuple] = {}

			def write_csv(key: str, row: dict) -> None:
				if key not in writers:
					# A numbered file in this call's own temporary directory.
					csv_path = os.path.join(tmp, f"{len(writers)}.csv")
					f = open(csv_path, "w", newline="")  # nosemgrep: frappe-security-file-traversal
					writer = csv.DictWriter(f, fieldnames=columns[key], extrasaction="ignore")
					writer.writeheader()
					writers[key] = (f, writer)
				writers[key][1].writerow({k: _cell(v) for k, v in row.items()})

			with zf.open(f"records/{doctype}.json", "w") as out:
				out.write(b"[")
				for chunk in chunks:
					names = [r["name"] for r in chunk]
					children = {f: _by_parent(child_rows(doctype, f, c, names)) for f, c in tables}
					chunk = [r for r in chunk if not self._points_at_withheld(doctype, r, children)]
					names = [r["name"] for r in chunk]
					self._note_attached(doctype, names)
					for row in chunk:
						self._plain(doctype, row)
						write_csv(doctype, row)
						record = dict(row)
						for fieldname, child in tables:
							kids = [self._plain(child, k) for k in children[fieldname].get(row["name"], [])]
							for kid in kids:
								write_csv(f"{doctype}.{fieldname}", kid)
							record[fieldname] = kids
						out.write((b",\n" if count else b"\n") + _json(record))
						count += 1
				out.write(b"\n]")
			for key, (f, _writer) in writers.items():
				f.close()
				zf.write(f.name, f"records/{key}.csv")
		self.counts[doctype] = count

	def _note_attached(self, doctype: str, names: list[str]) -> None:
		if doctype == "File" or not names:
			return
		self.attached.update(
			frappe.qb.get_query(
				"File",
				fields=["name"],
				filters={
					"attached_to_doctype": doctype,
					"attached_to_name": ["in", names],
					"company": ["is", "not set"],
					"is_folder": 0,
				},
			).run(pluck=True)
		)

	def _write_attached(self, zf) -> None:
		names = sorted(self.attached)
		for start in range(0, len(names), BATCH):
			self._write_files(zf, rows("File", {"name": ["in", names[start : start + BATCH]]}))

	def _points_at_withheld(self, doctype: str, row: dict, children: dict | None = None) -> bool:
		"""A record attached to, commenting on or linking a withheld DocType's record: its Dynamic
		Link or reference pair names that DocType, or a Dynamic Link in one of its child rows does
		(a Communication's timeline links, a Contact's links). Withheld whole: fail closed."""
		if not self.withhold:
			return False
		if any(row.get(type_field) in self.withhold for type_field, _name in _reference_pairs(doctype)):
			return True
		for fieldname, child in child_tables(doctype):
			links = [df.options for df in frappe.get_meta(child).get_dynamic_link_fields()]
			for kid in (children or {}).get(fieldname, {}).get(row["name"], []):
				if any(kid.get(type_field) in self.withhold for type_field in links):
					return True
		return False

	def _owns(self, f: dict, path: str, users: list[dict]) -> bool:
		"""Whether the stored file is this clinic's to export. Frappe stores identical content
		once, so a file another clinic's row also uses is exported only when its content is what
		this row recorded at upload (a changed URL can't borrow another clinic's file)."""
		foreign = [r for r in users if r["name"] != f["name"] and r["company"] != self.company]
		return not foreign or f.get("content_hash") == files.content_hash(path)

	def _write_files(self, zf, file_rows: list[dict]) -> None:
		paths = {f["name"]: files.stored_path(f.get("file_url")) for f in file_rows}
		usage = files.usage({p for p in paths.values() if p})  # one lookup per batch, not per file
		for f in file_rows:
			url = f.get("file_url") or ""
			if url.startswith(files.REMOTE):
				self.external_files.append(f["name"])
				continue
			path = paths[f["name"]]
			if not path or not os.path.isfile(path) or not self._owns(f, path, usage[path]):
				self.missing_files.append(f["name"])
				continue
			zf.write(path, f"files/{f['name']}/{_safe_name(f.get('file_name') or os.path.basename(path))}")
			self.files += 1

	def _write_manifest(self, zf, kind: str, patient: str | None = None) -> None:
		manifest = {
			"format": FORMAT,
			"company": self.company,
			"kind": kind,
			"patient": patient,
			"generated_on": now_datetime(),
			"counts": self.counts,
			"files": self.files,
			"missing_files": self.missing_files,
			"external_files": self.external_files,
			"undecryptable": self.undecryptable,
			"decrypted_fields": {dt: sorted(fields) for dt, fields in sorted(self.decrypted.items())},
			"excluded": self.excluded,
		}
		zf.writestr("manifest.json", _json(manifest))

	def _summary(self, patient: str, selected: dict[str, list[str]]) -> bytes:
		info = frappe.db.get_value("Patient", patient, ["patient_name", "dob", "sex"], as_dict=True) or {}
		lines = [
			_("Clinic: {0}").format(self.company),
			_("Patient: {0} ({1})").format(info.get("patient_name") or "", patient),
			_("Date of birth: {0}").format(formatdate(info.get("dob")) if info.get("dob") else "-"),
			_("Generated on: {0}").format(now_datetime().strftime("%Y-%m-%d %H:%M")),
			"",
			_("Records in this export (details in the JSON and CSV files):"),
		]
		for doctype, names in selected.items():
			lines.append(f"{doctype}: {len(names)}")
			lines.extend(f"    {name}" for name in names)
		if self.excluded:
			lines += ["", _("Withheld under the clinic's rules: {0}").format(", ".join(self.excluded))]
		return text_pdf(_("Patient record summary"), lines)


def _by_parent(child_rows_: list[dict]) -> dict[str, list[dict]]:
	out: dict[str, list[dict]] = {}
	for row in child_rows_:
		out.setdefault(row["parent"], []).append(row)
	return out


def _reference_pairs(doctype: str) -> list[tuple[str, str]]:
	meta = frappe.get_meta(doctype)
	pairs = [(df.options, df.fieldname) for df in meta.get_dynamic_link_fields()]
	if pair := REFERENCE_FIELDS.get(doctype):
		pairs.append(pair)
	return pairs


def _cell(value):
	"""A CSV cell a spreadsheet won't run as a formula (the JSON keeps the exact value)."""
	if isinstance(value, str) and value.startswith(FORMULA_START):
		return "'" + value
	return value


def _json(value) -> bytes:
	return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False).encode()


def _safe_name(name: str) -> str:
	name = os.path.basename(name.replace("\\", "/")).strip()
	return name if name not in ("", ".", "..") else "file"
