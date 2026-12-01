"""Restore of one clinic's records from a backup copy into the live site (spec 3.5, 7, 11, 12 Phase 2).

Contract: specs/010-restore/contracts/restore.md; runbook: docs/operations/backup-restore.md.

A source is a ZIP in the B1 layout (format 1) in the site's restore inbox: a B1 clinic export
(values decrypted, re-encrypted here) or a backup extract (`extract`, run on a scratch site where a
site backup was restored; values as stored). A dry run reports, in counts only, what a restore would
insert, skip and refuse; the restore needs a dry run that passed, of the same source, and refuses
if the site changed since. Records the live site still has for the clinic are never overwritten;
any name held by another clinic, or a link to another clinic's record, refuses the whole restore.
Rows are inserted directly (no controllers), in one transaction with the log that records them.
"""

import errno
import hashlib
import json
import os
import re
import shutil
import zipfile

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from clinic_network import api, audit, crypto, lifecycle, tenancy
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
)

LOG = "Clinic Restore Log"
FORMAT = 1
CLINIC_EXPORT, EXTRACT = "Clinic", "Backup extract"
CHECKING, READY, REFUSED, QUEUED, RESTORING, RESTORED, FAILED = (
	"Checking",
	"Ready",
	"Refused",
	"Queued",
	"Restoring",
	"Restored",
	"Failed",
)
# Never restored: the audit trail is append-only and never deleted (a restored row would be forged
# history), and an export record's ZIP isn't in the source.
NOT_RESTORED = ("Clinic Audit Log", "Clinic Data Export")
ROLES = ("Platform Admin", "System Manager")
VALID_HOURS = 24  # a restore needs a dry run younger than this
JOB_TIMEOUT = 6 * 3600
STALE_HOURS = JOB_TIMEOUT // 3600 + 1  # a job older than this was lost
CHANGED = "ChangedSinceDryRun"
SOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*\.zip")
LOG_NAME = re.compile(r"[0-9a-z]{6,32}")
SERIES_NAME = re.compile(r"(.+?)(\d+)")
ENCRYPT_HOOK = "clinic_encrypted_fields"
TEXT_TYPES = (
	"Data",
	"Small Text",
	"Text",
	"Long Text",
	"Text Editor",
	"Code",
	"Markdown Editor",
	"HTML Editor",
)
DRILL_FLAG = "restore_drill_site"
REASON_CHECK = "dry run of a clinic restore"
REASON_RESTORE = "restore of one clinic from a backup copy"


# --- where sources live ----------------------------------------------------------------------------


def inbox_folder() -> str:
	"""Outside the public and private file folders: nothing here is served."""
	return frappe.get_site_path("private", "clinic_restores")


def inbox_path(name: str) -> str:
	"""The inbox file a source name stands for: a plain file name, never a path."""
	if not isinstance(name, str) or ".." in name or not SOURCE_NAME.fullmatch(name):
		frappe.throw(_("A restore source is the name of a .zip file in the restore inbox."))
	return os.path.join(inbox_folder(), name)


def staging_folder(log: str) -> str:
	if not LOG_NAME.fullmatch(log or ""):
		frappe.throw(_("Unknown restore log."))
	return os.path.join(inbox_folder(), ".staging", log)


# --- who -------------------------------------------------------------------------------------------


def _only_platform() -> None:
	user = frappe.session.user
	if user == "Administrator" or set(frappe.get_roles(user)) & set(ROLES):
		return
	frappe.throw(_("Only platform admins can restore a clinic's data."), frappe.PermissionError)


# --- requests --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def request_dry_run(company: str, source: str) -> str:
	"""Platform: check what restoring `source` into `company` would do. Returns the log's name."""
	log = _create_log(company, source)
	frappe.enqueue(
		"clinic_network.data.restore.run_dry_run",
		queue="long",
		timeout=JOB_TIMEOUT,
		log=log,
		enqueue_after_commit=True,
	)
	return log


@frappe.whitelist(methods=["POST"])
def request_restore(log: str) -> str:
	"""Platform: restore what the dry run `log` checked. Returns the log's name."""
	_queue_restore(log)
	frappe.enqueue(
		"clinic_network.data.restore.run_restore",
		queue="long",
		timeout=JOB_TIMEOUT,
		log=log,
		enqueue_after_commit=True,
	)
	return log


def check_now(company: str, source: str) -> dict:
	"""Command line (bench execute): the dry run, now. Returns the log, its status and the report."""
	log = _create_log(company, source)
	run_dry_run(log)
	return _outcome(log)


def restore_now(log: str) -> dict:
	"""Command line (bench execute): the restore of a dry run that passed, now."""
	_queue_restore(log)
	run_restore(log)
	return _outcome(log)


def _outcome(log: str) -> dict:
	row = frappe.db.get_value(LOG, log, ["status", "report", "restored", "error"], as_dict=True)
	return {
		"log": log,
		"status": row.status,
		"error": row.error,
		"report": json.loads(row.report or "{}"),
		"restored": json.loads(row.restored or "{}"),
	}


