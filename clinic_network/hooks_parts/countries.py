"""Country profiles and the clinic's Information Officer (specs/037-za-country)."""

clinic_scope = {"platform": ["Clinic Country Profile"]}  # its child table is via_parent

doc_events = {
	"Clinic Account": {
		"validate": "clinic_network.countries.validate_account",
		"after_insert": "clinic_network.countries.on_account_created",
	},
}

after_install = "clinic_network.countries.ensure_profiles"
after_migrate = "clinic_network.countries.ensure_profiles"
