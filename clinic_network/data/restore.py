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
import hmac
import json
import os
import re
import shutil
import unicodedata
import zipfile

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from clinic_network import (
	api,
	audit,
	crypto,
	lifecycle,
	provisioning,
	scope,
	support_access,
	tenancy,
	user_links,
)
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
DRILL_FLAG = "restore_drill_site"
SIGNATURE = "signature.json"  # a backup extract's HMAC over its members (review M4)
EXTRACT_KEY = "restore-extract:v1"  # label of its key, derived from the master key
# Limits read from the ZIP's own directory before any member is read (review L4). A clinic's
# biggest records file or stored file is far below a member's limit.
MAX_MEMBERS = 1_000_000
MAX_MEMBER_BYTES = 2 * 1024**3
MAX_TOTAL_BYTES = 200 * 1024**3
# A restored name never pushes its naming series further past the live counter than this
# (review L6): a shared counter far ahead would skip numbers for every clinic.
MAX_SERIES_JUMP = 100_000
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
	"""Platform Admin or System Manager, acting as the platform: a clinic member holding such a role,
	or a support user under a clinic's grant, has a clinic's access class and is refused (review L2)."""
	user = frappe.session.user
	if (user == "Administrator" or set(frappe.get_roles(user)) & set(ROLES)) and tenancy.access(user)[0] in (
		tenancy.PLATFORM,
		tenancy.ALL,
	):
		return
	frappe.throw(_("Only platform admins can restore a clinic's data."), frappe.PermissionError)


# --- requests --------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def request_dry_run(company: str, source: str, allow_missing_links: bool = False) -> str:
	"""Platform: check what restoring `source` into `company` would do. Returns the log's name.
	`allow_missing_links`: accept links to global records that exist nowhere (recorded in the log;
	never links to clinic records)."""
	log = _create_log(company, source, allow_missing_links)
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


def check_now(company: str, source: str, allow_missing_links: bool = False) -> dict:
	"""Command line (bench execute): the dry run, now. Returns the log, its status and the report."""
	log = _create_log(company, source, allow_missing_links)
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


def _create_log(company: str, source: str, allow_missing_links: bool = False) -> str:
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
			"allow_missing_links": 1 if frappe.utils.sbool(allow_missing_links) else 0,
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
	row = frappe.db.get_value(
		LOG, log, ["status", "company", "source_file", "allow_missing_links"], as_dict=True, for_update=True
	)
	if not row or row.status != CHECKING:
		return
	try:
		with api.cross_clinic(REASON_CHECK):
			sha = _sha256(inbox_path(row.source_file))
			report, plan = _check(row.company, row.source_file, sha, bool(row.allow_missing_links))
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
		["status", "company", "source_file", "source_sha256", "report", "allow_missing_links"],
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
			report, plan = _check(row.company, row.source_file, sha, bool(row.allow_missing_links))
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
			(
				"write",
				"reuse",
				"remote",
				"missing_content",
				"unsafe_url",
				"without_record",
				"collisions",
				"public",
			),
			0,
		),
		"encrypt": {},
		"ciphertext": {"kept": 0, "decrypts": 0, "undecryptable": 0},
		"not_restored": {},
		"unknown": {},
		"dropped_columns": {},
		"collisions": {},
		"foreign_links": {},
		"missing_links": {},
		"missing_clinic_links": {},
		"loose_names": {},
		"portal_users": 0,
		"practitioner_users": 0,
		"foreign_users": {},
		"users_without_clinic": 0,
		"planted_ciphertext": 0,
		"series_jumps": 0,
		"mixed": {},
		"malformed": {},
		"refusals": [],
	}


def _check(
	company: str, source: str, sha: str, allow_missing_links: bool = False
) -> tuple[dict, "_Plan | None"]:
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
		shape = _shape(zf) if zf else "UnknownSource"
		manifest = _manifest(zf) if not shape else None
		if shape:
			refusals.add(shape)
		elif not manifest:
			refusals.add("UnknownSource")
		elif manifest["kind"] == EXTRACT and not _signed(zf):
			refusals.add("BadSignature")  # first: nothing of an unsigned extract is trusted
		elif manifest.get("company") != company:
			report["kind"] = manifest["kind"]
			refusals.add("OtherCompany")
		elif status is not None:
			report["kind"] = manifest["kind"]
			if manifest["kind"] == CLINIC_EXPORT and not frappe.db.exists(
				"Clinic Data Export", {"company": company, "kind": CLINIC_EXPORT, "sha256": sha}
			):
				# nothing of a ZIP the platform didn't make is checked against the site: its counts
				# would tell which names exist in other clinics (isolation review L4)
				refusals.add("UnknownExport")
			elif manifest["kind"] == CLINIC_EXPORT and not isinstance(manifest.get("decrypted_fields"), dict):
				refusals.add("ExportWithoutFields")  # made before exports listed them: make a new one
			else:
				plan = _Plan(company, zf, manifest, report, allow_missing_links)
				plan.check()
				refusals |= plan.refusals
	finally:
		if zf and not plan:
			zf.close()
	report["refusals"] = sorted(refusals)
	return report, plan


