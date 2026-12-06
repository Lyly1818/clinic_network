"""Patients are portal-only: Marley's Patient role gives no desk access, so a patient's login is a
Website User (specs/049-patient-portal-only; decided by a person 2026-12-06).

The pinned stack creates the Patient role with Role's default desk access, so Frappe made every
patient login a System User with a desk login. clinic_network turns it off on install and, for a
site that already has patients, in a patch that also moves them.
"""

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


def _logged(user: str) -> bool:
	return bool(
		frappe.db.exists(
			"Error Log", {"method": patient_portal.STAFF_LOG_TITLE, "error": ["like", f"%{user}%"]}
		)
	)


class TestThePatientRole(IntegrationTestCase):
	def test_the_patient_role_has_no_desk_access(self):
		self.assertEqual(frappe.db.get_value("Role", "Patient", "desk_access"), 0)

	def test_install_turns_it_off(self):
		"""Installing an app marks its patches as applied without running them."""
		self.assertIn(INSTALL_HOOK, frappe.get_hooks("after_install", app_name="clinic_network"))

	def test_the_patch_is_registered(self):
		with open(frappe.get_app_path("clinic_network", "patches.txt")) as f:
			self.assertIn("clinic_network.patches.v2_0.patient_role_portal_only", f.read().split())

	def test_a_new_patient_login_is_a_website_user(self):
		user = make_user(_address("new-patient"), ["Patient"])
		self.assertEqual(_type(user), "Website User")


class TestExistingPatients(IntegrationTestCase):
	"""A site from before this change: the Patient role with desk access, its logins System Users."""

	def setUp(self):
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
				self.assertFalse(_logged(user))
		self.assertEqual(
			set(frappe.get_roles(self.customer)) & {"Patient", "Customer"}, {"Patient", "Customer"}
		)

	def test_staff_who_also_hold_the_patient_role_are_left_alone_and_listed(self):
		roles = set(frappe.get_roles(self.staff))
		patient_role_portal_only.execute()
		self.assertEqual(_type(self.staff), "System User")
		self.assertEqual(set(frappe.get_roles(self.staff)), roles)
		self.assertTrue(_logged(self.staff))

	def test_administrator_is_not_listed(self):
		"""Enabling Marley's domain gives the enabling user every restricted role, Patient included."""
		frappe.get_doc("User", "Administrator").add_roles("Patient")
		patient_role_portal_only.execute()
		self.assertEqual(_type("Administrator"), "System User")
		self.assertFalse(_logged("Administrator"))

	def test_running_it_again_changes_nothing(self):
		patient_role_portal_only.execute()
		modified = {u: frappe.db.get_value("User", u, "modified") for u in (self.patient, self.staff)}
		patient_role_portal_only.execute()
		for user, when in modified.items():
			with self.subTest(user=user):
				self.assertEqual(frappe.db.get_value("User", user, "modified"), when)
