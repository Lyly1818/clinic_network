"""Patients are portal-only (specs/049-patient-portal-only; decided by a person 2026-12-06).

Marley's Healthcare domain creates the Patient role with Role's default desk access, so Frappe made
every patient login a System User (`User.set_system_user`). As ERPNext does for Customer and Supplier
(`erpnext.setup.install.update_roles`), the role gets `desk_access` 0, and the logins it made System
Users are re-typed the way Frappe types them: a login whose roles all lack desk access becomes a
Website User. Saving the new type signs it out everywhere (Frappe's `User.on_update`).

A login that also holds a desk role (staff who are also someone's patient) is left alone and listed
in the Error Log for a person.
"""

import frappe

ROLE = "Patient"
STAFF_LOG_TITLE = "Patient role: staff kept as System Users"


def make_patient_role_portal_only() -> None:
	"""after_install and patch `v2_0.patient_role_portal_only`. Safe to run again."""
	if not frappe.db.exists("Role", ROLE):
		return
	frappe.db.set_value("Role", ROLE, "desk_access", 0)
	staff = []
	for name in _system_users_with_the_role():
		user = frappe.get_doc("User", name)
		user.set_system_user()
		if user.user_type == "Website User":
			user.save()
		elif name != "Administrator":
			staff.append(name)
	if staff:
		frappe.log_error(
			title=STAFF_LOG_TITLE,
			message=(
				"These logins hold the Patient role and a role with desk access, so they stay System "
				"Users with a desk login. Decide for each whether it should keep the Patient role:\n"
				+ "\n".join(sorted(staff))
			),
		)


def _system_users_with_the_role() -> list[str]:
	"""Users of the standard System User type holding the role. A custom User Type isn't set from
	roles (`set_system_user`), so it is left as it is."""
	holders = frappe.get_all("Has Role", filters={"role": ROLE, "parenttype": "User"}, pluck="parent")
	if not holders:
		return []
	return frappe.get_all(
		"User", filters={"name": ["in", sorted(set(holders))], "user_type": "System User"}, pluck="name"
	)
