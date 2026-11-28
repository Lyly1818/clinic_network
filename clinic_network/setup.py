"""Install and migrate: Platform roles and the `company` Custom Fields (research R8)."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from clinic_network import scope, tenancy
from clinic_network.classification import CHILD_REFERENCES, FRAPPE_CARRIERS, REFERENCE_FIELDS
from clinic_network.tenancy import CLINIC_ROLES, PLATFORM_ROLES

MODULE = "Clinic Network"


def after_install():
	sync()
	backfill_company()  # install marks patches as applied without running them


def after_migrate():
	sync()


def sync():
	ensure_roles()
	create_custom_fields(company_fields(), update=True)
	tenancy.clear_local_cache("clinic_scope_explicit")


def ensure_roles():
	for role in sorted(PLATFORM_ROLES | CLINIC_ROLES):
		if frappe.db.exists("Role", role):
			continue
		doc = frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1})
		doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def company_field(doctype: str) -> dict:
	return {
		"fieldname": "company",
		"label": "Clinic",
		"fieldtype": "Link",
		"options": "Company",
		# Required only on sites that host clinics: enforced in scope.validate_clinic (MANDATORY_COMPANY)
		"reqd": 0,
		"set_only_once": 1,
		"search_index": 1,
		"in_standard_filter": 1,
		"module": MODULE,
	}


def company_fields() -> dict[str, list[dict]]:
	"""A `company` field for every installed DocType declared `direct` that lacks a standard one."""
	fields = {}
	for doctype, scopes in scope.declarations().items():
		if scope.DIRECT not in scopes or not frappe.db.exists("DocType", doctype):
			continue
		if scope.has_standard_company(frappe.get_meta(doctype)):
			continue
		fields[doctype] = [company_field(doctype)]
	return fields


def backfill_company():
	"""Give existing records a clinic (see patches/v1_0/backfill_clinic_company.py). Spans clinics by
	nature, so it runs inside a logged cross_clinic block."""
	from clinic_network import api

	only = frappe.get_all("Company", pluck="name")
	only_company = only[0] if len(only) == 1 else None
	unassigned = {}
	with api.cross_clinic("clinic_network install/migrate: backfill company on existing records"):
		for doctype in company_fields():
			if doctype in FRAPPE_CARRIERS:
				_backfill_carrier(doctype)
				continue
			for name in frappe.get_all(doctype, filters={"company": ["is", "not set"]}, pluck="name"):
				inferred = scope.referenced_companies(frappe.get_doc(doctype, name))
				company = next(iter(inferred)) if len(inferred) == 1 else only_company
				if company:
					frappe.db.set_value(doctype, name, "company", company, update_modified=False)
				else:
					unassigned[doctype] = unassigned.get(doctype, 0) + 1
	if unassigned:
		frappe.log_error(
			title="clinic_network: records without a clinic",
			message="\n".join(f"{dt}: {n}" for dt, n in sorted(unassigned.items())),
		)


def _backfill_carrier(doctype: str) -> None:
	"""Copy the company of the record a carrier references, set-based (carriers can be large)."""
	meta = frappe.get_meta(doctype)
	pairs = [(df.options, df.fieldname) for df in meta.get_dynamic_link_fields()]
	if pair := REFERENCE_FIELDS.get(doctype):
		pairs.append(pair)
	for dt_field, name_field in pairs:
		referenced = frappe.get_all(
			doctype, filters={"company": ["is", "not set"]}, pluck=dt_field, distinct=True
		)
		for ref in referenced:
			if not ref or scope.scope_of(ref) != scope.DIRECT or not scope.has_company_field(ref):
				continue
			# Only called from backfill_company, inside its cross_clinic block. Table and column names
			# come from DocType metadata, never from input; the value is a bound parameter.
			frappe.db.sql(  # nosemgrep: clinic-raw-sql-outside-cross-clinic, frappe-sql-format-injection
				f"""update `tab{doctype}` c join `tab{ref}` r on r.`name` = c.`{name_field}`
				set c.`company` = r.`company`
				where c.`{dt_field}` = %s and ifnull(c.`company`, '') = ''""",
				ref,
			)
	if doctype in CHILD_REFERENCES:
		for name in frappe.get_all(doctype, filters={"company": ["is", "not set"]}, pluck="name"):
			inferred = scope.referenced_companies(frappe.get_doc(doctype, name))
			if len(inferred) == 1:
				frappe.db.set_value(doctype, name, "company", next(iter(inferred)), update_modified=False)
