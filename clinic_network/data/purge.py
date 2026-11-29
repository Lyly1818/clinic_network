"""Purge of one clinic after its 90-day export window (spec 3.5, 3.6, 11).

Contract: specs/006-export-purge/contracts/export-purge.md. Runs only when
`lifecycle.purge_allowed(company)`; deletes that Company's data and nothing else, its users, then
its wrapped data key, then records the purge with `lifecycle.mark_purged`. Commits per batch, so
a stopped run loses at most one batch and the next run carries on. Each run is logged in a
Clinic Purge Log (platform scope), which the purge never deletes.

Rows are deleted directly (`frappe.db.delete`), not through their controllers: the processor is
deleting a whole controller's dataset, submitted ledger documents can't be cancelled one by one,
and append-only rows refuse `on_trash`. ERPNext's own deletion of a company's transactions works
the same way.
"""

import contextlib
import json
import os

import frappe
from frappe import _
from frappe.utils import now_datetime

from clinic_network import api, lifecycle, scope, tenancy
from clinic_network.data import BATCH, batches, child_tables, clinic_doctypes, export

LOG = "Clinic Purge Log"
RUNNING, DONE, FAILED = "Running", "Done", "Failed"
REASON = "purge of a cancelled clinic after its export window"
# Created for each user by Frappe and deleted by User.on_trash into a Deleted Document copy
USER_SATELLITES = ("Notification Settings",)
# Framework rows that name a record through a Data field rather than a Dynamic Link
DATA_REFERENCES = (
	("Access Log", "export_from", "reference_document"),
	("Email Queue", "reference_doctype", "reference_name"),
	("Error Log", "reference_doctype", "reference_name"),
	("Milestone", "reference_type", "reference_name"),
	("Notification Log", "document_type", "document_name"),
	("Version", "ref_doctype", "docname"),
)


def daily() -> None:
	"""Scheduler: start the purge of every Archived clinic whose purge is allowed now."""
	accounts = frappe.get_all(
		"Clinic Account", filters={"status": lifecycle.ARCHIVED, "purged_on": ["is", "not set"]}, pluck="name"
	)
	for company in accounts:
		if lifecycle.purge_allowed(company):
			frappe.enqueue(
				"clinic_network.data.purge.run",
				queue="long",
				timeout=6 * 3600,
				company=company,
				job_id=f"clinic_purge::{company}",
				deduplicate=True,
			)


def run(company: str) -> str | None:
	"""Purge `company` if the lifecycle allows it. Returns the Clinic Purge Log, or None."""
	if not lifecycle.purge_allowed(company):
		return None
	log = None
	try:
		with api.cross_clinic(REASON):
			log = _open_log(company)
			_commit()
			_Purge(company, log).run()
	except Exception as error:
		_rollback()
		frappe.log_error(title=f"Clinic purge failed: {company}", reference_doctype=LOG, reference_name=log)
		if log:
			# the error class only: messages may quote record values
			frappe.db.set_value(LOG, log, {"status": FAILED, "error": type(error).__name__})
			_commit()
	return log


def _open_log(company: str) -> str:
	"""The clinic's unfinished log (a resumed purge), or a new one."""
	unfinished = frappe.get_all(
		LOG, filters={"company": company, "status": ["in", (RUNNING, FAILED)]}, pluck="name", limit=1
	)
	if unfinished:
		log = frappe.get_doc(LOG, unfinished[0])
	else:
		log = frappe.get_doc(
			{"doctype": LOG, "company": company, "started_on": now_datetime(), "deleted": "{}", "attempts": 0}
		)
	log.status = RUNNING
	log.attempts = (log.attempts or 0) + 1
	log.error = None
	# A platform record kept by the system; called inside run()'s cross_clinic block.
	log.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return log.name


def _commit() -> None:
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def _rollback() -> None:
	frappe.db.rollback()


