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

# Upstream search queries that skip permissions, wrapped (clinic_network.search.WRAPPED).
standard_queries = {"Healthcare Practitioner": "clinic_network.search.same_clinic_search"}
