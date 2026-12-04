"""Link-to-User values written by clinic members stay inside their clinic (spec 3.4; specs/012)."""

# A permission hook is the only generic hook Frappe runs before its link validation. It covers
# Patient.user_id too, a "Read Only" field naming a User (post-merge review of PR #47 H1; specs/039).
has_permission = {"*": "clinic_network.user_links.has_permission"}

# These save with ignore_permissions, which skips the hook above: check the users they name first.
override_whitelisted_methods = {
	"frappe.desk.form.assign_to.add": "clinic_network.user_links.assign_to_add",
	"frappe.desk.form.assign_to.add_multiple": "clinic_network.user_links.assign_to_add_multiple",
	"frappe.share.add": "clinic_network.user_links.share_add",
	"frappe.share.set_permission": "clinic_network.user_links.share_set_permission",
	# every System User of every clinic, site-wide (review M5; specs/027)
	"frappe.desk.search.get_names_for_mentions": "clinic_network.user_links.get_names_for_mentions",
	# any account's full name for an email (PR #47 review M2; specs/027)
	"frappe.email.get_recipient_avatars": "clinic_network.user_links.get_recipient_avatars",
	"frappe.desk.form.load.get_user_info_for_viewers": "clinic_network.user_links.get_user_info_for_viewers",
}

# Marley's "Invite as User" named the account an email or mobile belongs to (review H2; specs/027).
extend_doctype_class = {"Patient": "clinic_network.user_links.ClinicPatientMixin"}

# Contact.validate links any User with the contact's email (review M6; specs/027).
# Frappe's create_contact copies a User's details into another clinic's Contact (PR #47 review H1).
doc_events = {
	"Contact": {
		"validate": [
			"clinic_network.user_links.clear_foreign_contact_user",
			"clinic_network.user_links.keep_foreign_user_details_out",
		]
	},
	# A unique mobile number or username answered "does any account hold this?" (post-merge review M2).
	"User": {"before_validate": "clinic_network.user_links.refuse_unique_profile_values"},
	# Another clinic's Contact with an email's address made the Communication refuse (post-merge
	# review M3). A DocType hook runs before the "*" ones, so before scope.validate_clinic.
	"Communication": {"validate": "clinic_network.user_links.drop_other_clinics_contacts"},
}
