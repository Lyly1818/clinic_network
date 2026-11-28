"""Scope registry and generic clinic isolation (spec 3.3, 3.4; research R4-R7)."""

import frappe
from frappe import _

from clinic_network import tenancy
from clinic_network.classification import CHILD_REFERENCES, FRAPPE_CARRIERS, REFERENCE_FIELDS
from clinic_network.tenancy import ALL, CLINIC, PLATFORM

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
		return f"`tab{doctype}`.`company` = {frappe.db.escape(clinic)}"
	return _child_condition(doctype, clinic)


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission["*"]: can only deny (Frappe semantics)."""
	kind, clinic = tenancy.access(user)
	if kind == ALL:
		return True
	scope = scope_of(doc.doctype)
	if scope == FRAMEWORK or scope == VIA_PARENT:
		return True  # framework: Frappe defaults; child rows: the parent decides
	if scope == GLOBAL:
		return ptype not in WRITE_PTYPES or kind == PLATFORM
	if scope == PLATFORM_SCOPE:
		return kind == PLATFORM
	if kind != CLINIC or scope is None:
		return False
	company = doc.get("company")
	# a new record without a company yet is stamped with the user's clinic before insert
	return company == clinic or (not company and doc.is_new())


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
	"""validate: the company can't change, must be the actor's clinic, and links stay inside it."""
	if scope_of(doc.doctype) != DIRECT or not has_company_field(doc.doctype):
		return
	if frappe.flags.get("cross_clinic"):
		return
	before = None if doc.is_new() else doc.get_doc_before_save()
	if before and before.get("company") and before.get("company") != doc.get("company"):
		frappe.throw(_("A record can't move to another clinic."), frappe.PermissionError)
	kind, clinic = tenancy.access()
	if kind == CLINIC and doc.get("company") and doc.company != clinic:
		frappe.throw(_("This record belongs to another clinic."), frappe.PermissionError)
	if doc.get("company"):
		others = referenced_companies(doc) - {doc.company}
		if others:
			frappe.throw(_("A record can't link to another clinic's records."), frappe.PermissionError)


def validate_share(doc, method=None):
	"""DocShare: a clinic record can be shared only with users of that clinic (research R5)."""
	company = company_of(doc.share_doctype, doc.share_name)
	if not company or frappe.flags.get("cross_clinic"):
		return
	if doc.get("everyone"):
		frappe.throw(_("Clinic records can't be shared with everyone."), frappe.PermissionError)
	if doc.user and tenancy.user_clinics(doc.user) != {company}:
		frappe.throw(_("Clinic records can be shared only within the clinic."), frappe.PermissionError)


class ClinicFileMixin:
	"""Files attached to clinic records are never public. A mixin, not a doc_event, because File's
	own before_insert writes the content to the public or private folder first."""

	def before_insert(self):
		if self.attached_to_doctype and scope_of(self.attached_to_doctype) == DIRECT:
			self.is_private = 1
		super().before_insert()
