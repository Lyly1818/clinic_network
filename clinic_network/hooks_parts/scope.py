"""Scope registry declarations and generic clinic isolation hooks (spec 3.3, 3.4)."""

from clinic_network.classification import clinic_scope

permission_query_conditions = {"*": "clinic_network.scope.query_conditions"}
has_permission = {"*": "clinic_network.scope.has_permission"}

doc_events = {
	"*": {
		"before_insert": "clinic_network.scope.stamp_company",
		"validate": "clinic_network.scope.validate_clinic",
	},
	"DocShare": {"validate": "clinic_network.scope.validate_share"},
}

extend_doctype_class = {"File": "clinic_network.scope.ClinicFileMixin"}

# Upstream search queries that skip permissions or build unsafe SQL (clinic_network.search).
standard_queries = {"Healthcare Practitioner": "clinic_network.search.same_clinic_search"}
override_whitelisted_methods = {
	"healthcare.healthcare.doctype.healthcare_practitioner.healthcare_practitioner.get_practitioner_list": (
		"clinic_network.search.same_clinic_search"
	),
	"healthcare.healthcare.doctype.inpatient_record.inpatient_record.get_leave_from": (
		"clinic_network.search.get_leave_from"
	),
	# the same replacement for a search request that reaches them after the auth hook (MCP)
	"frappe.desk.search.search_link": "clinic_network.search.search_link",
	"frappe.desk.search.search_widget": "clinic_network.search.search_widget",
}
