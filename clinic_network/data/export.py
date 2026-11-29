"""Per-clinic and per-patient export (spec 3.5, 3.6, 7 "Access requests", 12 Phase 2).

Contract: specs/006-export-purge/contracts/export-purge.md. A ZIP of JSON and CSV per DocType,
files and a manifest, built by a background job from the scope registry, decrypted for the clinic,
downloadable by the clinic's admins only, every request and download logged in Clinic Audit Log.
"""

import contextlib
import csv
import hashlib
import json
import os
import shutil
import tempfile
import zipfile

import frappe
from frappe import _
from frappe.utils import add_days, formatdate, getdate, now_datetime, today

from clinic_network import api, audit, crypto, lifecycle, tenancy, transaction
from clinic_network.classification import REFERENCE_FIELDS
from clinic_network.data import batches, child_rows, child_tables, clinic_doctypes, company_folder, rows
from clinic_network.data.pdf import text_pdf

EXPORT = "Clinic Data Export"
ADMIN_ROLE = "Clinic Admin"
FORMAT = 1
KEEP_DAYS = 7
CLINIC, PATIENT = "Clinic", "Patient"
QUEUED, RUNNING, READY, FAILED, EXPIRED = "Queued", "Running", "Ready", "Failed", "Expired"
PENDING = (QUEUED, RUNNING)
CANCELLATION = "Cancellation"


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
	if clinic and kind == tenancy.CLINIC and member_of == clinic and lifecycle.can(clinic, "export"):
		if ADMIN_ROLE in frappe.get_roles(user):
			return clinic
		if frappe.db.get_value("Clinic Account", clinic, "primary_contact") == user:
			return clinic
	frappe.throw(_("Only the clinic's admin can export its data."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def request_export() -> str:
	"""Clinic admin: export the whole clinic. Returns the export already queued, if any."""
	company = _clinic_for_admin()
	pending = frappe.get_all(
		EXPORT, filters={"company": company, "kind": CLINIC, "status": ["in", PENDING]}, pluck="name", limit=1
	)
	if pending:
		return pending[0]
	return _queue(company, CLINIC, "Clinic Admin", requested_by=frappe.session.user)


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
		timeout=6 * 3600,
		export=doc.name,
		enqueue_after_commit=True,
	)
	return doc.name


# --- the job ---------------------------------------------------------------------------------------


def run_export(export: str) -> None:
	doc = frappe.get_doc(EXPORT, export)
	if doc.status not in PENDING:
		return
	_set(doc.name, status=RUNNING)
	path = export_path(doc)
	partial = f"{path}.part"
	builder = _Builder(doc.company)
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
		frappe.log_error(title="Clinic data export failed", reference_doctype=EXPORT, reference_name=doc.name)
		_set(doc.name, status=FAILED, error=type(error).__name__, finished_on=now_datetime())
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
		if due:
			with contextlib.suppress(FileNotFoundError):
				os.remove(os.path.join(folder_path(e.company), f"{e.name}.zip"))
			_set(e.name, status=EXPIRED)


def remove_folder(company: str) -> None:
	"""Purge: every export file of the clinic."""
	shutil.rmtree(folder_path(company), ignore_errors=True)


# --- building the ZIP ------------------------------------------------------------------------------


class _Builder:
	def __init__(self, company: str):
		self.company = company
		self.counts: dict[str, int] = {}
		self.undecryptable: list[dict] = []
		self.missing_files: list[str] = []
		self.external_files: list[str] = []
		self.excluded: list[str] = []
		self.files = 0

	# whole clinic
	def write_clinic(self, zf) -> None:
		for doctype in clinic_doctypes():
			if rows(doctype, {"company": self.company}, limit=1):
				self._write_doctype(zf, doctype, batches(doctype, {"company": self.company}))
		for chunk in batches("File", {"company": self.company, "is_folder": 0}):
			self._write_files(zf, chunk)
		self._write_manifest(zf, CLINIC)

	# one patient
	def write_patient(self, zf, patient: str) -> None:
		selected = self._patient_selection(patient)
		for doctype, names in selected.items():
			self._write_doctype(zf, doctype, self._chunks(doctype, names))
		if names := selected.get("File"):
			for chunk in self._chunks("File", names):
				self._write_files(zf, chunk)
		zf.writestr("summary.pdf", self._summary(patient, selected))
		self._write_manifest(zf, PATIENT, patient)

	def _chunks(self, doctype: str, names: list[str]):
		for start in range(0, len(names), 500):
			yield rows(doctype, {"company": self.company, "name": ["in", names[start : start + 500]]})

	def _patient_selection(self, patient: str) -> dict[str, list[str]]:
		"""The Patient, every clinic record linking to it, and the carriers (Files, Comments,
		Contacts, ...) that reference one of those (contracts/export-purge.md)."""
		company, doctypes = self.company, clinic_doctypes()
		selected: dict[str, set[str]] = {"Patient": {patient}}
		for dt in doctypes:
			for df in frappe.get_meta(dt).get_link_fields():
				if df.options == "Patient":
					names = frappe.get_all(
						dt, filters={"company": company, df.fieldname: patient}, pluck="name"
					)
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
			if found:
				selected.setdefault(dt, set()).update(found)
		excluded = set(frappe.get_hooks("clinic_patient_export_exclude") or [])
		self.excluded = sorted(excluded & {dt for dt, n in selected.items() if n})
		return {dt: sorted(n) for dt, n in sorted(selected.items()) if n and dt not in excluded}

	def _plain(self, doctype: str, row: dict) -> dict:
		for field, value in row.items():
			if isinstance(value, str) and value.startswith(crypto.PREFIX):
				try:
					row[field] = api.decrypt(value, self.company)
				except api.ClinicDecryptionError:
					self.undecryptable.append({"doctype": doctype, "name": row.get("name"), "field": field})
		return row

	def _write_doctype(self, zf, doctype: str, chunks) -> None:
		tables = child_tables(doctype)
		columns = {doctype: frappe.db.get_table_columns(doctype)}
		columns.update({f"{doctype}.{f}": frappe.db.get_table_columns(c) for f, c in tables})
		count = 0
		with tempfile.TemporaryDirectory() as tmp:
			writers: dict[str, tuple] = {}

			def write_csv(key: str, row: dict) -> None:
				if key not in writers:
					# A numbered file in this call's own temporary directory.
					csv_path = os.path.join(tmp, f"{len(writers)}.csv")
					f = open(csv_path, "w", newline="")  # nosemgrep: frappe-security-file-traversal
					writer = csv.DictWriter(f, fieldnames=columns[key], extrasaction="ignore")
					writer.writeheader()
					writers[key] = (f, writer)
				writers[key][1].writerow(row)

			with zf.open(f"records/{doctype}.json", "w") as out:
				out.write(b"[")
				for chunk in chunks:
					names = [r["name"] for r in chunk]
					children = {f: _by_parent(child_rows(doctype, f, c, names)) for f, c in tables}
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

	def _write_files(self, zf, file_rows: list[dict]) -> None:
		for f in file_rows:
			url = f.get("file_url") or ""
			if url.startswith(("http://", "https://")):
				self.external_files.append(f["name"])
				continue
			try:
				path = frappe.get_doc(
					{
						"doctype": "File",
						"file_url": url,
						"file_name": f.get("file_name"),
						"is_private": f.get("is_private"),
					}
				).get_full_path()
			except frappe.ValidationError:
				path = None
			if not path or not os.path.isfile(path):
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


def _json(value) -> bytes:
	return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False).encode()


def _safe_name(name: str) -> str:
	name = os.path.basename(name.replace("\\", "/")).strip()
	return name if name not in ("", ".", "..") else "file"