def _shape(zf) -> str | None:
	"""A refusal from the ZIP's directory alone, before any member is read: too many or too large
	members (review L4), or a name twice (a ZIP may hold two members of one name)."""
	infos = zf.infolist()
	if (
		len(infos) > MAX_MEMBERS
		or any(i.file_size > MAX_MEMBER_BYTES for i in infos)
		or sum(i.file_size for i in infos) > MAX_TOTAL_BYTES
	):
		return "TooLarge"
	names = [i.filename for i in infos]
	if len(set(names)) != len(names):
		return "Malformed"
	return None


# --- signed backup extracts (review M4) ------------------------------------------------------------


def _member_digests(zf) -> dict[str, str]:
	out = {}
	for info in zf.infolist():
		if info.filename == SIGNATURE:
			continue
		digest = hashlib.sha256()
		with zf.open(info) as f:
			for block in iter(lambda: f.read(1 << 20), b""):
				digest.update(block)
		out[info.filename] = digest.hexdigest()
	return out


def _mac(digests: dict[str, str]) -> str:
	"""HMAC-SHA256 over every member's SHA-256 (the manifest's included), keyed by a key derived from
	the master key: only a site holding the master key makes an extract this site accepts."""
	return hmac.new(crypto.derived_key(EXTRACT_KEY), _json(digests), hashlib.sha256).hexdigest()


def _sign_extract(path: str) -> None:
	with zipfile.ZipFile(path) as zf:
		digests = _member_digests(zf)
	with zipfile.ZipFile(path, "a") as zf:
		zf.writestr(SIGNATURE, _json({"members": digests, "hmac": _mac(digests)}))


def _signed(zf) -> bool:
	try:
		signature = json.loads(zf.read(SIGNATURE))
	except KeyError, ValueError:
		return False
	digests = _member_digests(zf)
	return (
		isinstance(signature, dict)
		and signature.get("members") == digests
		and hmac.compare_digest(str(signature.get("hmac") or ""), _mac(digests))
	)


