"""Link-to-User values written by clinic members stay inside their clinic (spec 3.4; specs/012)."""

# A permission hook is the only generic hook Frappe runs before its link validation.
has_permission = {"*": "clinic_network.user_links.has_permission"}

# These save with ignore_permissions, which skips the hook above: check the users they name first.
override_whitelisted_methods = {
	"frappe.desk.form.assign_to.add": "clinic_network.user_links.assign_to_add",
	"frappe.desk.form.assign_to.add_multiple": "clinic_network.user_links.assign_to_add_multiple",
	"frappe.share.add": "clinic_network.user_links.share_add",
	"frappe.share.set_permission": "clinic_network.user_links.share_set_permission",
}
