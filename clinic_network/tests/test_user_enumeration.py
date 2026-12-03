"""A clinic member can't learn which accounts exist on the platform, or their contact details
(wave 2 isolation review H2, M5, M6; specs/027-user-enumeration).

H2: Marley's Patient "Invite as User" looked up User by email or mobile without permissions and
refused with "User exists with Email x, Mobile y". M5: the @-mention list read every clinic's
System Users. M6: Contact.validate linked any User with the contact's email.
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import tenancy
from clinic_network.tests.fixtures import make_two_clinics, make_user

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
		for email in (
			self.f.B.staff,
			self.f.B.client,
			self.f.B.staff.upper(),
			self.f.platform,
			" " + self.f.B.staff,  # PR #47 review M1: the User name is stripped, the lookup wasn't
			"\t" + self.f.B.staff.upper() + " ",
		):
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


class TestContactSync(IntegrationTestCase):
	"""Frappe's create_contact (queued on every User save) copies the user's name, gender, phone and
	mobile into the newest Contact with their email, site-wide. One of another clinic made with that
	email must not receive them (PR #47 review H1)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def _contact(self, email: str) -> str:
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
		return doc.name

	def _sync(self, user: str, mobile: str, session: str):
		from frappe.core.doctype.user.user import create_contact

		frappe.db.set_value("User", user, {"mobile_no": mobile, "last_name": "Synced"})
		doc = frappe.get_doc("User", user)
		with set_user(session):
			create_contact(doc)

	def _numbers(self, contact: str) -> list[str]:
		return frappe.get_all("Contact Phone", filters={"parent": contact}, pluck="phone")

	def test_another_clinics_user_details_dont_reach_the_contact(self):
		for i, (victim, session) in enumerate(
			(
				(self.f.B.staff, "Guest"),  # forgot password, invite accepted
				(self.f.B.client, "Guest"),
				(self.f.B.staff, self.f.platform),  # a platform user saved the User
			)
		):
			with self.subTest(victim=victim, session=session):
				mobile = f"+1555014200{i}"  # synthetic
				contact = self._contact(victim)
				before = frappe.db.get_value("Contact", contact, ["first_name", "last_name"], as_dict=True)
				self._sync(victim, mobile, session)
				after = frappe.db.get_value("Contact", contact, ["first_name", "last_name"], as_dict=True)
				self.assertEqual(after, before)
				self.assertNotIn(mobile, self._numbers(contact))

	def test_the_own_clinics_user_still_syncs(self):
		mobile = "+15550143001"  # synthetic
		contact = self._contact(self.f.A.client)
		self._sync(self.f.A.client, mobile, "Guest")
		self.assertIn(mobile, self._numbers(contact))
		self.assertEqual(frappe.db.get_value("Contact", contact, "last_name"), "Synced")


class TestUserInfoEndpoints(IntegrationTestCase):
	"""get_recipient_avatars and get_user_info_for_viewers returned any account's full name for an
	email, with no permission check (PR #47 review M2)."""

	AVATARS = "frappe.email.get_recipient_avatars"
	VIEWERS = "frappe.desk.form.load.get_user_info_for_viewers"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def _call(self, method: str, **kwargs):
		return frappe.get_attr(frappe.override_whitelisted_method(method))(**kwargs)

	def _named(self, user: str, names: list[str]) -> set[str]:
		with set_user(user):
			avatars = self._call(self.AVATARS, emails=frappe.as_json(names))["user_info"]
			viewers = self._call(self.VIEWERS, users=frappe.as_json(names))
		return set(avatars) | set(viewers)

	def test_a_clinic_member_learns_nothing_of_other_clinics_accounts(self):
		names = [self.f.B.staff, self.f.B.client, self.f.platform, "nobody-x@example.test"]
		for user in (self.f.A.staff, self.f.A.client):
			with self.subTest(user=user):
				self.assertEqual(self._named(user, names), set())

	def test_staff_see_their_clinic_and_clients_see_its_staff(self):
		self.assertEqual(
			self._named(self.f.A.staff, [self.f.A.staff, self.f.A.client]), {self.f.A.staff, self.f.A.client}
		)
		self.assertEqual(
			self._named(self.f.A.client, [self.f.A.staff, self.f.A.client]), {self.f.A.staff, self.f.A.client}
		)

	def test_a_client_learns_nothing_of_the_clinics_other_clients(self):
		other = make_user(
			f"client2-{frappe.generate_hash(length=6)}@clinic-a.test", [], user_type="Website User"
		)
		frappe.get_doc(
			{
				"doctype": "Patient",
				"first_name": "Other client",
				"sex": "Female",
				"company": self.f.A.company,
				"user_id": other,
			}
		).insert()
		tenancy.clear_membership_cache()
		self.assertEqual(self._named(self.f.A.client, [other]), set())
		self.assertEqual(self._named(self.f.A.staff, [other]), {other})

	def test_a_platform_user_keeps_upstreams_answer(self):
		self.assertEqual(
			self._named(self.f.platform, [self.f.A.staff, self.f.B.staff]), {self.f.A.staff, self.f.B.staff}
		)