def _name_key(name: str) -> str:
	"""A name as the database compares it (utf8mb4_unicode_ci): without case, accents or trailing
	spaces. Approximate; the database's own answer is used wherever it is asked."""
	plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
	return plain.casefold().rstrip(" ")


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

	def __init__(
		self, company: str, zf: zipfile.ZipFile, manifest: dict, report: dict, allow_missing_links=False
	):
		self.company = company
		self.zf = zf
		self.kind = manifest["kind"]
		self.report = report
		self.allow_missing_links = allow_missing_links
		# B1 exports: exactly the fields the export decrypted are encrypted again (review H2, M1);
		# values it couldn't decrypt are listed and kept as they are.
		listed = manifest.get("decrypted_fields") or {}
		self.decrypted = {
			dt: {f for f in fields if isinstance(f, str)}
			for dt, fields in listed.items()
			if isinstance(dt, str) and isinstance(fields, list)
		}
		self.undecryptable = {
			(u.get("doctype"), u.get("name"), u.get("field"))
			for u in manifest.get("undecryptable") or []
			if isinstance(u, dict)
		}
		self._queryable: dict[str, bool] = {}
		self._disk: dict[str, dict[str, list[str]]] = {}  # files folder -> name key -> stored names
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
			# two names the database holds as one (case, accents, trailing spaces) are one name twice
			if len(valid) != len(names) or len({_name_key(n) for n in valid}) != len(valid):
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
		self._series_check()

	def _series_check(self) -> None:
		"""A restored name may raise its series counter, never far past it (review L6)."""
		table = frappe.qb.DocType("Series")
		prefixes = sorted(self.series)
		for start in range(0, len(prefixes), BATCH):
			chunk = prefixes[start : start + BATCH]
			for name, current in (
				frappe.qb.from_(table).select(table.name, table.current).where(table.name.isin(chunk)).run()
			):
				if name in self.series and self.series[name] > (current or 0) + MAX_SERIES_JUMP:
					self.report["series_jumps"] += 1
					self.refusals.add("SeriesJump")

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
		self._users(doctype, rows_in)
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
		"""An unstamped File attached to a clinic record of the source (B1's `attached` files): never a
		record of a DocType that isn't a clinic's here (review L3)."""
		target = row.get("attached_to_doctype")
		return (
			doctype == "File"
			and not row.get("company")
			and target in self.live
			and row.get("attached_to_name") in self.names.get(target, set())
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
			if len({_name_key(n) for n in names}) != len(names):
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
		"""(label, DocType, name) of what a row points to: Links, Dynamic Links, declared references."""
		meta = frappe.get_meta(doctype)
		for df in meta.get_link_fields():
			yield f"{doctype}.{df.fieldname}", df.options, row.get(df.fieldname)
		for df in meta.get_dynamic_link_fields():
			yield f"{doctype}.{df.fieldname}", row.get(df.options), row.get(df.fieldname)
		if pair := REFERENCE_FIELDS.get(doctype):
			yield f"{doctype}.{pair[1]}", row.get(pair[0]), row.get(pair[1])

	def _links(self, doctype: str, records: list[dict]) -> None:
		"""Every link of a row to insert must name, exactly, a record of the source or a live record
		that is the clinic's or no clinic's. The database finds names without case, accents or
		trailing spaces, so any live row it returns that isn't exactly the name asked for refuses
		(`LooseName`, review H1): after the restore, a join would reach it. A link to another clinic's
		record refuses (`ForeignLink`); to a clinic record that exists nowhere, too (`MissingLink`);
		to a global record that exists nowhere, unless the operator allowed it (review L1)."""
		wanted: dict[str, dict[str, set[str]]] = {}
		tables = child_tables(doctype)
		for row in records:
			refs = list(self._refs(doctype, row))
			for fieldname, child in tables:
				for kid in row.get(fieldname) or []:
					refs += list(self._refs(child, kid))
			for label, target, name in refs:
				if not (isinstance(target, str) and target and isinstance(name, str) and name):
					continue
				if target in self.live and name in self.names.get(target, set()):
					continue  # a record of the source (inserted, or the clinic's live one)
				wanted.setdefault(target, {}).setdefault(name, set()).add(label)
		r = self.report
		for target, by_name in sorted(wanted.items()):
			clinic = target in self.live
			if not clinic and not self._can_query(target):
				for labels in by_name.values():
					self._missing_global(labels)
				continue
			names = sorted(by_name)
			found, loose = {}, 0
			fields = ["name", "company"] if clinic else ["name"]
			for start in range(0, len(names), BATCH):
				for row in frappe.qb.get_query(
					target, fields=fields, filters={"name": ["in", names[start : start + BATCH]]}
				).run(as_dict=True):
					if row.name in by_name:
						found[row.name] = row.get("company")
					else:
						loose += 1
			if loose:
				_bump(r["loose_names"], target, loose)
				self.refusals.add("LooseName")
			for name, labels in sorted(by_name.items()):
				if name not in found:
					if clinic:
						_bump(r["missing_clinic_links"], target)
						self.refusals.add("MissingLink")
					else:
						self._missing_global(labels)
				elif clinic and found[name] and found[name] != self.company:
					_bump(r["foreign_links"], target)
					self.refusals.add("ForeignLink")

	def _missing_global(self, labels: set[str]) -> None:
		for label in labels:
			_bump(self.report["missing_links"], label)
		if not self.allow_missing_links:
			self.refusals.add("MissingGlobalLink")

	def _can_query(self, doctype: str) -> bool:
		if doctype not in self._queryable:
			ok = bool(frappe.db.exists("DocType", doctype))
			if ok:
				meta = frappe.get_meta(doctype)
				ok = not meta.issingle and not meta.is_virtual and frappe.db.table_exists(doctype)
			self._queryable[doctype] = ok
		return self._queryable[doctype]

	def _users(self, doctype: str, records: list[dict]) -> None:
		"""Users the restored rows name. Every one (Link-to-User fields of the record and its child
		rows, Dynamic Links of type User) follows the user-link rule of a clinic member's save
		(`user_links.has_permission`, spec 012; isolation review M8). Patient.user_id and Healthcare
		Practitioner.user_id follow their stricter rules too (review M2), exact names only."""
		self._user_links(doctype, records)
		for row in records:
			user = row.get("user_id")
			if not user or doctype not in ("Patient", "Healthcare Practitioner"):
				continue
			if not isinstance(user, str) or frappe.db.get_value("User", user, "name") != user:
				allowed = False  # a user that doesn't exist, or another spelling of one
			else:
				doc = frappe.get_doc(
					{"doctype": doctype, "name": row["name"], "company": self.company, "user_id": user}
				)
				allowed = (
					self._portal_user_allowed(doc)
					if doctype == "Patient"
					else self._practitioner_allowed(doc)
				)
			if not allowed and doctype == "Patient":
				self.report["portal_users"] += 1
				self.refusals.add("PortalUser")
			elif not allowed:
				self.report["practitioner_users"] += 1
				self.refusals.add("PractitionerUser")

	def _user_links(self, doctype: str, records: list[dict]) -> None:
		"""A user who is a member of another clinic, or holds a platform, superuser or support role,
		refuses (`ForeignUser`): a normal save refuses them, and a purge of this clinic would delete
		their rows site-wide (isolation review L5). A user who belongs to no clinic now is a former
		member: reported, not refused. Administrator and Guest, which the framework itself writes
		into rows, are neither. Users that don't exist exactly are the link check's (`_links`)."""
		special = tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES | {support_access.SUPPORT_ROLE}
		for label, user in self._user_values(doctype, records):
			if not isinstance(user, str) or not user or user in ("Administrator", "Guest"):
				continue
			if frappe.db.get_value("User", user, "name") != user:
				continue
			clinics = tenancy.user_clinics(user)
			if clinics - {self.company} or set(frappe.get_roles(user)) & special:
				_bump(self.report["foreign_users"], label)
				self.refusals.add("ForeignUser")
			elif not clinics:
				self.report["users_without_clinic"] += 1

	@staticmethod
	def _user_values(doctype: str, records: list[dict]):
		"""(label, user) of each user a row names: what `user_links._values` reads from a document,
		read here from the source's rows (the record's own and its child rows')."""
		for table, fieldname in user_links.user_link_fields(doctype):
			for row in records:
				for item in (row.get(table) or []) if table else [row]:
					if isinstance(item, dict):
						yield f"{doctype}.{fieldname}", item.get(fieldname)
		tables = child_tables(doctype)
		for row in records:
			items = [(doctype, row)] + [
				(child, kid)
				for fieldname, child in tables
				for kid in (row.get(fieldname) or [])
				if isinstance(kid, dict)
			]
			for dt, item in items:
				for df in frappe.get_meta(dt).get_dynamic_link_fields():
					if item.get(df.options) == "User":
						yield f"{dt}.{df.fieldname}", item.get(df.fieldname)

	@staticmethod
	def _portal_user_allowed(doc) -> bool:
		try:
			tenancy.validate_patient_portal_user(doc)
		except frappe.PermissionError:
			return False
		return True

	@staticmethod
	def _practitioner_allowed(doc) -> bool:
		return provisioning._practitioner_user_allowed(doc)

	def _files(self, records: list[dict]) -> set[str]:
		"""Checks the content of each File row to insert; returns the rows not restored."""
		f = self.report["files"]
		skipped = set()
		for row in records:
			if row.get("is_folder"):
				continue
			url = row.get("file_url") or ""
			# A file of a clinic record is private, as a save keeps it (scope.ClinicFileMixin, review M3)
			if scope.scope_of(row.get("attached_to_doctype") or "") == scope.DIRECT and not (
				row.get("is_private") in (1, "1", True)
				and (url.startswith("/private/files/") or url.startswith(files.REMOTE))
			):
				f["public"] += 1
				self.refusals.add("PublicFile")
				skipped.add(row["name"])
				continue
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
			if self._variant_collision(url, path):
				self._file_collision()
				continue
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

	def _variant_collision(self, url: str, path: str) -> bool:
		"""File names the database holds as one (isolation review H3): Frappe finds a File row by URL
		without case, accents or trailing spaces (`find_file_by_url`) while the disk keeps both
		names, so a restored `Scan.pdf` beside another clinic's `scan.pdf` could serve that file.
		Refused: a File row of another clinic (or an unstamped one not in the source) whose URL
		matches only so; a stored file whose name matches only so and that no row of this clinic
		alone uses; and two paths of the source that match so. Exact matches keep their rules."""
		source_files = self.names.get("File", set())
		for field in ("file_url", "thumbnail_url"):
			for other in frappe.qb.get_query(
				"File", fields=["name", "company", field], filters={field: url}
			).run(as_dict=True):
				foreign = other.company != self.company and not (
					not other.company and other.name in source_files
				)
				if other[field] != url and foreign:
					return True
		folder, base = os.path.split(path)
		key = _name_key(base)
		variants = [n for n in self._disk_names(folder).get(key, []) if n != base]
		if variants:
			usage = files.usage({os.path.join(folder, n) for n in variants})
			for rows in usage.values():
				if not rows or any(r["company"] != self.company for r in rows):
					return True  # nobody's, or not only this clinic's
		return any(
			p != path and os.path.dirname(p) == folder and _name_key(os.path.basename(p)) == key
			for p in self.file_writes
		)

	def _disk_names(self, folder: str) -> dict[str, list[str]]:
		"""The names stored in a files folder, by `_name_key`: one listing per folder and check."""
		if folder not in self._disk:
			names: dict[str, list[str]] = {}
			try:
				with os.scandir(folder) as entries:
					for entry in entries:
						names.setdefault(_name_key(entry.name), []).append(entry.name)
			except FileNotFoundError:
				pass  # no files folder yet: nothing stored to collide with
			self._disk[folder] = names
		return self._disk[folder]

	def _file_collision(self) -> None:
		self.report["files"]["collisions"] += 1
		self.refusals.add("FileCollision")

	def _md5(self, member: str) -> str:
		digest = hashlib.md5(usedforsecurity=False)
		with self.zf.open(member) as f:
			for block in iter(lambda: f.read(1 << 20), b""):
				digest.update(block)
		return digest.hexdigest()

	def _values(self, doctype: str, records: list[dict]) -> None:
		"""Encryption. A clinic export: the fields it decrypted are encrypted again; a value still
		encrypted is kept only if the export listed it as undecryptable, else it was planted
		(review H2). A backup extract: whether its stored ciphertext decrypts with the live key."""
		groups = [(doctype, records)]
		for fieldname, child in child_tables(doctype):
			groups.append((child, [kid for row in records for kid in (row.get(fieldname) or [])]))
		c = self.report["ciphertext"]
		for dt, group in groups:
			enc = self.decrypted.get(dt, set()) if self.kind == CLINIC_EXPORT else set()
			for row in group:
				for key, value in row.items():
					if not isinstance(value, str) or not value:
						continue
					if not value.startswith(crypto.PREFIX):
						if key in enc:
							_bump(self.report["encrypt"], f"{dt}.{key}")
					elif self.kind == CLINIC_EXPORT:
						if (dt, row.get("name"), key) in self.undecryptable:
							c["kept"] += 1  # the export couldn't decrypt it either
						else:
							self.report["planted_ciphertext"] += 1
							self.refusals.add("PlantedCiphertext")
					else:
						try:
							api.decrypt(value, self.company)
							c["decrypts"] += 1
						except api.ClinicDecryptionError:
							c["undecryptable"] += 1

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
			enc = self.decrypted.get(doctype, set()) if self.kind == CLINIC_EXPORT else set()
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
					cenc = self.decrypted.get(child, set()) if self.kind == CLINIC_EXPORT else set()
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
		_sign_extract(f"{path}.part")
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


def key_check(company: str) -> dict:
	"""Restore drill: whether this process's master key unwraps the clinic's data key (from the
	restored backup) and round-trips a value, whatever ciphertext the clinic holds (review L7)."""
	_only_platform()
	probe = "restore drill key check"
	try:
		unwraps = api.decrypt(api.encrypt(probe, company), company) == probe
	except frappe.ValidationError:  # ClinicDecryptionError, or no data key
		unwraps = False
	return {"unwraps": unwraps}


def _site_name() -> str:
	return frappe.local.site or ""


def _own_site_config() -> dict:
	"""The site's own site_config.json, without common_site_config.json (which frappe.conf merges
	in, so `bench set-config -g` would reach every site)."""
	path = os.path.join(frappe.local.site_path, "site_config.json")
	try:
		# the site's own config file, never a name from a caller
		with open(path) as f:  # nosemgrep: frappe-security-file-traversal
			config = json.load(f)
	except OSError, ValueError:
		return {}
	return config if isinstance(config, dict) else {}


def drill_wipe(company: str) -> dict:
	"""Restore drill, on its scratch site only: the clinic's records (except NOT_RESTORED), child
	rows, File rows and the stored files only they use are deleted, as if lost. Refused unless the
	site's own site_config.json has `restore_drill_site` and its name contains "drill"."""
	# The guard is the site: the flag in its own config, and "drill" in its name, as the drill
	# script makes its scratch site (review M6). Administrator only besides (bench execute).
	if not (_own_site_config().get(DRILL_FLAG) and "drill" in _site_name()):
		frappe.throw(_("The drill wipe runs only on a restore drill's scratch site."), frappe.PermissionError)
	if frappe.session.user != "Administrator":
		frappe.throw(_("The drill wipe runs only from the command line."), frappe.PermissionError)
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