def _create_log(company: str, source: str) -> str:
	_only_platform()
	path = inbox_path(source)
	if not os.path.isfile(path):
		frappe.throw(_("{0} isn't in the restore inbox.").format(source))
	if not frappe.db.exists("Company", company):
		frappe.throw(_("Unknown Company."))
	_fail_stale()
	doc = frappe.get_doc(
		{
			"doctype": LOG,
			"company": company,
			"status": CHECKING,
			"source_file": source,
			"requested_by": frappe.session.user,
		}
	)
	# A platform record written by the system for a platform user; holds no clinic data.
	doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return doc.name


def _queue_restore(log: str) -> None:
	_only_platform()
	row = frappe.db.get_value(
		LOG, log, ["name", "company", "status", "checked_on"], as_dict=True, for_update=True
	)
	if not row or row.status != READY:
		frappe.throw(_("Only a dry run that passed can be restored. Run a dry run first."))
	if get_datetime(row.checked_on) < add_to_date(now_datetime(), hours=-VALID_HOURS):
		frappe.throw(_("This dry run is more than {0} hours old. Run a new one.").format(VALID_HOURS))
	# One restore of a clinic at a time (run_restore checks again under the account's lock).
	if frappe.db.exists(LOG, {"company": row.company, "status": ["in", (QUEUED, RESTORING)]}):
		frappe.throw(_("A restore of this clinic is already queued or running."))
	_set(log, status=QUEUED, restore_requested_by=frappe.session.user)


# --- the jobs --------------------------------------------------------------------------------------


def _commit() -> None:
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def _rollback() -> None:
	frappe.db.rollback()


def _set(log: str, **values) -> None:
	frappe.db.set_value(LOG, log, values)


def _dump(value) -> str:
	return json.dumps(value, sort_keys=True, default=str)


def run_dry_run(log: str) -> None:
	row = frappe.db.get_value(LOG, log, ["status", "company", "source_file"], as_dict=True, for_update=True)
	if not row or row.status != CHECKING:
		return
	try:
		with api.cross_clinic(REASON_CHECK):
			sha = _sha256(inbox_path(row.source_file))
			report, plan = _check(row.company, row.source_file, sha)
			if plan:
				plan.close()
	except Exception as error:
		_rollback()
		log_failure("Clinic restore dry run failed", error, LOG, log)
		_set(log, status=FAILED, error=type(error).__name__)
		_commit()
		return
	_set(
		log,
		status=REFUSED if report["refusals"] else READY,
		report=_dump(report),
		source_sha256=sha,
		source_kind=report.get("kind"),
		checked_on=now_datetime(),
		error=None,
	)
	_commit()


def run_restore(log: str) -> None:
	row = frappe.db.get_value(
		LOG,
		log,
		["status", "company", "source_file", "source_sha256", "report"],
		as_dict=True,
		for_update=True,
	)
	if not row or row.status != QUEUED:
		return
	frappe.db.get_value("Clinic Account", row.company, "name", for_update=True)  # one restore at a time
	if frappe.db.exists(LOG, {"company": row.company, "status": RESTORING, "name": ["!=", log]}):
		_set(log, status=FAILED, error="Busy")
		_commit()
		return
	_set(log, status=RESTORING)
	_commit()
	_sweep_staging()  # what earlier jobs left
	staging = staging_folder(log)
	try:
		with api.cross_clinic(REASON_RESTORE):
			sha = _sha256(inbox_path(row.source_file))
			report, plan = _check(row.company, row.source_file, sha)
			if sha != row.source_sha256 or _dump(report) != row.report or report["refusals"] or not plan:
				if plan:
					plan.close()
				_set(log, status=REFUSED, error=CHANGED)
				_commit()
				return
			try:
				restored = plan.apply(staging)
			finally:
				plan.close()
			_set(log, status=RESTORED, restored=_dump(restored), restored_on=now_datetime(), error=None)
			_commit()
	except Exception as error:
		_rollback()
		shutil.rmtree(staging, ignore_errors=True)
		log_failure("Clinic restore failed", error, LOG, log)
		_set(log, status=FAILED, error=type(error).__name__)
		_commit()
		return
	_finish_staging(log)
	tenancy.clear_membership_cache()  # restored Patient.user_id links
	if any(n for key, n in restored.items() if key != "files_written"):
		audit.enqueue(frappe.get_doc(LOG, log), "cross_clinic", "Clinic data restored from a backup copy")


def daily() -> None:
	"""Scheduler: jobs lost by their worker are Failed; staged files of a committed restore are put
	in place, those of a restore that didn't commit are removed."""
	_fail_stale()
	_sweep_staging()


def _fail_stale() -> None:
	cutoff = add_to_date(now_datetime(), hours=-STALE_HOURS)
	for name in frappe.get_all(
		LOG,
		filters={"status": ["in", (CHECKING, QUEUED, RESTORING)], "modified": ["<", cutoff]},
		pluck="name",
	):
		_set(name, status=FAILED, error="LostJob")


# --- the check -------------------------------------------------------------------------------------


