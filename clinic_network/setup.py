"""Install and migrate: Platform roles and the `company` Custom Fields (research R8)."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from clinic_network import scope, tenancy
from clinic_network.classification import MANDATORY_COMPANY
from clinic_network.tenancy import PLATFORM_ROLES

MODULE = "Clinic Network"


def after_install():
	sync()


def after_migrate():
	sync()


def sync():
	ensure_roles()
	create_custom_fields(company_fields(), update=True)
	tenancy.clear_local_cache("clinic_scope_explicit")


def ensure_roles():
	for role in sorted(PLATFORM_ROLES):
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
		"reqd": 1 if doctype in MANDATORY_COMPANY else 0,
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
