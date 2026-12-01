"""Purge of one clinic after its 90-day export window (spec 3.5, 3.6, 11).

Contract: specs/006-export-purge/contracts/export-purge.md. Runs only when
`lifecycle.purge_allowed(company)`; deletes that Company's data and nothing else, its users, then
its wrapped data key, then records the purge with `lifecycle.mark_purged`. Commits per batch, so
a stopped run loses at most one batch and the next run carries on. Each run is logged in a
Clinic Purge Log (platform scope), which the purge never deletes.

Rows are deleted directly (`frappe.db.delete`), not through their controllers: the processor is
deleting a whole controller's dataset, submitted ledger documents can't be cancelled one by one,
and append-only rows refuse `on_trash`. ERPNext's own deletion of a company's transactions works
the same way. What `delete_doc` would also clean up is done here: global search and stored
password rows, framework rows naming the record, attached files.

The clinic's Clinic Audit Log and its seals are kept (decision D5: audit rows are append-only,
constitution), so the chain still verifies after the purge.

Its addresses go too (decision D10): after the purge no host resolves to the clinic. Its Clinic
Signup row is kept without the request's IP (decision D11).
"""

import json
import os

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime

from clinic_network import api, domains, lifecycle, scope, sessions, tenancy
from clinic_network.data import BATCH, batches, child_tables, clinic_doctypes, export, files, log_failure

LOG = "Clinic Purge Log"
RUNNING, DONE, FAILED = "Running", "Done", "Failed"
REASON = "purge of a cancelled clinic after its export window"
# Kept by the purge (decision D5): audit rows are append-only; the seals keep the chain verifiable.
KEPT = ("Clinic Audit Log",)
# Created for each user by Frappe and deleted by User.on_trash into a Deleted Document copy
USER_SATELLITES = ("Notification Settings", "Custom Sidebar", "Dock")
# Framework rows that name a record through a Data field rather than a Dynamic Link
DATA_REFERENCES = (
	("Access Log", "export_from", "reference_document"),
	("Email Queue", "reference_doctype", "reference_name"),
	("Error Log", "reference_doctype", "reference_name"),
	("Milestone", "reference_type", "reference_name"),
	("Notification Log", "document_type", "document_name"),
	("Version", "ref_doctype", "docname"),
	("Webhook Request Log", "reference_doctype", "reference_document"),
)
# A deleted user's own framework rows that User.on_trash leaves behind
USER_ROWS = (
	("Activity Log", "user"),
	("Access Log", "user"),
	("Notification Log", "for_user"),
	("Route History", "user"),
)
# Tables keyed by (doctype, name) that delete_doc clears and frappe.db.delete doesn't
FRAMEWORK_TABLES = ("__global_search", "__Auth")
# Users handled per commit: each deletion is ~40 writes, and Frappe caps a transaction's writes.
USER_BATCH = 100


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
		log_failure(f"Clinic purge failed: {company}", error, LOG, log)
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