def _sha256(path: str) -> str:
	digest = hashlib.sha256()
	# `path` is inbox_path(): a plain file name in the site's restore inbox.
	with open(path, "rb") as f:  # nosemgrep: frappe-security-file-traversal
		for block in iter(lambda: f.read(1 << 20), b""):
			digest.update(block)
	return digest.hexdigest()


def _empty_report() -> dict:
	return {
		"kind": None,
		"records": {},
		"files": dict.fromkeys(
			("write", "reuse", "remote", "missing_content", "unsafe_url", "without_record", "collisions"), 0
		),
		"encrypt": {},
		"ciphertext": {"kept": 0, "decrypts": 0, "undecryptable": 0},
		"not_restored": {},
		"unknown": {},
		"dropped_columns": {},
		"collisions": {},
		"foreign_links": {},
		"missing_links": {},
		"other_clinic_users": 0,
		"mixed": {},
		"malformed": {},
		"refusals": [],
	}


def _check(company: str, source: str, sha: str) -> tuple[dict, "_Plan | None"]:
	"""The report (counts and reason codes only) and, when the source could be read, the plan
	(which keeps the ZIP open: close it with `plan.close()`)."""
	report = _empty_report()
	refusals = set()
	plan = None
	status = frappe.db.get_value("Clinic Account", company, "status")  # now, not the cache
	if status is None:
		refusals.add("NotAClinic")
	elif status == lifecycle.ARCHIVED:
		refusals.add("ClinicStatus")
	try:
		zf = zipfile.ZipFile(inbox_path(source))
	except zipfile.BadZipFile, OSError:
		zf = None
	try:
		manifest = _manifest(zf) if zf else None
		if not manifest:
			refusals.add("UnknownSource")
		elif manifest.get("company") != company:
			report["kind"] = manifest["kind"]
			refusals.add("OtherCompany")
		elif status is not None:
			report["kind"] = manifest["kind"]
			if manifest["kind"] == CLINIC_EXPORT and not frappe.db.exists(
				"Clinic Data Export", {"company": company, "kind": CLINIC_EXPORT, "sha256": sha}
			):
				refusals.add("UnknownExport")
			plan = _Plan(company, zf, manifest["kind"], report)
			plan.check()
			refusals |= plan.refusals
	finally:
		if zf and not plan:
			zf.close()
	report["refusals"] = sorted(refusals)
	return report, plan


def _manifest(zf) -> dict | None:
	try:
		manifest = json.loads(zf.read("manifest.json"))
	except KeyError, ValueError:
		return None
	if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
		return None
	if manifest.get("kind") not in (CLINIC_EXPORT, EXTRACT):
		return None
	return manifest


def _bump(counter: dict, key: str, n: int = 1) -> None:
	counter[key] = counter.get(key, 0) + n


