"""Set-password links and updates for clinic members (spec 3.2; specs/012-user-link-fixes)."""

extend_doctype_class = {"User": "clinic_network.passwords.ClinicUserMixin"}

# Refuses a reset key on a host its user can't sign in on, then calls upstream unchanged.
override_whitelisted_methods = {
	"frappe.core.doctype.user.user.update_password": "clinic_network.passwords.update_password",
}
