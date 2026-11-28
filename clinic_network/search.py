"""Clinic-filtered link search for DocTypes whose upstream search query skips permissions.

Frappe uses the last `standard_queries` entry for a DocType, and clinic_network installs after the
upstream apps, so registering this wrapper puts it in front of the upstream query: the upstream
query runs unchanged and its rows are cut down to records the user may read.
"""

import frappe

from clinic_network import tenancy

# Upstream DocTypes with their own search query (Marley v16.9.0). The upstream-contract test fails
# when an upstream app adds a standard query for a clinic DocType that isn't listed here.
WRAPPED = ["Healthcare Practitioner"]


def _upstream_query(doctype: str) -> str:
	queries = [q for q in frappe.get_hooks("standard_queries").get(doctype, []) if not q.startswith(__name__)]
	return queries[-1]


def _row_name(row):
	if isinstance(row, dict):
		return row.get("name") or row.get("value")
	return row[0]


@frappe.whitelist()
def same_clinic_search(doctype, txt, searchfield, start, page_len, filters=None, **kwargs):
	rows = frappe.call(
		_upstream_query(doctype),
		doctype=doctype,
		txt=txt,
		searchfield=searchfield,
		start=start,
		page_len=page_len,
		filters=filters,
		**kwargs,
	)
	if tenancy.access()[0] == tenancy.ALL or not rows:
		return rows
	names = [_row_name(r) for r in rows]
	readable = set(frappe.get_list(doctype, filters={"name": ["in", names]}, pluck="name"))
	return [r for r in rows if _row_name(r) in readable]