class _Plan:
	"""What a restore of one source into one clinic inserts, built by `check` and run by `apply`.
	Holds names, not rows: `apply` reads the source again, one DocType at a time."""

	def __init__(self, company: str, zf: zipfile.ZipFile, kind: str, report: dict):
		self.company = company
		self.zf = zf
		self.kind = kind
		self.report = report
		self.refusals: set[str] = set()
		self.live = set(clinic_doctypes())
		self.members = {
			m[len("records/") : -len(".json")]: m
			for m in zf.namelist()
			if m.startswith("records/") and m.endswith(".json") and m.count("/") == 1
		}
		self.contents = self._contents()
		self.names: dict[str, set[str]] = {}  # every record name of the source, by DocType
		self.insert: dict[str, set[str]] = {}  # names to insert, by DocType
		self.file_writes: dict[str, dict] = {}  # stored path -> {member, md5, files}
		self.series: dict[str, int] = {}
		self._encrypted: dict[str, set[str]] = {}

	def close(self) -> None:
		self.zf.close()

	def _contents(self) -> dict[str, str]:
		"""File name -> its member under files/<File name>/ (exactly one)."""
		found: dict[str, list[str]] = {}
		for m in self.zf.namelist():
			parts = m.split("/")
			if len(parts) == 3 and parts[0] == "files" and parts[1] and parts[2]:
				found.setdefault(parts[1], []).append(m)
		return {name: ms[0] for name, ms in found.items() if len(ms) == 1}

	def records(self, doctype: str) -> list[dict]:
		data = json.loads(self.zf.read(self.members[doctype]))
		if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
			raise frappe.ValidationError("Malformed source")
		return data

	# --- check

	def check(self) -> None:
		r = self.report
		for doctype in sorted(self.members):
			try:
				records = self.records(doctype)
			except ValueError, frappe.ValidationError:
				_bump(r["malformed"], doctype)
				self.refusals.add("Malformed")
				continue
			names = [row.get("name") for row in records]
			valid = [n for n in names if isinstance(n, str) and n]
			if len(valid) != len(names) or len(set(valid)) != len(valid):
				_bump(r["malformed"], doctype)
				self.refusals.add("Malformed")
			self.names[doctype] = set(valid)
		for doctype in sorted(self.members):
			if doctype in self.names:
				self._check_doctype(doctype)
		file_names = self.names.get("File", set())
		r["files"]["without_record"] = len(set(self.contents) - file_names)
		c = r["ciphertext"]
		if c["undecryptable"] and not c["decrypts"]:
			self.refusals.add("KeyMismatch")  # another master key, or another clinic's key

	def _check_doctype(self, doctype: str) -> None:
		r = self.report
		records = self.records(doctype)
		if doctype in NOT_RESTORED:
			r["not_restored"][doctype] = len(records)
			return
		if doctype not in self.live:
			r["unknown"][doctype] = len(records)
			return
		records = [row for row in records if isinstance(row.get("name"), str) and row["name"]]
		for row in records:
			if row.get("company") != self.company and not self._unstamped_attached(doctype, row):
				_bump(r["mixed"], doctype)
				self.refusals.add("MixedCompany")
		insert = self._existing(doctype, records)
		rows_in = [row for row in records if row["name"] in insert]
		existing = len(records) - len(rows_in)
		self._columns(doctype, rows_in)
		self._children(doctype, rows_in)
		if doctype == "File":
			insert -= self._files(rows_in)
			rows_in = [row for row in rows_in if row["name"] in insert]
		self._links(doctype, rows_in)
		if doctype == "Patient":
			self._portal_users(rows_in)
		self._values(doctype, rows_in)
		for name in insert:
			if m := SERIES_NAME.fullmatch(name):
				self.series[m.group(1)] = max(self.series.get(m.group(1), 0), int(m.group(2)))
		self.insert[doctype] = insert
		r["records"][doctype] = {
			"source": len(records),
			"insert": len(insert),
			"skip": existing,
			"children": sum(len(row.get(f) or []) for row in rows_in for f, _c in child_tables(doctype)),
		}

	def _unstamped_attached(self, doctype: str, row: dict) -> bool:
		"""An unstamped File attached to a record of the source (B1's `attached` files)."""
		return (
			doctype == "File"
			and not row.get("company")
			and row.get("attached_to_name") in self.names.get(row.get("attached_to_doctype") or "", set())
		)

	def _existing(self, doctype: str, records: list[dict]) -> set[str]:
		"""Names to insert. A name the site has for this clinic is skipped; for another clinic or for
		none, it is a collision. The database compares names without case or trailing spaces: a
		live name matched only that way is a collision too."""
		insert = set()
		fields = ["name", "company"] + (
			["attached_to_doctype", "attached_to_name"] if doctype == "File" else []
		)
		by_name = {row["name"]: row for row in records}
		names = sorted(by_name)
		for start in range(0, len(names), BATCH):
			chunk = names[start : start + BATCH]
			live = frappe.qb.get_query(doctype, fields=fields, filters={"name": ["in", chunk]}).run(
				as_dict=True
			)
			exact = {row.name: row for row in live}
			loose = [row for row in live if row.name not in by_name]
			if loose:
				_bump(self.report["collisions"], doctype, len(loose))
				self.refusals.add("Collision")
			for name in chunk:
				found = exact.get(name)
				if not found:
					insert.add(name)
				elif found.company == self.company or (
					not found.company
					and self._unstamped_attached(doctype, by_name[name])
					and (found.attached_to_doctype, found.attached_to_name)
					== (by_name[name].get("attached_to_doctype"), by_name[name].get("attached_to_name"))
				):
					continue  # the live row is the clinic's, and newer: never overwritten
				else:
					_bump(self.report["collisions"], doctype)
					self.refusals.add("Collision")
		return insert

	def _columns(self, doctype: str, records: list[dict]) -> None:
		tables = dict(child_tables(doctype))
		dropped = set()
		columns = set(frappe.db.get_table_columns(doctype))
		for row in records:
			for key, value in row.items():
				if isinstance(value, list) and key in tables:
					child_columns = set(frappe.db.get_table_columns(tables[key]))
					dropped |= {
						f"{key}.{k}"
						for kid in value
						if isinstance(kid, dict)
						for k in kid
						if k not in child_columns
					}
				elif key not in columns:
					dropped.add(key)
		if dropped:
			self.report["dropped_columns"][doctype] = sorted(dropped)

	def _children(self, doctype: str, records: list[dict]) -> None:
		r = self.report
		by_child: dict[str, list[str]] = {}
		for fieldname, child in child_tables(doctype):
			for row in records:
				kids = row.get(fieldname) or []
				if not isinstance(kids, list):
					kids = [None]
				for kid in kids:
					if (
						not isinstance(kid, dict)
						or not isinstance(kid.get("name"), str)
						or not kid["name"]
						or (kid.get("parent"), kid.get("parenttype"), kid.get("parentfield"))
						!= (row["name"], doctype, fieldname)
					):
						_bump(r["malformed"], child)
						self.refusals.add("Malformed")
						continue
					if kid.get("company") and kid["company"] != self.company:
						_bump(r["mixed"], child)
						self.refusals.add("MixedCompany")
					by_child.setdefault(child, []).append(kid["name"])
		for child, names in by_child.items():
			if len(set(names)) != len(names):
				_bump(r["malformed"], child)
				self.refusals.add("Malformed")
			unique = sorted(set(names))
			for start in range(0, len(unique), BATCH):
				found = frappe.qb.get_query(
					child, fields=["name"], filters={"name": ["in", unique[start : start + BATCH]]}
				).run(pluck=True)
				if found:
					_bump(r["collisions"], child, len(found))
					self.refusals.add("Collision")

	def _refs(self, doctype: str, row: dict):
		"""(DocType, name) pairs a row points to: Links, Dynamic Links, declared references."""
		meta = frappe.get_meta(doctype)
		for df in meta.get_link_fields():
			yield df.options, row.get(df.fieldname)
		for df in meta.get_dynamic_link_fields():
			yield row.get(df.options), row.get(df.fieldname)
		if pair := REFERENCE_FIELDS.get(doctype):
			yield row.get(pair[0]), row.get(pair[1])

	def _links(self, doctype: str, records: list[dict]) -> None:
		"""Links to clinic records outside the source: to another clinic's, refused; to none, counted."""
		wanted: dict[str, set[str]] = {}
		tables = child_tables(doctype)
		for row in records:
			pairs = list(self._refs(doctype, row))
			for fieldname, child in tables:
				for kid in row.get(fieldname) or []:
					pairs += list(self._refs(child, kid))
			for target, name in pairs:
				if (
					isinstance(target, str)
					and target in self.live
					and isinstance(name, str)
					and name
					and name not in self.names.get(target, set())
				):
					wanted.setdefault(target, set()).add(name)
		for target, names in sorted(wanted.items()):
			names = sorted(names)
			found = {}
			for start in range(0, len(names), BATCH):
				for row in frappe.qb.get_query(
					target, fields=["name", "company"], filters={"name": ["in", names[start : start + BATCH]]}
				).run(as_dict=True):
					found[row.name] = row.company
			for name in names:
				if name not in found:
					_bump(self.report["missing_links"], target)
				elif found[name] and found[name] != self.company:
					_bump(self.report["foreign_links"], target)
					self.refusals.add("ForeignLink")

	def _portal_users(self, records: list[dict]) -> None:
		"""A restored Patient.user_id makes that user a member of the clinic: never of a second one."""
		for row in records:
			user = row.get("user_id")
			if user and tenancy.user_clinics(user) - {self.company}:
				self.report["other_clinic_users"] += 1
				self.refusals.add("OtherClinicUser")

	def _files(self, records: list[dict]) -> set[str]:
		"""Checks the content of each File row to insert; returns the rows not restored."""
		f = self.report["files"]
		skipped = set()
		for row in records:
			if row.get("is_folder"):
				continue
			url = row.get("file_url") or ""
			if url.startswith(files.REMOTE):
				f["remote"] += 1
				continue
			path = files.stored_path(url)
			if not path:
				f["unsafe_url"] += 1
				skipped.add(row["name"])
				continue
			member = self.contents.get(row["name"])
			if not member:
				f["missing_content"] += 1
				skipped.add(row["name"])
				continue
			md5 = self._md5(member)
			if planned := self.file_writes.get(path):
				if planned["md5"] != md5:
					self._file_collision()
				else:
					planned["files"].append(row["name"])
				continue
			if os.path.lexists(path):
				if os.path.isfile(path) and files.content_hash(path) == md5:
					f["reuse"] += 1
				else:
					self._file_collision()
				continue
			source_files = self.names.get("File", set())
			others = [
				u
				for u in files.usage({path})[path]
				if u["company"] != self.company and not (not u["company"] and u["name"] in source_files)
			]
			if others:
				self._file_collision()
				continue
			f["write"] += 1
			self.file_writes[path] = {"member": member, "md5": md5, "files": [row["name"]]}
		return skipped

	def _file_collision(self) -> None:
		self.report["files"]["collisions"] += 1
		self.refusals.add("FileCollision")

	def _md5(self, member: str) -> str:
		digest = hashlib.md5(usedforsecurity=False)
		with self.zf.open(member) as f:
			for block in iter(lambda: f.read(1 << 20), b""):
				digest.update(block)
		return digest.hexdigest()

	def encrypted_fields(self, doctype: str, records: list[dict]) -> set[str]:
		"""Fields of `doctype` encrypted in the live site: declared in `clinic_encrypted_fields`, or
		holding an encrypted value in some live row (an app encrypts a field for every clinic)."""
		if doctype not in self._encrypted:
			declared = (frappe.get_hooks(ENCRYPT_HOOK) or {}).get(doctype) or []
			fields = {f for item in declared for f in ([item] if isinstance(item, str) else item)}
			meta = frappe.get_meta(doctype)
			valued = {k for row in records for k, v in row.items() if isinstance(v, str) and v}
			for df in meta.fields:
				if df.fieldname in valued and df.fieldname not in fields and df.fieldtype in TEXT_TYPES:
					if frappe.qb.get_query(
						doctype,
						fields=["name"],
						filters={df.fieldname: ["like", f"{crypto.PREFIX}%"]},
						limit=1,
					).run():
						fields.add(df.fieldname)
			self._encrypted[doctype] = fields
		return self._encrypted[doctype]

	def _values(self, doctype: str, records: list[dict]) -> None:
		"""Encryption: what a clinic export's plain values need; whether stored ciphertext decrypts."""
		groups = [(doctype, records)]
		for fieldname, child in child_tables(doctype):
			groups.append((child, [kid for row in records for kid in (row.get(fieldname) or [])]))
		c = self.report["ciphertext"]
		for dt, group in groups:
			if not group:
				continue
			enc = self.encrypted_fields(dt, group) if self.kind == CLINIC_EXPORT else set()
			for row in group:
				for key, value in row.items():
					if not isinstance(value, str) or not value:
						continue
					if value.startswith(crypto.PREFIX):
						if self.kind == CLINIC_EXPORT:
							c["kept"] += 1  # the export couldn't decrypt it either
						else:
							try:
								api.decrypt(value, self.company)
								c["decrypts"] += 1
							except api.ClinicDecryptionError:
								c["undecryptable"] += 1
					elif key in enc:
						_bump(self.report["encrypt"], f"{dt}.{key}")

	# --- apply

	def apply(self, staging: str) -> dict:
		"""Inserts the planned rows and stages the file contents; no commit (the caller's)."""
		restored: dict[str, int] = {}
		for doctype in sorted(self.insert):
			names = self.insert[doctype]
			if not names:
				continue
			records = [row for row in self.records(doctype) if row.get("name") in names]
			tables = child_tables(doctype)
			enc = self.encrypted_fields(doctype, records) if self.kind == CLINIC_EXPORT else set()
			kids: dict[str, list[dict]] = {}
			for row in records:
				for fieldname, child in tables:
					kids.setdefault(child, []).extend(row.get(fieldname) or [])
				if doctype == "File":
					row["thumbnail_url"] = None  # the thumbnail isn't in the source
				self._encrypt(row, enc)
			_insert(doctype, records)
			_bump(restored, doctype, len(records))
			for child, child_records in sorted(kids.items()):
				if child_records:
					cenc = (
						self.encrypted_fields(child, child_records) if self.kind == CLINIC_EXPORT else set()
					)
					for kid in child_records:
						self._encrypt(kid, cenc)
					_insert(child, child_records)
					_bump(restored, child, len(child_records))
		self._stage(staging)
		_raise_series(self.series)
		restored["files_written"] = len(self.file_writes)
		return restored

	def _encrypt(self, row: dict, fields: set[str]) -> None:
		for field in fields:
			value = row.get(field)
			if isinstance(value, str) and value and not value.startswith(crypto.PREFIX):
				row[field] = api.encrypt(value, self.company)

	def _stage(self, staging: str) -> None:
		if not self.file_writes:
			return
		os.makedirs(staging, exist_ok=True)
		moves = []
		for path, planned in sorted(self.file_writes.items()):
			staged = hashlib.sha256(path.encode()).hexdigest()[:32]
			digest = hashlib.md5(usedforsecurity=False)
			target = os.path.join(staging, staged)
			with self.zf.open(planned["member"]) as src:
				# `staged` is a hash in this restore's own staging folder, never a name from the source.
				with open(target, "wb") as dst:  # nosemgrep: frappe-security-file-traversal
					for block in iter(lambda: src.read(1 << 20), b""):
						digest.update(block)
						dst.write(block)
			if digest.hexdigest() != planned["md5"]:
				frappe.throw(_("A file of the source changed during the restore."))
			moves.append({"staged": staged, "final": path, "md5": planned["md5"], "files": planned["files"]})
		with open(os.path.join(staging, "moves.json"), "w") as f:  # nosemgrep: frappe-security-file-traversal
			json.dump(moves, f)


