"""Clinic resolution, membership checks and their guards (spec 3.2)."""

before_request = ["clinic_network.tenancy.resolve_clinic"]
on_login = ["clinic_network.tenancy.check_login"]
auth_hooks = ["clinic_network.tenancy.check_request"]

_MEMBERSHIP_CHANGED = {
	"after_insert": "clinic_network.tenancy.clear_membership_cache",
	"on_update": "clinic_network.tenancy.clear_membership_cache",
	"on_trash": "clinic_network.tenancy.clear_membership_cache",
}

doc_events = {
	# Frappe Flow's records: only unrestricted users, on every route (tenancy.refuse_agent_records)
	"*": {
		"before_insert": "clinic_network.tenancy.refuse_agent_records",
		"validate": "clinic_network.tenancy.refuse_agent_records",
	},
	"Clinic Domain": {
		"on_update": "clinic_network.tenancy.clear_domain_cache",
		"on_trash": "clinic_network.tenancy.clear_domain_cache",
	},
	"User Permission": {
		"validate": "clinic_network.tenancy.validate_user_permission",
		**_MEMBERSHIP_CHANGED,
	},
	"Patient": {"validate": "clinic_network.tenancy.validate_patient_portal_user", **_MEMBERSHIP_CHANGED},
	"Company": {"before_rename": "clinic_network.tenancy.refuse_clinic_company_rename"},
	"Clinic Account": dict(_MEMBERSHIP_CHANGED),
	"User": {
		"validate": "clinic_network.tenancy.validate_user_roles",
		"before_rename": "clinic_network.tenancy.refuse_member_merge",
	},
}
