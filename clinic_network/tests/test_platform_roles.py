"""Clinic members never hold a platform role, and platform actions need platform access
(wave 2 isolation review M1; specs/029-platform-role-members).

A member of Clinic A who was also given Platform Admin kept `access() == ("clinic", A)`, yet
passed `frappe.only_for`, so `lifecycle.change_status(company=B, status="Cancelled")` cancelled
Clinic B. The same reached the only_for-only actions in provisioning.py and domains.py.
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import domains, lifecycle, provisioning, tenancy
from clinic_network.tests.fixtures import make_two_clinics, make_user

STAFF_ROLES_OF_PLATFORM = ("Platform Admin", "Platform Billing", "Platform Support")


class TestMembersHoldNoPlatformRole(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_a_member_cannot_be_given_a_platform_role(self):
		for member in (self.f.A.staff, self.f.A.client):
			for role in STAFF_ROLES_OF_PLATFORM:
				with self.subTest(member=member, role=role):
					user = frappe.get_doc("User", member)
					user.append("roles", {"role": role})
					with self.assertRaises(frappe.ValidationError):
						user.save()
					self.assertNotIn(role, frappe.get_roles(member))

	def test_platform_staff_cannot_join_a_clinic(self):
		for role in STAFF_ROLES_OF_PLATFORM:
			with self.subTest(role=role):
				user = make_user(f"m1-{frappe.scrub(role)}@platform.test", [role])
				with self.assertRaises(frappe.ValidationError):
					frappe.get_doc(
						{
							"doctype": "User Permission",
							"user": user,
							"allow": "Company",
							"for_value": self.f.A.company,
						}
					).insert()
				self.assertEqual(tenancy.user_clinics(user), frozenset())

	def test_support_account_cannot_be_a_portal_client(self):
		user = make_user("m1-support-client@platform.test", ["Platform Support"], user_type="Website User")
		patient = frappe.get_doc("Patient", self.f.A.patient)
		patient.user_id = user
		with self.assertRaises(frappe.PermissionError):
			patient.save()


class TestPlatformActionsNeedPlatformAccess(IntegrationTestCase):
	"""The second layer: a member holding the role anyway (written past the guards, as a row left
	from before them would be) is still refused every platform action."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		self.member = self.f.A.staff
		frappe.db.savepoint("m1_platform_role")
		# written directly: the guards under test refuse it through a normal save
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"name": frappe.generate_hash(length=10),
				"parent": self.member,
				"parenttype": "User",
				"parentfield": "roles",
				"role": "Platform Admin",
			}
		).db_insert()
		frappe.clear_cache(user=self.member)
		tenancy.clear_membership_cache()

	def tearDown(self):
		frappe.db.rollback(save_point="m1_platform_role")
		frappe.clear_cache(user=self.member)
		tenancy.clear_membership_cache()

	def test_the_member_still_acts_as_their_clinic(self):
		self.assertIn("Platform Admin", frappe.get_roles(self.member))
		self.assertEqual(tenancy.access(self.member), (tenancy.CLINIC, self.f.A.company))

	def test_member_cannot_change_another_clinics_status(self):
		b = self.f.B.company
		before = frappe.db.get_value("Clinic Account", b, "status")
		with set_user(self.member), self.assertRaises(frappe.PermissionError):
			lifecycle.change_status(b, lifecycle.CANCELLED, "synthetic: probe", before)
		self.assertEqual(frappe.db.get_value("Clinic Account", b, "status"), before)

	def test_member_is_refused_every_platform_only_action(self):
		actions = {
			"provisioning.retry": lambda: provisioning.retry("no-such-signup"),
			"provisioning.release_held": lambda: provisioning.release_held(all=1),
			"provisioning.resend_activation": lambda: provisioning.resend_activation("no-such-signup"),
			"provisioning.release": lambda: provisioning.release("no-such-signup"),
			"domains.set_tls_status": lambda: domains.set_tls_status("no-such.example", "Active"),
		}
		for name, action in actions.items():
			with self.subTest(action=name), set_user(self.member), self.assertRaises(frappe.PermissionError):
				action()

	def test_platform_staff_pass(self):
		with set_user(self.f.platform):
			tenancy.only_platform(("Platform Admin", "System Manager"))
		tenancy.only_platform(("Platform Admin", "System Manager"))  # Administrator

	def test_only_platform_actions_use_the_access_check(self):
		"""Every platform-only whitelisted action goes through tenancy.only_platform."""
		import inspect

		for fn in (
			lifecycle.change_status,
			provisioning.retry,
			provisioning.release_held,
			provisioning.resend_activation,
			provisioning.release,
			domains.set_tls_status,
		):
			with self.subTest(fn=fn.__name__):
				source = inspect.getsource(inspect.unwrap(fn))
				self.assertIn("tenancy.only_platform(", source)
				self.assertNotIn("frappe.only_for(", source)