def _insert(doctype: str, records: list[dict]) -> None:
	"""Rows as they were, every column the live table still has; child tables nested under a table
	field are left out (inserted on their own). No controller runs."""
	columns = set(frappe.db.get_table_columns(doctype))
	fields = sorted(
		{k for row in records for k, v in row.items() if k in columns and not isinstance(v, list)}
	)
	values = [tuple(row.get(f) for f in fields) for row in records]
	for start in range(0, len(values), BATCH):
		frappe.db.bulk_insert(doctype, fields, values[start : start + BATCH])


def _raise_series(series: dict[str, int]) -> None:
	"""Naming series counters past the restored names (never lowered): a series reverted when its
	last record was deleted would hand a restored name out again."""
	table = frappe.qb.DocType("Series")
	for prefix, number in sorted(series.items()):
		frappe.qb.update(table).set(table.current, number).where(
			(table.name == prefix) & (table.current < number)
		).run()


# --- staged files ----------------------------------------------------------------------------------


def _sweep_staging() -> None:
	root = os.path.join(inbox_folder(), ".staging")
	if not os.path.isdir(root):
		return
	for entry in os.scandir(root):
		if not entry.is_dir(follow_symlinks=False) or not LOG_NAME.fullmatch(entry.name):
			continue
		status = frappe.db.get_value(LOG, entry.name, "status")
		if status == RESTORED:
			_finish_staging(entry.name)
		elif status not in (QUEUED, RESTORING):  # a restore that didn't commit
			shutil.rmtree(entry.path, ignore_errors=True)


