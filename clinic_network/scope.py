"""Scope registry and generic clinic isolation (spec 3.3, 3.4; research R4-R7)."""

import os

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network import tenancy
from clinic_network.classification import (
	CHILD_REFERENCES,
	FRAPPE_CARRIERS,
	MANDATORY_COMPANY,
	REFERENCE_FIELDS,
	SHARED_WHEN_UNSTAMPED,
)
from clinic_network.tenancy import ALL, CLINIC, PLATFORM

PRIVATE_FILES = "/private/files/"

DIRECT, VIA_PARENT, GLOBAL, PLATFORM_SCOPE, FRAMEWORK = (
	"direct",
	"via_parent",
	"global",
	"platform",
	"framework",
)
SCOPES = (DIRECT, VIA_PARENT, GLOBAL, PLATFORM_SCOPE, FRAMEWORK)
# Most restrictive first: used when declarations conflict (the classification test fails on them).
_PRECEDENCE = (PLATFORM_SCOPE, DIRECT, VIA_PARENT, GLOBAL, FRAMEWORK)
WRITE_PTYPES = frozenset({"write", "create", "delete", "submit", "cancel", "amend", "import"})
PROBE_PTYPES = frozenset({"read", "select", "report"})  # all a plain-dict probe is ever answered for
TABLE_FIELDTYPES = ("Table", "Table MultiSelect")


# --- registry --------------------------------------------------------------------------------------


def declarations() -> dict[str, set[str]]:
	"""DocType -> every scope declared for it by the installed apps' `clinic_scope` hooks."""
	declared: dict[str, set[str]] = {}
	for scope, doctypes in (frappe.get_hooks("clinic_scope") or {}).items():
		if scope not in SCOPES:
			frappe.throw(_("Unknown clinic scope {0}").format(scope))
		for doctype in doctypes:
			declared.setdefault(doctype, set()).add(scope)
	return declared


def _explicit() -> dict[str, str]:
	cache = tenancy.local_cache("clinic_scope_explicit")
	if not cache:
		cache.update(
			(dt, next(s for s in _PRECEDENCE if s in scopes)) for dt, scopes in declarations().items()
		)
	return cache


def has_standard_company(meta) -> bool:
	df = meta.get_field("company")
	return bool(df and df.fieldtype == "Link" and df.options == "Company" and not df.get("is_custom_field"))


def app_of(meta) -> str | None:
	return frappe.local.module_app.get(frappe.scrub(meta.module or "")) if meta.module else None


def scope_of(doctype: str) -> str | None:
	"""Resolution order of research R6; None = unclassified."""
	if scope := _explicit().get(doctype):
		return scope
	try:
		meta = frappe.get_meta(doctype)
	except frappe.DoesNotExistError:
		return None
	if meta.istable:
		return VIA_PARENT
	if meta.issingle:
		return GLOBAL
	if has_standard_company(meta):
		return DIRECT
	if not meta.custom and app_of(meta) == "frappe":
		return FRAMEWORK
	return None


def has_company_field(doctype: str) -> bool:
	return frappe.get_meta(doctype).has_field("company")


# --- permission hooks (wildcard) -------------------------------------------------------------------


def _parents_of(child: str) -> list[str]:
	cache = tenancy.local_cache("clinic_child_parents")
	if child not in cache:
		filters = {"options": child, "fieldtype": ["in", TABLE_FIELDTYPES]}
		cache[child] = sorted(
			set(frappe.get_all("DocField", filters={**filters, "parenttype": "DocType"}, pluck="parent"))
			| set(frappe.get_all("Custom Field", filters=filters, pluck="dt"))
		)
	return cache[child]


def _child_condition(child: str, clinic: str) -> str:
	table = f"`tab{child}`"
	open_parents, clauses = [], []
	for parent in _parents_of(child):
		scope = scope_of(parent)
		if scope in (GLOBAL, FRAMEWORK):
			open_parents.append(frappe.db.escape(parent))
		elif scope == DIRECT and has_company_field(parent):
			clauses.append(
				f"({table}.`parenttype` = {frappe.db.escape(parent)} and {table}.`parent` in "
				f"(select `name` from `tab{parent}` where `company` = {frappe.db.escape(clinic)}))"
			)
	if open_parents:
		clauses.append(f"{table}.`parenttype` in ({', '.join(open_parents)})")
	return "(" + " or ".join(clauses) + ")" if clauses else "1=0"


