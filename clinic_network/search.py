"""Upstream search queries that bypass permissions, made clinic-safe (research R5).

Three ways reach an upstream query: as the DocType's `standard_queries` entry, named in a
search request (`search_link(..., query=<path>)`), or called directly as an API method. The
first is covered by registering the wrapper as the last `standard_queries` entry (clinic_network
installs after the upstream apps), the second by rewriting the `query` argument in the
per-request auth hook and again in wrappers of search_link / search_widget (an interface that
dispatches after the auth hook, such as MCP, still goes through override_whitelisted_methods),
the third by `override_whitelisted_methods`. All three map through REPLACEMENTS.
"""

import frappe

from clinic_network import tenancy

PRACTITIONER_LIST = (
	"healthcare.healthcare.doctype.healthcare_practitioner.healthcare_practitioner.get_practitioner_list"
)
LEAVE_FROM = "healthcare.healthcare.doctype.inpatient_record.inpatient_record.get_leave_from"

# Upstream DocTypes whose standard query skips permissions (Marley v16.9.0). The upstream-contract
# test fails when an upstream app adds a standard query for a clinic DocType not listed here.
WRAPPED = {"Healthcare Practitioner": PRACTITIONER_LIST}

# upstream whitelisted path -> clinic-safe replacement
REPLACEMENTS = {
	PRACTITIONER_LIST: "clinic_network.search.same_clinic_search",
	# Upstream builds SQL with str.format from filters["docname"] (SQL injection); report upstream.
	LEAVE_FROM: "clinic_network.search.get_leave_from",
}

SEARCH_ARGUMENTS = ("query",)


def replace_unsafe_query(form_dict) -> None:
	"""Auth hook helper: point a search request that names an unsafe upstream query at its
	replacement."""
	for key in SEARCH_ARGUMENTS:
		if (query := form_dict.get(key)) in REPLACEMENTS:
			form_dict[key] = REPLACEMENTS[query]


@frappe.whitelist()
def search_link(**kwargs):
	"""frappe.desk.search.search_link with an unsafe `query` replaced (override_whitelisted_methods)."""
	from frappe.desk.search import search_link as upstream

	replace_unsafe_query(kwargs)
	return upstream(**frappe.get_newargs(upstream, kwargs))


@frappe.whitelist()
def search_widget(**kwargs):
	"""frappe.desk.search.search_widget with an unsafe `query` replaced (override_whitelisted_methods)."""
	from frappe.desk.search import search_widget as upstream

	replace_unsafe_query(kwargs)
	return upstream(**frappe.get_newargs(upstream, kwargs))


def _row_name(row):
	if isinstance(row, dict):
		return row.get("name") or row.get("value")
	return row[0]


@frappe.whitelist()
def same_clinic_search(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None = None,
	**kwargs,
):
	"""Run the upstream query, then keep only rows the user may read."""
	upstream = WRAPPED.get(doctype)
	if not upstream:
		frappe.throw(frappe._("No clinic search for {0}.").format(doctype), frappe.PermissionError)
	rows = frappe.get_attr(upstream)(doctype, txt, searchfield, start, page_len, filters)
	if tenancy.access()[0] == tenancy.ALL or not rows:
		return rows
	names = [_row_name(r) for r in rows]
	readable = set(frappe.get_list(doctype, filters={"name": ["in", names]}, pluck="name"))
	return [r for r in rows if _row_name(r) in readable]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_leave_from(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None = None
):
	"""Same result as Marley's get_leave_from, parameterised and permission-checked."""
	if isinstance(filters, str):
		filters = frappe.parse_json(filters)
	docname = (filters or {}).get("docname")
	if not isinstance(docname, str) or not frappe.db.exists("Inpatient Record", docname):
		return []
	if not frappe.has_permission("Inpatient Record", "read", docname):
		return []
	occupancy = frappe.qb.DocType("Inpatient Occupancy")
	return (
		frappe.qb.from_(occupancy)
		.select(occupancy.service_unit)
		.where(occupancy.parent == docname)
		.where(occupancy.parentfield == "inpatient_occupancies")
		.where(occupancy.left != 1)
	).run()
