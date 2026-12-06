"""Patients are portal-only (specs/049-patient-portal-only; decided by a person 2026-12-06).

Marley's Healthcare domain creates the Patient role with Role's default desk access, so Frappe made
every patient login a System User (`User.set_system_user`). As ERPNext does for Customer and Supplier
(`erpnext.setup.install.update_roles`), the role gets `desk_access` 0, and the logins it made System
Users are re-typed the way Frappe types them: a login whose roles all lack desk access becomes a
Website User, and is signed out everywhere.

The type is written directly, not by saving each User (review of #82, L2): a save runs every User
hook, and some upstream ones (Contact sync, queued or run at once when the queue is down) behave
differently for Administrator, who runs a patch. Only the type changes.

A login that also holds a desk role (staff who are also someone's patient) is left alone. One Error
Log says how many there are and how to list them, naming nobody (review L4).

Safe to run again: a second run finds nobody to move.
"""

import frappe
from frappe import _

from clinic_network.sessions import end_sessions

ROLE = "Patient"
STAFF_LOG_TITLE = "Patient role: staff kept as System Users"


def make_patient_role_portal_only() -> None:
	"""after_install and patch `v2_0.patient_role_portal_only`."""
	if not frappe.db.exists("Role", ROLE):
		return
	if frappe.db.get_value("Role", ROLE, "desk_access"):
		frappe.db.set_value("Role", ROLE, "desk_access", 0)
		frappe.clear_document_cache("Role", ROLE)
	moved, staff = [], 0
	for name in _system_users_with_the_role():
		user = frappe.get_doc("User", name)
		user.set_system_user()  # in memory only: Frappe's own rule for the type
		if user.user_type == "Website User":
			frappe.db.set_value("User", name, "user_type", "Website User")
			frappe.clear_document_cache("User", name)
			moved.append(name)
		elif name != "Administrator":
			staff += 1
	if moved:
		frappe.cache.delete_key("users_for_mentions")
		frappe.cache.delete_key("enabled_users")
		end_sessions(moved)  # as Frappe's User.on_update does when the type changes
	if staff:
		frappe.log_error(
			title=STAFF_LOG_TITLE,
			message=(
				f"{staff} login(s) hold the Patient role and a role with desk access, so they stay "
				"System Users with a desk login. List them: User list, Role = Patient, User Type = System "
				"User. Decide for each whether it keeps the Patient role."
			),
		)


def _system_users_with_the_role() -> list[str]:
	"""Users of the standard System User type holding the role. A custom User Type isn't set from
	roles (`set_system_user` would reset its roles), so it is left as it is."""
	holders = frappe.get_all("Has Role", filters={"role": ROLE, "parenttype": "User"}, pluck="parent")
	if not holders:
		return []
	return frappe.get_all(
		"User", filters={"name": ["in", sorted(set(holders))], "user_type": "System User"}, pluck="name"
	)


def keep_patient_role_portal_only(doc, method=None):
	"""Role.validate (review of #82, L1): desk access for the Patient role would make every patient of
	every clinic a System User again. A new Patient role (Marley's domain set-up re-creating it) gets
	none; turning it on is refused."""
	if doc.name != ROLE or not doc.desk_access:
		return
	if doc.is_new():
		doc.desk_access = 0
		return
	frappe.throw(_("Patients use the client portal only: the Patient role can't have desk access."))