def purged_doctypes() -> list[str]:
	return [dt for dt in clinic_doctypes() if dt not in KEPT]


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
		export.fail_pending(self.company)  # no export of the clinic is built or retried from now on
		self._users()
		for doctype in purged_doctypes():
			self._doctype(doctype)
		self._company_rows_of_shared_records()
		self._deleted_documents()
		self._delete("User Permission", {"allow": "Company", "for_value": self.company})
		export.remove_folder(self.company)
		self._addresses()
		# The signup that made the clinic stays the platform's record, with the address it holds
		# (decision D11); only the IP its request came from goes. Written directly: a save would copy
		# the old value into a Version.
		frappe.db.set_value(domains.SIGNUP, {"company": self.company}, "request_ip", None)
		# Last: without its key, whatever encrypted value survived in this database can't be read.
		# Backups still hold the wrapped key and the ciphertext until their retention ends.
		frappe.db.set_value("Clinic Account", self.company, "wrapped_data_key", None)
		tenancy.local_cache("clinic_data_keys").pop(self.company, None)
		frappe.clear_document_cache("Clinic Account", self.company)
		total = sum(self.deleted.values())
		lifecycle.mark_purged(
			self.company,
			_("Purged: {0} records, {1} files, {2} users").format(total, self.files, self.users),
		)
		kept = frappe.db.count("Clinic Audit Log", {"company": self.company})
		done = {"status": DONE, "finished_on": now_datetime(), "audit_rows_kept": kept}
		frappe.db.set_value(LOG, self.log, {**self._counts(), **done})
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
		deleted, handled = [], 0
		for user in sorted(set(staff) | set(clients)):
			if handled and handled % USER_BATCH == 0:
				self._users_checkpoint(deleted)
				deleted = []
			if user in ("Administrator", "Guest") or not frappe.db.exists("User", user):
				continue  # deleted by an earlier, interrupted run
			if tenancy.user_clinics(user) != {self.company}:
				continue  # also belongs elsewhere: only its membership of this clinic goes
			if set(frappe.get_roles(user)) & kept:
				continue
			if frappe.db.exists("Clinic Account", {"primary_contact": user, "name": ["!=", self.company]}):
				continue  # another clinic's account still names the user
			if user == primary:
				# The Clinic Account (kept) links to it: disabled, in no clinic, signed out.
				frappe.db.set_value("User", user, "enabled", 0)
				self._delete("User Permission", {"user": user})
				# in this batch's transaction: Frappe's clear_sessions commits after each session
				sessions.end_sessions([user], reason="Clinic data purged")
				handled += 1
				continue
			# The Contact Frappe made for the user (not stamped with a clinic): User.on_trash only
			# unlinks it, which would keep the person's name and email.
			if own := frappe.get_all(
				"Contact", filters={"user": user, "company": ["is", "not set"]}, pluck="name"
			):
				self._records("Contact", own, company=None)
			# Files attached to the user (its avatar): through _files, which keeps a stored file
			# another row uses; upstream's delete would remove it by name.
			self._attached_files("User", [user])
			# Custom Sidebar and Dock are named by hash: their Deleted Document copies (made by
			# User.on_trash) are found by these names.
			satellites = [
				name
				for dt in USER_SATELLITES
				if dt != "Notification Settings" and frappe.db.table_exists(dt)
				for name in frappe.get_all(dt, filters={"user": user}, pluck="name")
			]
			self._references("User", [user])
			for dt, field in USER_ROWS:
				if frappe.db.table_exists(dt) and frappe.get_meta(dt).has_field(field):
					self._delete(dt, {field: user})
			# force: the platform's own records may still name the user (Clinic Lifecycle Event.user);
			# permanently: no Deleted Document copy of the user.
			with api.cross_clinic(REASON):
				frappe.delete_doc("User", user, ignore_permissions=True, force=True, delete_permanently=True)
			frappe.db.delete("__UserSettings", {"user": user})
			deleted += [user, *satellites]
			self.users += 1
			handled += 1
		self._users_checkpoint(deleted)
		tenancy.clear_membership_cache()

	def _users_checkpoint(self, deleted: list[str]) -> None:
		"""Users done so far: the Deleted Document copies User.on_trash made of their settings go,
		then a commit. A rerun skips users already gone."""
		if deleted:
			self._delete(
				"Deleted Document",
				{"deleted_doctype": ["in", USER_SATELLITES], "deleted_name": ["in", deleted]},
			)
		self._checkpoint()

	# --- addresses of the clinic (decision D10)

	def _addresses(self) -> None:
		"""After this no host resolves to the clinic (`tenancy.clinic_for_host`), and nothing gives
		it a host again: `domains` verifies no claim and accepts no Clinic Domain of an Archived
		clinic, and no Pending claim is left here either.

		After the records, so that a DNS lookup or a hold that fails never keeps the clinic's data
		past its date; before the key and the Purged event, so that a purged clinic has no address.

		- Claims go through their controller: `domains.hold_on_removal` keeps the mail of a domain
		  that no longer verifies on hold, as for any other removal. That hold protects users of
		  every clinic whose mailbox is on the domain; the purge deletes no Clinic Reset Hold.
		- A verified domain of the clinic's own without a claim (verified by hand for an Archived
		  clinic, before `domains.validate_clinic_domain` refused that: `domains.ensure_claim` gives
		  it none) is checked the same way (`domains.hold_unless_verifying`).
		- Its own domains are deleted: free for whoever proves control of them next. The Platform
		  Admins are told, as at a withdrawal: each has an nginx entry and a certificate to remove.
		- A name under the platform domain is kept, unverified: it resolves to nothing, and no new
		  clinic can take the address the purged clinic's clients knew.
		"""
		claimed = set()
		claims = frappe.get_all(
			domains.CLAIM, filters={"company": self.company}, fields=["name", "domain", "status"]
		)
		for claim in claims:
			if claim.status == domains.CLAIM_VERIFIED:
				claimed.add(claim.domain)
			# permanently: no Deleted Document copy of a purged clinic's claim
			with api.cross_clinic(REASON):
				frappe.delete_doc(
					domains.CLAIM, claim.name, ignore_permissions=True, force=True, delete_permanently=True
				)
			self._count(domains.CLAIM, 1)
		addresses = frappe.get_all(
			"Clinic Domain", filters={"company": self.company}, fields=["name", "dns_verified"]
		)
		own = [d for d in addresses if domains.platform_label(d.name) is None]
		for domain in own:
			if domain.dns_verified and domain.name not in claimed:
				domains.hold_unless_verifying(domain.name, self.company)
		if own:
			names = sorted(d.name for d in own)
			self._delete("Clinic Domain", {"company": self.company, "name": ["in", names]})
			told = _("Removed with the purge of {0}: {1}. Remove the nginx entry and certificate of each.")
			domains.notify_platform_admins(
				told.format(self.company, ", ".join(names)), "Company", self.company
			)
		frappe.db.set_value("Clinic Domain", {"company": self.company}, {"dns_verified": 0, "is_primary": 0})
		# direct writes run no hooks: the host map is dropped here, and again when this commits
		tenancy.clear_domain_cache()
		self._checkpoint()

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
		created = dict(
			frappe.qb.get_query(doctype, fields=["name", "creation"], filters={"name": ["in", names]}).run()
		)
		# A name can have been used before by another clinic's record, since deleted (Frappe
		# reverts a naming series when the last record goes): only rows made since this one's.
		self._references(doctype, names, since=created)
		for table in FRAMEWORK_TABLES:
			frappe.db.delete(table, {"doctype": doctype, "name": ["in", names]})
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

	def _references(self, doctype: str, names: list[str], since=None, until=None) -> None:
		"""Framework rows naming these records. `since` ({name: creation}) and `until` limit them
		to the lifetime of this clinic's record: the same name may belong to another clinic's
		record before or after it."""
		for holder, type_field, name_field in self.holders:
			filters = {type_field: doctype, name_field: ["in", names]}
			found = frappe.qb.get_query(holder, fields=["name", name_field, "creation"], filters=filters).run(
				as_dict=True
			)
			found = [
				r["name"]
				for r in found
				# a stored name that matched only through the collation (case, trailing spaces) has
				# no known record creation: kept
				if (not since or (r[name_field] in since and r["creation"] >= since[r[name_field]]))
				and (not until or r["creation"] <= until)
			]
			if not found:
				continue
			for child in sorted({c for _f, c in child_tables(holder)}):
				frappe.db.delete(child, {"parenttype": holder, "parent": ["in", found]})
			self._delete(holder, {"name": ["in", found]})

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
		"""Remove the stored content of these File rows: only a file directly in the files folder,
		and only when no other File row resolves to it (Frappe stores identical content once and
		points every copy at it)."""
		stored = frappe.get_all("File", filters={"name": ["in", names]}, fields=["file_url", "thumbnail_url"])
		paths = {files.stored_path(url) for f in stored for url in (f.file_url, f.thumbnail_url)} - {None}
		batch = set(names)
		usage = files.usage(paths)  # one lookup per batch, not per file
		for path in sorted(paths):
			if any(r["name"] not in batch for r in usage[path]):
				continue
			if os.path.isfile(path):
				os.remove(path)
				self.files += 1

	def _deleted_documents(self) -> None:
		"""Deleted Document copies of the clinic's records (deleted earlier by the clinic), and the
		framework rows (versions, ...) that still point at those records."""
		doctypes = purged_doctypes()
		for chunk in batches("Deleted Document", {"deleted_doctype": ["in", doctypes]}):
			mine = [d for d in chunk if _company_of(d.get("data")) == self.company]
			for d in mine:
				# only rows made while the record lived: its name may be another clinic's now
				name = d["deleted_name"]
				born = _created(d.get("data"))
				self._references(
					d["deleted_doctype"], [name], since={name: born} if born else None, until=d["creation"]
				)
			if mine:
				self._delete("Deleted Document", {"name": ["in", [d["name"] for d in mine]]})
				self._checkpoint()


def _company_of(data: str | None) -> str | None:
	return _field(data, "company")


def _created(data: str | None):
	value = _field(data, "creation")
	return get_datetime(value) if value else None


def _field(data: str | None, field: str):
	try:
		return (json.loads(data or "{}") or {}).get(field)
	except ValueError, AttributeError:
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