def _finish_staging(log: str) -> None:
	"""After the commit: each staged file linked into place, exclusively. A path another file took
	meanwhile is never overwritten: the content goes under a new name and its rows point there."""
	folder = staging_folder(log)
	try:
		with open(os.path.join(folder, "moves.json")) as f:  # nosemgrep: frappe-security-file-traversal
			moves = json.load(f)
	except FileNotFoundError:
		moves = []
	for move in moves:
		staged = os.path.join(folder, move["staged"])
		final = move["final"]
		if not os.path.isfile(staged):
			continue  # placed by an earlier run
		if final != files.stored_path(_url(final)):
			continue  # not a file directly in a files folder: never written
		if not _place(staged, final):
			if files.content_hash(final) != move["md5"]:
				final = _place_unique(staged, final)
				url = files.urls_for(final)[0]
				for name in move["files"]:
					frappe.db.set_value("File", name, "file_url", url, update_modified=False)
				_commit()
		os.remove(staged)
	shutil.rmtree(folder, ignore_errors=True)


def _url(path: str) -> str | None:
	urls = files.urls_for(path)
	return urls[0] if urls else None


def _place(staged: str, final: str) -> bool:
	"""Link `staged` to `final` unless `final` exists. False if it does."""
	try:
		os.link(staged, final)
		return True
	except FileExistsError:
		return False
	except OSError as error:
		if error.errno != errno.EXDEV:
			raise
	# another file system: a copy beside the final path, then the exclusive link
	part = os.path.join(os.path.dirname(final), f".restore-{os.path.basename(staged)}.part")
	shutil.copyfile(staged, part)
	try:
		os.link(part, final)
		return True
	except FileExistsError:
		return False
	finally:
		os.remove(part)


