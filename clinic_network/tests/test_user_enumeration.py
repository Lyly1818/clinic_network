"""A clinic member can't learn which accounts exist on the platform, or their contact details
(wave 2 isolation review H2, M5, M6; specs/027-user-enumeration).

H2: Marley's Patient "Invite as User" looked up User by email or mobile without permissions and
refused with "User exists with Email x, Mobile y". M5: the @-mention list read every clinic's
System Users. M6: Contact.validate linked any User with the contact's email.
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network.tests.fixtures import make_two_clinics

MOBILE_B = "+15550142001"  # synthetic
MENTIONS = "frappe.desk.search.get_names_for_mentions"


def mentions(term: str) -> list[str]:
	fn = frappe.get_attr(frappe.override_whitelisted_method(MENTIONS))
	return [m["id"] for m in fn(term, page_length=20)]


class TestPatientInvite(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		frappe.db.set_value("User", cls.f.B.staff, "mobile_no", MOBILE_B)

	def setUp(self):
		frappe.clear_messages()

	def _patient(self, email: str, mobile: str | None = None):
		key = frappe.generate_hash(length=6)
		with set_user(self.f.A.staff):
			doc = frappe.get_doc(
				{
					"doctype": "Patient",
					"first_name": f"Invited {key}",
					"sex": "Female",
					"company": self.f.A.company,
					"email": email,
					"mobile": mobile,
					"invite_user": 1,
				}
			).insert()
		return doc

	def _said(self) -> str:
		return " ".join(str(m) for m in frappe.get_message_log())

	def test_another_clinics_email_is_neither_named_nor_linked(self):
		for email in (self.f.B.staff, self.f.B.client, self.f.B.staff.upper(), self.f.platform):
			with self.subTest(email=email):
				doc = self._patient(email)
				self.assertFalse(frappe.db.get_value("Patient", doc.name, "user_id"))
				self.assertNotIn(self.f.B.staff, self._said().lower())
				self.assertNotIn(MOBILE_B, self._said())

	def test_another_accounts_mobile_decides_nothing(self):
		"""From a phone number the lookup gave the account's email."""
		email = f"new-{frappe.generate_hash(length=8)}@example.test"
		doc = self._patient(email, mobile=MOBILE_B)
		user = frappe.db.get_value("Patient", doc.name, "user_id")
		self.assertEqual(user, email)
		self.assertNotIn(self.f.B.staff, self._said().lower())
		self.assertNotEqual(frappe.db.get_value("User", user, "mobile_no"), MOBILE_B)

	def test_a_new_email_still_gets_a_portal_user(self):
		email = f"new-{frappe.generate_hash(length=8)}@example.test"
		doc = self._patient(email)
		self.assertEqual(frappe.db.get_value("Patient", doc.name, "user_id"), email)
		self.assertIn("Patient", frappe.get_roles(email))
		# As upstream: Frappe sets the type from the roles, and the pinned stack creates the
		# Patient role with desk access (Role's default), so this follows that role.
		desk = frappe.db.get_value("Role", "Patient", "desk_access")
		expected = "System User" if desk else "Website User"
		self.assertEqual(frappe.db.get_value("User", email, "user_type"), expected)


class TestMentions(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		frappe.cache.delete_value("users_for_mentions")

	def test_a_clinic_member_sees_only_their_clinics_users(self):
		for me, other in (("A", "B"), ("B", "A")):
			for user in (self.f[me].staff, self.f[me].client):
				with self.subTest(user=user), set_user(user):
					found = mentions("staff") + mentions("platform")
				self.assertIn(self.f[me].staff, found)
				self.assertNotIn(self.f[other].staff, found)
				self.assertNotIn(self.f.platform, found)

	def test_a_platform_user_keeps_upstreams_list(self):
		with set_user(self.f.platform):
			found = mentions("staff")
		self.assertIn(self.f.A.staff, found)
		self.assertIn(self.f.B.staff, found)


class TestContactUser(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def _contact(self, email: str):
		key = frappe.generate_hash(length=6)
		with set_user(self.f.A.staff):
			doc = frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": f"Contact {key}",
					"email_ids": [{"email_id": email, "is_primary": 1}],
					"links": [{"link_doctype": "Patient", "link_name": self.f.A.patient}],
				}
			).insert()
		return frappe.db.get_value("Contact", doc.name, "user")

	def test_another_clinics_account_is_not_linked(self):
		for email in (self.f.B.staff, self.f.B.client, self.f.platform):
			with self.subTest(email=email):
				self.assertFalse(self._contact(email))

	def test_own_clinics_account_is_linked(self):
		self.assertEqual(self._contact(self.f.A.client), self.f.A.client)