class _Purge:
	def __init__(self, company: str, log: str):
		self.company = company
		self.log = log
		saved = frappe.db.get_value(LOG, log, ["deleted", "files_deleted", "users_deleted"], as_dict=True)
		self.deleted: dict[str, int] = json.loads(saved.deleted or "{}")
		self.files = saved.files_deleted or 0
		self.users = saved.users_deleted or 0
		self.holders = _reference_holders()

	def run(self) -> None:
		self._users()
		self._checkpoint()
		for doctype in clinic_doctypes():
			self._doctype(doctype)
		self._company_rows_of_shared_records()
		self._deleted_documents()
		self._delete("User Permission", {"allow": "Company", "for_value": self.company})
		self._delete("Clinic Audit Seal", {"company": self.company})
		export.remove_folder(self.company)
		# Last: without its key, whatever encrypted value survived anywhere can't be read.
		frappe.db.set_value("Clinic Account", self.company, "wrapped_data_key", None)
		tenancy.local_cache("clinic_data_keys").pop(self.company, None)
		frappe.clear_document_cache("Clinic Account", self.company)
		total = sum(self.deleted.values())
		lifecycle.mark_purged(
			self.company,
			_("Purged: {0} records, {1} files, {2} users").format(total, self.files, self.users),
		)
		frappe.db.set_value(LOG, self.log, {**self._counts(), "status": DONE, "finished_on": now_datetime()})
		_commit()

	# --- bookkeeping

	def _count(self, doctype: str, n: int) -> None:
		if n:
			self.deleted[doctype] = self.deleted.get(doctype, 0) + n

	def _counts(self) -> dict:
		return {
			"deleted": json.dumps(self.deleted, sort_keys=True),
			"files_deleted": self.files,
			"users_deleted": self.users,
		}

	def _checkpoint(self) -> None:
		frappe.db.set_value(LOG, self.log, self._counts())
		_commit()

	def _delete(self, doctype: str, filters: dict) -> int:
		n = frappe.db.count(doctype, filters)
		if n:
			frappe.db.delete(doctype, filters)
			self._count(doctype, n)
		return n

	# --- users of the clinic (decision D3)

	def _users(self) -> None:
		staff = frappe.get_all(
			"User Permission",
			filters={"allow": "Company", "for_value": self.company},
			pluck="user",
			distinct=True,
		)
		clients = frappe.get_all(
			"Patient", filters={"company": self.company, "user_id": ["is", "set"]}, pluck="user_id"
		)
		primary = frappe.db.get_value("Clinic Account", self.company, "primary_contact")
		kept = tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES
		deleted = []
		for user in sorted(set(staff) | set(clients)):
			if user in ("Administrator", "Guest") or not frappe.db.exists("User", user):
				continue  # deleted by an earlier, interrupted run
			if tenancy.user_clinics(user) != {self.company}:
				continue  # also belongs elsewhere: only its membership of this clinic goes
			if set(frappe.get_roles(user)) & kept:
				continue
			if user == primary:
				# The Clinic Account (kept) links to it: disabled, in no clinic, signed out.
				frappe.db.set_value("User", user, "enabled", 0)
				self._delete("User Permission", {"user": user})
				from frappe.sessions import clear_sessions

				clear_sessions(user=user, force=True)
				continue
			# The Contact Frappe made for the user (not stamped with a clinic): User.on_trash only
			# unlinks it, which would keep the person's name and email.
			if own := frappe.get_all(
				"Contact", filters={"user": user, "company": ["is", "not set"]}, pluck="name"
			):
				self._records("Contact", own, company=None)
			# force: the platform's own records may still name the user (Clinic Lifecycle Event.user);
			# permanently: no Deleted Document copy of the user.
			with api.cross_clinic(REASON):
				frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
			deleted.append(user)
			self.users += 1
		if deleted:
			self._delete(
				"Deleted Document",
				{"deleted_doctype": ["in", USER_SATELLITES], "deleted_name": ["in", deleted]},
			)
		tenancy.clear_membership_cache()

	# --- records

	def _doctype(self, doctype: str) -> None:
		filters = {"company": self.company}
		seen = None
		while names := frappe.qb.get_query(
			doctype, fields=["name"], filters=filters, order_by="name asc", limit=BATCH
		).run(pluck=True):
			if names[0] == seen:
				frappe.throw(_("Purge made no progress on {0}").format(doctype))
			seen = names[0]
			self._records(doctype, names)
			self._checkpoint()

	def _records(self, doctype: str, names: list[str], company: str | None = "") -> None:
		"""One batch: its files, the framework rows pointing at it, its child rows, then the rows.
		Rows are the clinic's (`company` = the clinic) unless `company=None`: unstamped rows the
		caller selected as the clinic's."""
		self._attached_files(doctype, names)
		if doctype == "File":
			self._files(names)
		self._references(doctype, names)
		for child in sorted({c for _f, c in child_tables(doctype)}):
			frappe.db.delete(child, {"parenttype": doctype, "parent": ["in", names]})
		owner = ["is", "not set"] if company is None else self.company
		self._delete(doctype, {"company": owner, "name": ["in", names]})

	def _company_rows_of_shared_records(self) -> None:
		"""Child rows that name the clinic's Company inside records it doesn't own (a global Item's
		Item Default for the clinic, a Supplier's Party Account, ...): they point at its deleted
		accounts and warehouses, and would stop those records from being saved."""
		for child in frappe.get_all("DocType", filters={"istable": 1, "is_virtual": 0}, pluck="name"):
			df = frappe.get_meta(child).get_field("company")
			if df and df.fieldtype == "Link" and df.options == "Company" and frappe.db.table_exists(child):
				self._delete(child, {"company": self.company})
		self._checkpoint()

	def _references(self, doctype: str, names: list[str]) -> None:
		for holder, type_field, name_field in self.holders:
			filters = {type_field: doctype, name_field: ["in", names]}
			if tables := child_tables(holder):
				if found := frappe.get_all(holder, filters=filters, pluck="name"):
					for child in sorted({c for _f, c in tables}):
						frappe.db.delete(child, {"parenttype": holder, "parent": ["in", found]})
			self._delete(holder, filters)

	def _attached_files(self, doctype: str, names: list[str]) -> None:
		"""Files attached to the batch that aren't stamped with the clinic (stamped ones go with
		the File DocType). Never a File stamped with another Company."""
		attached = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": doctype,
				"attached_to_name": ["in", names],
				"company": ["is", "not set"],
			},
			pluck="name",
		)
		if attached:
			self._files(attached)
			self._delete("File", {"name": ["in", attached]})

	def _files(self, names: list[str]) -> None:
		"""Remove the stored content of these File rows, unless another File row uses it (Frappe
		stores identical content once and points every copy at it)."""
		stored = frappe.get_all(
			"File",
			filters={"name": ["in", names]},
			fields=["file_url", "thumbnail_url", "is_private", "file_name"],
		)
		for f in stored:
			for url in {f.file_url, f.thumbnail_url} - {None, ""}:
				if url.startswith(("http://", "https://")):
					continue
				others = {"name": ["not in", names]}
				if frappe.db.exists("File", {**others, "file_url": url}) or frappe.db.exists(
					"File", {**others, "thumbnail_url": url}
				):
					continue
				path = _stored_path(url, f.is_private)
				if path and os.path.isfile(path):
					os.remove(path)
					self.files += 1

	def _deleted_documents(self) -> None:
		"""Deleted Document copies of the clinic's records (deleted earlier by the clinic), and the
		framework rows (versions, ...) that still point at those records."""
		doctypes = clinic_doctypes()
		for chunk in batches("Deleted Document", {"deleted_doctype": ["in", doctypes]}):
			mine = [d for d in chunk if _company_of(d.get("data")) == self.company]
			for d in mine:
				self._references(d["deleted_doctype"], [d["deleted_name"]])
			if mine:
				self._delete("Deleted Document", {"name": ["in", [d["name"] for d in mine]]})
				self._checkpoint()