def _place_unique(staged: str, final: str) -> str:
	base, ext = os.path.splitext(final)
	while True:
		candidate = f"{base}{frappe.generate_hash(length=6)}{ext}"
		if _place(staged, candidate):
			return candidate


# --- backup extract (scratch site) ------------------------------------------------------------------


def _attached_unstamped(doctype: str, names: list[str]) -> list[dict]:
	"""Files attached to these records but not stamped with a clinic (B1 exports their content)."""
	if doctype == "File" or not names:
		return []
	return frappe.qb.get_query(
		"File",
		fields=["*"],
		filters={
			"attached_to_doctype": doctype,
			"attached_to_name": ["in", names],
			"company": ["is", "not set"],
		},
	).run(as_dict=True)


def _with_children(doctype: str, chunk: list[dict]) -> list[dict]:
	names = [row["name"] for row in chunk]
	for fieldname, child in child_tables(doctype):
		by_parent: dict[str, list[dict]] = {}
		for kid in child_rows(doctype, fieldname, child, names):
			by_parent.setdefault(kid["parent"], []).append(kid)
		for row in chunk:
			row[fieldname] = by_parent.get(row["name"], [])
	return chunk


def _json(value) -> bytes:
	return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False).encode()


def extract(company: str, name: str | None = None) -> str:
	"""On a scratch site where a site backup was restored: the clinic's records as stored (ciphertext
	stays ciphertext), with child rows, unstamped attached File rows and file contents, as a source
	in this site's restore inbox. Returns its file name. As sensitive as the backup itself."""
	_only_platform()
	if not frappe.db.exists("Clinic Account", company):
		frappe.throw(_("Unknown clinic."))
	name = name or f"extract-{company_folder(company)}-{now_datetime():%Y%m%d%H%M%S}.zip"
	path = inbox_path(name)
	os.makedirs(inbox_folder(), exist_ok=True)
	try:
		_write_extract(company, f"{path}.part")
	except BaseException:
		if os.path.exists(f"{path}.part"):
			os.remove(f"{path}.part")
		raise
	os.replace(f"{path}.part", path)
	return name