def query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	"""permission_query_conditions["*"]"""
	kind, clinic = tenancy.access(user)
	if kind == ALL or not doctype:
		return ""
	if doctype == "User":
		return _user_condition(user, clinic) if kind == CLINIC else ""
	scope = scope_of(doctype)
	if scope in (GLOBAL, FRAMEWORK):
		return ""
	if scope == PLATFORM_SCOPE:
		return "" if kind == PLATFORM else "1=0"
	if kind != CLINIC or scope is None:
		return "1=0"
	if scope == DIRECT:
		if not has_company_field(doctype):
			return "1=0"
		own = f"`tab{doctype}`.`company` = {frappe.db.escape(clinic)}"
		if doctype in SHARED_WHEN_UNSTAMPED:
			shared = f"ifnull(`tab{doctype}`.`company`, '') = ''"
			if extra := SHARED_WHEN_UNSTAMPED[doctype]:
				shared = f"{shared} and {extra}"
			return f"({own} or ({shared}))"
		return own
	return _child_condition(doctype, clinic)


def _user_condition(user: str | None, clinic: str) -> str:
	"""Clinic members see their own clinic's staff and portal clients, and themselves."""
	me, clinic = frappe.db.escape(user or frappe.session.user), frappe.db.escape(clinic)
	return (
		f"(`tabUser`.`name` = {me} or `tabUser`.`name` in (select `user` from `tabUser Permission` "
		f"where `allow` = 'Company' and `for_value` = {clinic}) or `tabUser`.`name` in "
		f"(select `user_id` from `tabPatient` where `company` = {clinic}))"
	)


