"""Patients are portal-only: Marley's Patient role gives no desk access, so a patient's login is a
Website User (specs/049-patient-portal-only; decided by a person 2026-12-06).

The pinned stack creates the Patient role with Role's default desk access, so Frappe made every
patient login a System User with a desk login. clinic_network turns it off on install and, for a
site that already has patients, in a patch that also moves them.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from clinic_network import patient_portal
from clinic_network.patches.v2_0 import patient_role_portal_only
from clinic_network.tests.fixtures import make_user

INSTALL_HOOK = "clinic_network.patient_portal.make_patient_role_portal_only"


def _address(prefix: str) -> str:
	return f"{prefix}-{frappe.generate_hash(length=8)}@example.test"


def _type(user: str) -> str:
	return frappe.db.get_value("User", user, "user_type")


def _staff_logs() -> list[str]:
	return frappe.get_all("Error Log", filters={"method": patient_portal.STAFF_LOG_TITLE}, pluck="error")


def _sessions(user: str) -> int:
	return frappe.db.count("Sessions", {"user": user})


def _open_session(user: str) -> None:
	table = frappe.qb.DocType("Sessions")
	frappe.qb.into(table).columns(
		table.sid, table.user, table.status, table.sessiondata, table.lastupdate
	).insert(frappe.generate_hash(length=32), user, "Active", "{}", frappe.utils.now()).run()


class PortalOnlyCase(IntegrationTestCase):
	"""Each test is undone on its own: Frappe rolls back only once per class."""

	def setUp(self):
		super().setUp()
		frappe.db.savepoint("portal_only_test")
		self.addCleanup(frappe.db.rollback, save_point="portal_only_test")
		self.addCleanup(frappe.clear_cache)


class TestThePatientRole(PortalOnlyCase):
	def test_the_patient_role_has_no_desk_access(self):
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_install_turns_it_off(self):
		"""Installing an app marks its patches as applied without running them."""
		self.assertIn(INSTALL_HOOK, frappe.get_hooks("after_install", app_name="clinic_network"))
		frappe.db.set_value("Role", "Patient", "desk_access", 1)
		frappe.get_attr(INSTALL_HOOK)()
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_the_patch_runs_after_the_model_sync(self):
		with open(frappe.get_app_path("clinic_network", "patches.txt")) as f:
			lines = f.read().split()
		patch_line = "clinic_network.patches.v2_0.patient_role_portal_only"
		self.assertGreater(lines.index(patch_line), lines.index("[post_model_sync]"))

	def test_desk_access_cant_be_turned_back_on(self):
		"""Review of #82, L1: it would make every patient of every clinic a System User again."""
		role = frappe.get_doc("Role", "Patient")
		role.desk_access = 1
		with self.assertRaises(frappe.ValidationError):
			role.save()
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_a_recreated_patient_role_gets_none(self):
		"""Marley's domain set-up creates the role with Role's default when it is missing."""
		frappe.delete_doc("Role", "Patient", force=True, ignore_permissions=True)
		frappe.get_doc({"doctype": "Role", "role_name": "Patient"}).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_a_new_patient_login_is_a_website_user(self):
		user = make_user(_address("new-patient"), ["Patient"])
		self.assertEqual(_type(user), "Website User")


class TestExistingPatients(PortalOnlyCase):
	"""A site from before this change: the Patient role with desk access, its logins System Users."""

	def setUp(self):
		super().setUp()
		frappe.db.delete("Error Log", {"method": patient_portal.STAFF_LOG_TITLE})
		frappe.db.set_value("Role", "Patient", "desk_access", 1)
		self.patient = make_user(_address("patient"), ["Patient"])
		self.customer = make_user(_address("patient-customer"), ["Patient", "Customer"])
		self.staff = make_user(_address("staff-patient"), ["Patient", "Physician"])
		self.disabled = make_user(_address("disabled-patient"), ["Patient"])
		frappe.db.set_value("User", self.disabled, "enabled", 0)
		for user in (self.patient, self.customer, self.staff, self.disabled):
			self.assertEqual(_type(user), "System User", user)

	def test_the_patch_turns_desk_access_off(self):
		patient_role_portal_only.execute()
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_logins_with_only_portal_roles_become_website_users(self):
		patient_role_portal_only.execute()
		for user in (self.patient, self.customer, self.disabled):
			with self.subTest(user=user):
				self.assertEqual(_type(user), "Website User")
		self.assertEqual(
			set(frappe.get_roles(self.customer)) & {"Patient", "Customer"}, {"Patient", "Customer"}
		)

	def test_staff_who_also_hold_the_patient_role_are_left_alone_and_listed(self):
		roles = set(frappe.get_roles(self.staff))
		patient_role_portal_only.execute()
		self.assertEqual(_type(self.staff), "System User")
		self.assertEqual(set(frappe.get_roles(self.staff)), roles)
		logs = _staff_logs()
		self.assertEqual(len(logs), 1)
		self.assertIn("1 login(s)", logs[0])
		for user in (self.staff, self.patient, self.customer, self.disabled):
			self.assertNotIn(user, logs[0])  # review L4: the log names nobody

	def test_moved_logins_are_signed_out_and_staff_are_not(self):
		for user in (self.patient, self.staff):
			_open_session(user)
		patient_role_portal_only.execute()
		self.assertEqual(_sessions(self.patient), 0)
		self.assertEqual(_sessions(self.staff), 1)

	def test_nothing_but_the_type_changes(self):
		"""Review L2: the type is written directly; no User hook runs for the moved login."""
		before = frappe.get_doc("User", self.patient).as_dict()
		with patch("frappe.core.doctype.user.user.User.save") as saved:
			patient_role_portal_only.execute()
		saved.assert_not_called()
		after = frappe.get_doc("User", self.patient).as_dict()
		changed = {k for k in before if k not in ("user_type", "modified", "roles") and before[k] != after[k]}
		self.assertEqual(changed, set())
		self.assertEqual({r.role for r in before.roles}, {r.role for r in after.roles})

	def test_administrator_is_not_listed(self):
		"""Enabling Marley's domain gives the enabling user every restricted role, Patient included."""
		frappe.get_doc("User", "Administrator").add_roles("Patient")
		patient_role_portal_only.execute()
		self.assertEqual(_type("Administrator"), "System User")
		self.assertEqual(len(_staff_logs()), 1)  # self.staff only
		self.assertIn("1 login(s)", _staff_logs()[0])

	def test_running_it_again_changes_nothing(self):
		patient_role_portal_only.execute()
		modified = {u: frappe.db.get_value("User", u, "modified") for u in (self.patient, self.staff)}
		patient_role_portal_only.execute()
		for user, when in modified.items():
			with self.subTest(user=user):
				self.assertEqual(frappe.db.get_value("User", user, "modified"), when)