def _write_extract(company: str, path: str) -> None:
	counts: dict[str, int] = {}
	attached: list[dict] = []
	written, missing = 0, 0
	with api.cross_clinic("extract of one clinic from a restored backup"):
		with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
			for doctype in clinic_doctypes():
				if doctype in NOT_RESTORED or doctype == "File":
					continue
				n = 0
				with zf.open(f"records/{doctype}.json", "w") as out:
					out.write(b"[")
					for chunk in batches(doctype, {"company": company}):
						attached += _attached_unstamped(doctype, [row["name"] for row in chunk])
						for row in _with_children(doctype, chunk):
							out.write((b",\n" if n else b"\n") + _json(row))
							n += 1
					out.write(b"\n]")
				if n:
					counts[doctype] = n
			file_rows = [row for chunk in batches("File", {"company": company}) for row in chunk]
			seen = {row["name"] for row in file_rows}
			file_rows += [row for row in attached if row["name"] not in seen]
			zf.writestr("records/File.json", b"[" + b",\n".join(_json(row) for row in file_rows) + b"]")
			counts["File"] = len(file_rows)
			paths = {
				row["name"]: files.stored_path(row.get("file_url"))
				for row in file_rows
				if not row.get("is_folder")
			}
			usage = files.usage({p for p in paths.values() if p})
			for row in file_rows:
				if row["name"] not in paths or (row.get("file_url") or "").startswith(files.REMOTE):
					continue  # a folder, or a file stored elsewhere
				stored = paths[row["name"]]
				if not stored or not os.path.isfile(stored):
					missing += 1
					continue
				# content another clinic's row also uses: only if it is what this row recorded
				foreign = [u for u in usage[stored] if u["name"] != row["name"] and u["company"] != company]
				if foreign and row.get("content_hash") != files.content_hash(stored):
					missing += 1
					continue
				zf.write(stored, f"files/{row['name']}/content")
				written += 1
			manifest = {
				"format": FORMAT,
				"kind": EXTRACT,
				"company": company,
				"generated_on": now_datetime(),
				"values": "stored",
				"counts": counts,
				"files": written,
				"missing_files": missing,
			}
			zf.writestr("manifest.json", _json(manifest))


# --- drill helpers -----------------------------------------------------------------------------------


def fingerprint(company: str) -> dict:
	"""Row count and SHA-256 of each clinic DocType's rows and child rows (name order), and of the
	stored contents of the clinic's files. Equal fingerprints: the same records, byte for byte.
	`File.thumbnail_url` is left out (a restore clears it)."""
	_only_platform()
	out: dict = {"records": {}, "files": None}
	file_digest, file_count = hashlib.sha256(), 0
	attached: list[dict] = []
	with api.cross_clinic("fingerprint of one clinic for a restore drill"):
		for doctype in clinic_doctypes():
			if doctype in NOT_RESTORED:
				continue
			digest, n = hashlib.sha256(), 0
			for chunk in batches(doctype, {"company": company}):
				attached += _attached_unstamped(doctype, [row["name"] for row in chunk])
				for row in _with_children(doctype, chunk):
					if doctype == "File":
						row.pop("thumbnail_url", None)
					digest.update(_json(row))
					n += 1
			if n:
				out["records"][doctype] = [n, digest.hexdigest()]
		if attached:
			digest = hashlib.sha256()
			for row in sorted(attached, key=lambda r: r["name"]):
				row.pop("thumbnail_url", None)
				digest.update(_json(row))
			out["records"]["File (attached, unstamped)"] = [len(attached), digest.hexdigest()]
		file_rows = [row for chunk in batches("File", {"company": company, "is_folder": 0}) for row in chunk]
		for row in sorted(file_rows + attached, key=lambda r: r["name"]):
			stored = files.stored_path(row.get("file_url"))
			if stored and os.path.isfile(stored):
				file_digest.update(f"{row['name']}:{files.content_hash(stored)}\n".encode())
				file_count += 1
	out["files"] = [file_count, file_digest.hexdigest()]
	return out


def fingerprints() -> dict:
	"""`fingerprint` of every clinic of the site, by Company."""
	_only_platform()
	return {
		company: fingerprint(company) for company in sorted(frappe.get_all("Clinic Account", pluck="name"))
	}


def drill_wipe(company: str) -> dict:
	"""Restore drill, on its scratch site only: the clinic's records (except NOT_RESTORED), child
	rows, File rows and the stored files only they use are deleted, as if lost. Refused unless the
	site's config has `restore_drill_site` and the caller is Administrator."""
	if frappe.session.user != "Administrator" or not frappe.conf.get(DRILL_FLAG):
		frappe.throw(_("The drill wipe runs only on a restore drill's scratch site."), frappe.PermissionError)
	deleted: dict[str, int] = {}
	paths: set[str] = set()
	with api.cross_clinic("restore drill: wipe one clinic on a scratch site"):
		for doctype in clinic_doctypes():
			if doctype in NOT_RESTORED:
				continue
			for chunk in batches(doctype, {"company": company}):
				names = [row["name"] for row in chunk]
				attached = _attached_unstamped(doctype, names)
				for row in attached + (chunk if doctype == "File" else []):
					paths.update(
						{files.stored_path(row.get("file_url")), files.stored_path(row.get("thumbnail_url"))}
					)
				if attached:
					frappe.db.delete("File", {"name": ["in", [row["name"] for row in attached]]})
					_bump(deleted, "File", len(attached))
				for child in sorted({c for _f, c in child_tables(doctype)}):
					frappe.db.delete(child, {"parenttype": doctype, "parent": ["in", names]})
				frappe.db.delete(doctype, {"company": company, "name": ["in", names]})
				_bump(deleted, doctype, len(names))
		paths.discard(None)
		usage = files.usage(paths)
		for path in sorted(paths):
			if not usage[path] and os.path.isfile(path):
				os.remove(path)
				_bump(deleted, "stored files")
	return deleted