def _company_of(data: str | None) -> str | None:
	try:
		return (json.loads(data or "{}") or {}).get("company")
	except ValueError, AttributeError:
		return None


def _stored_path(url: str, is_private) -> str | None:
	with contextlib.suppress(frappe.ValidationError):
		return frappe.get_doc(
			{"doctype": "File", "file_url": url, "file_name": os.path.basename(url), "is_private": is_private}
		).get_full_path()
	return None


def _reference_holders() -> list[tuple[str, str, str]]:
	"""(DocType, type field, name field) of the `framework` rows that point at one record by DocType
	and name: every Dynamic Link (DocShare, User Permission, Activity Log, View Log, ...) and the
	Data-field pairs in DATA_REFERENCES (Version, Email Queue, Notification Log, ...)."""
	holders = []
	doctypes = frappe.get_all("DocType", filters={"istable": 0, "issingle": 0, "is_virtual": 0}, pluck="name")
	for dt in doctypes:
		if scope.scope_of(dt) != scope.FRAMEWORK or not frappe.db.table_exists(dt):
			continue
		meta = frappe.get_meta(dt)
		for df in meta.get_dynamic_link_fields():
			if df.options and meta.has_field(df.options):
				holders.append((dt, df.options, df.fieldname))
	for dt, type_field, name_field in DATA_REFERENCES:
		if frappe.db.table_exists(dt) and all(
			frappe.get_meta(dt).has_field(f) for f in (type_field, name_field)
		):
			holders.append((dt, type_field, name_field))
	return sorted(set(holders))