def _user_visible(user_doc, user: str | None, clinic: str) -> bool:
	name = user_doc.name
	return name == (user or frappe.session.user) or clinic in tenancy.user_clinics(name)


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission["*"]: can only deny (Frappe semantics)."""
	kind, clinic = tenancy.access(user)
	if kind == ALL:
		return True
	if doc.doctype == "User":
		return kind != CLINIC or _user_visible(doc, user, clinic)
	scope = scope_of(doc.doctype)
	if scope == FRAMEWORK or scope == VIA_PARENT:
		return True  # framework: Frappe defaults; child rows: the parent decides
	if scope == GLOBAL:
		return ptype not in WRITE_PTYPES or kind == PLATFORM
	if scope == PLATFORM_SCOPE:
		return kind == PLATFORM
	if kind != CLINIC or scope is None:
		return False
	if not isinstance(doc, Document):
		return _probe_allowed(doc, ptype, clinic)
	company = doc.get("company")
	if company == clinic:
		return True
	if company:
		return False
	# a new record without a company yet is stamped with the user's clinic before insert;
	# platform-owned carriers (SHARED_WHEN_UNSTAMPED) are shared and read-only
	return doc.is_new() or (_shared_unstamped(doc) and ptype not in WRITE_PTYPES)


def _probe_allowed(probe, ptype, clinic: str) -> bool:
	"""Frappe asks whether a user may read a kind of comment on a record with a plain-dict probe
	(`get_document_comments`, behind the desk's form load and the document-follow digest). It isn't
	a saved record. Frappe then reads the comment rows with `frappe.get_all`, which nothing filters
	by company, so this answer is the only clinic check: yes only for reading, only for a Comment
	probe that names no other clinic, and only on a clinic record of this clinic. Comments on shared
	records are filtered row by row in `desk_load` instead."""
	if probe.get("doctype") != "Comment" or (ptype or "read") not in PROBE_PTYPES:
		return False
	if probe.get("company") not in (None, "", clinic):
		return False
	reference = probe.get("reference_doctype")
	if not isinstance(reference, str) or scope_of(reference) != DIRECT:
		return False
	return company_of(reference, probe.get("reference_name")) == clinic


def _shared_unstamped(doc) -> bool:
	if doc.doctype not in SHARED_WHEN_UNSTAMPED:
		return False
	return doc.doctype != "File" or not doc.get("attached_to_doctype")


# --- stamping, consistency, immutability (doc_events "*") ----------------------------------------


def company_of(doctype: str | None, name: str | None) -> str | None:
	if not doctype or not name or scope_of(doctype) != DIRECT or not has_company_field(doctype):
		return None
	return frappe.db.get_value(doctype, name, "company")


def _references(doc):
	"""(doctype, name) pairs the record points to: Links, Dynamic Links, declared references, and
	Links in its child rows."""
	meta = frappe.get_meta(doc.doctype)
	for df in meta.get_link_fields():
		yield df.options, doc.get(df.fieldname)
	for df in meta.get_dynamic_link_fields():
		yield doc.get(df.options), doc.get(df.fieldname)
	if pair := REFERENCE_FIELDS.get(doc.doctype):
		yield doc.get(pair[0]), doc.get(pair[1])
	if child := CHILD_REFERENCES.get(doc.doctype):
		for row in doc.get(child[0]) or []:
			yield row.get(child[1]), row.get(child[2])
	for df in meta.get_table_fields():
		for row in doc.get(df.fieldname) or []:
			for cdf in frappe.get_meta(df.options).get_link_fields():
				yield cdf.options, row.get(cdf.fieldname)


def referenced_companies(doc) -> set[str]:
	companies = set()
	for doctype, name in _references(doc):
		if doctype == "Company":
			continue
		if company := company_of(doctype, name):
			companies.add(company)
	return companies


def _default_company() -> str | None:
	return frappe.defaults.get_user_default("Company") or frappe.db.get_single_value(
		"Global Defaults", "default_company"
	)


def stamp_company(doc, method=None):
	"""before_insert: research R7."""
	if scope_of(doc.doctype) != DIRECT or not has_company_field(doc.doctype) or doc.get("company"):
		return
	inferred = referenced_companies(doc)
	if len(inferred) == 1:
		doc.company = next(iter(inferred))
		return
	if company := tenancy.current_clinic():
		doc.company = company
		return
	if tenancy.access()[0] == ALL and doc.doctype not in FRAPPE_CARRIERS:
		doc.company = _default_company()  # system contexts: keep single-company behaviour


def validate_clinic(doc, method=None):
	"""validate: a clinic record can't change clinic, must be the actor's clinic, and links stay
	inside it. Records of Companies that aren't clinics keep upstream behaviour."""
	if scope_of(doc.doctype) != DIRECT or not has_company_field(doc.doctype):
		return
	clinics = tenancy.clinic_companies()
	if not clinics:
		return  # a site that hosts no clinics
	before = None if doc.is_new() else doc.get_doc_before_save()
	moved_from = before.get("company") if before else None
	if moved_from and moved_from != doc.get("company") and {moved_from, doc.get("company")} & clinics:
		frappe.throw(_("A record can't move to another clinic."), frappe.PermissionError)
	if frappe.flags.get("cross_clinic"):
		return
	if doc.doctype in MANDATORY_COMPANY and not doc.get("company"):
		frappe.throw(_("{0} must belong to a clinic.").format(_(doc.doctype)), frappe.MandatoryError)
	kind, clinic = tenancy.access()
	if kind == CLINIC and doc.get("company") and doc.company != clinic:
		frappe.throw(_("This record belongs to another clinic."), frappe.PermissionError)
	if doc.get("company"):
		others = referenced_companies(doc) - {doc.company}
		if others and (others | {doc.company}) & clinics:
			frappe.throw(_("A record can't link to another clinic's records."), frappe.PermissionError)


def validate_share(doc, method=None):
	"""DocShare: a clinic record can be shared only with users of that clinic (research R5)."""
	company = company_of(doc.share_doctype, doc.share_name)
	if company not in tenancy.clinic_companies() or frappe.flags.get("cross_clinic"):
		return
	if doc.get("everyone"):
		frappe.throw(_("Clinic records can't be shared with everyone."), frappe.PermissionError)
	if doc.user and tenancy.user_clinics(doc.user) != {company}:
		frappe.throw(_("Clinic records can be shared only within the clinic."), frappe.PermissionError)


class ClinicFileMixin:
	"""Files attached to clinic records are never public. A mixin, not a doc_event, because File's
	own before_insert writes the content to the public or private folder first."""

	def _keep_private(self):
		# On a clinic site, a file on any clinic-owned DocType is private, including uploads made
		# before their record exists (its clinic isn't known yet).
		if tenancy.clinic_companies() and scope_of(self.attached_to_doctype or "") == DIRECT:
			self.is_private = 1

	def before_insert(self):
		self._keep_private()
		super().before_insert()

	def validate(self):
		self._keep_private()  # unticking Private would move the file to the public /files folder
		if tenancy.clinic_companies():
			self._refuse_a_move_to_a_twin()
		super().validate()
		if tenancy.clinic_companies():
			self._refuse_url_twin()

	def validate_private_file_access(self):
		"""Upstream lets a new row name an existing private `file_url` if the caller owns or may read
		any row the database finds for it. The database compares without case, accents or trailing
		spaces and the disk doesn't, so a clinic member's own `Scan.pdf` let them attach another
		clinic's `scan.pdf` and then download it (PR #48 review H1). On a site that hosts clinics,
		a URL the database confuses with another row's is refused, and only rows with exactly this
		`file_url` count; upstream's own check runs after (it can only refuse more)."""
		if tenancy.clinic_companies() and (self.file_url or "").startswith(PRIVATE_FILES):
			self._check_exact_private_file_access()
		return super().validate_private_file_access()

	def _check_exact_private_file_access(self):
		refused = _("You do not have permission to access this file")
		if private_twins(self.file_url):
			# the same answer as for another clinic's file: says nothing about what is stored
			frappe.throw(refused, frappe.PermissionError)
		filters = {"file_url": self.file_url, "is_private": 1}
		if not self.is_new():
			filters["name"] = ["!=", self.name]
		rows = [
			r
			for r in frappe.get_all("File", filters=filters, fields=["name", "owner", "file_url"])
			if r.file_url == self.file_url
		]
		user = frappe.session.user
		if not rows or user == "Administrator":
			return
		for row in rows:
			if user == row.owner or frappe.has_permission(
				"File", "read", frappe.get_doc("File", row.name), user=user
			):
				return
		frappe.throw(refused, frappe.PermissionError)

	def _refuse_a_move_to_a_twin(self):
		"""Upstream's private/public move (`handle_is_private_changed`) gives the row
		`<the other folder><its file name>` after checking only the case-sensitive disk, so a public
		`/files/Scan.png` made private became a twin of another clinic's `/private/files/scan.png`
		(post-merge review of PR #48, M1). Refused here, before the file moves."""
		if self.is_new() or self.is_folder or not self.is_private or not self.has_value_changed("is_private"):
			return
		if (self.file_url or "").startswith(("http://", "https://")):
			return
		if private_twins(PRIVATE_FILES + (self.file_url or "").rsplit("/", 1)[-1]):
			frappe.throw(_twin_refusal(), frappe.ValidationError)

	def _refuse_url_twin(self):
		"""Whatever wrote the file (this app's rename covers `save_file_on_filesystem`; a site's
		`write_file` hook bypasses it), a row never keeps a `file_url` the database confuses with
		another row's. Upstream's rollback removes a refused upload's file and undoes a move."""
		if self.is_folder or not self.file_url:
			return
		if self.has_value_changed("file_url") and private_twins(self.file_url):
			frappe.throw(_twin_refusal(), frappe.ValidationError)

	def on_trash(self):
		super().on_trash()
		if not self.is_folder and tenancy.clinic_companies():
			frappe.db.after_commit.add(self._delete_unnamed_private_file)

	def _delete_unnamed_private_file(self):
		"""Upstream keeps a deleted row's file while any row has the same content, under any URL (a
		public copy, say). No row names it then, but a row whose URL the database confuses with its
		own would let the PDF engines read it (review of PR #60, finding 3). After upstream's delete,
		on the commit: the private file goes unless a row still names it exactly. `file_url` is read
		now: the file guard's `on_trash` clears a URL that wasn't this row's own file."""
		url = self.file_url or ""
		if not url.startswith(PRIVATE_FILES):
			return
		if url in frappe.get_all("File", filters={"file_url": url}, pluck="file_url"):
			return
		folder = os.path.realpath(frappe.get_site_path("private", "files"))
		path = os.path.realpath(os.path.join(folder, url[len(PRIVATE_FILES) :]))
		if os.path.dirname(path) == folder and os.path.isfile(path):
			os.remove(path)

	def save_file_on_filesystem(self):
		if tenancy.clinic_companies():
			self._avoid_url_twins()
		return super().save_file_on_filesystem()

	def _avoid_url_twins(self):
		"""A new private file never gets a `file_url` the database finds equal to another row's but that isn't
		identical (`Scan.pdf` beside `scan.pdf`): Frappe's lookups by URL (downloads, attach by URL,
		the Chrome and PlutoPrint PDF engines) would take one for the other (PR #48 review H2, M1).
		The name gets a random suffix, as upstream's does for a name already on disk."""
		from frappe.core.doctype.file.utils import get_safe_file_name

		if not self.is_private:
			return  # a public file is served from the disk by the web server, not looked up
		for _attempt in range(10):
			if not private_twins(PRIVATE_FILES + get_safe_file_name(self.file_name)):
				return
			base, ext = os.path.splitext(self.file_name)
			self.file_name = f"{base}-{frappe.generate_hash(length=6)}{ext}"
		frappe.throw(_("Couldn't find a free name for this file. Rename it and try again."))


def _twin_refusal() -> str:
	return _(
		"Another file's name differs from this one only in case, accents or spaces. Rename it and try again."
	)


def private_twins(file_url: str) -> list[str]:
	"""`url_twins` for a private URL: only private files are found by the database's comparison and
	read from disk (a public one is served by the web server). None for any other URL (review of
	PR #60, finding 2)."""
	return url_twins(file_url) if file_url.startswith(PRIVATE_FILES) else []


def url_twins(file_url: str) -> list[str]:
	"""Stored `file_url`s the database finds equal to this one that aren't identical to it."""
	return [
		u for u in frappe.get_all("File", filters={"file_url": file_url}, pluck="file_url") if u != file_url
	]
