"""A clinic member can't learn which accounts exist on the platform, or their contact details
(wave 2 isolation review H2, M5, M6; specs/027-user-enumeration).

H2: Marley's Patient "Invite as User" looked up User by email or mobile without permissions and
refused with "User exists with Email x, Mobile y". M5: the @-mention list read every clinic's
System Users. M6: Contact.validate linked any User with the contact's email.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import tenancy
from clinic_network.scope import company_of
from clinic_network.tests.fixtures import make_two_clinics, make_user
from clinic_network.tests.test_patient_user_id import outcome
from clinic_network.tests.test_tenancy import EndToEndCase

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

	def test_the_save_leaves_no_trace_of_who_saved_the_user(self):
		"""Post-merge review M1: the save still wrote `modified_by` (whoever saved the User, shown with
		their name on the Contact) and told the clinic's open forms and lists about it."""
		for i, session in enumerate(("Guest", self.f.platform)):
			with self.subTest(session=session):
				contact = self._contact(self.f.B.staff)
				fields = ["modified", "modified_by"]
				before = frappe.db.get_value("Contact", contact, fields, as_dict=True)
				with patch("frappe.publish_realtime") as realtime:
					self._sync(self.f.B.staff, f"+1555014201{i}", session)  # synthetic
				self.assertEqual(frappe.db.get_value("Contact", contact, fields, as_dict=True), before)
				self.assertEqual([c for c in realtime.call_args_list if contact in repr(c)], [])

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


class TestOwnProfileProbes(EndToEndCase):
	"""Post-merge review M2: `User.mobile_no` and `username` are unique, so a member saving their own
	profile ("My Settings") learned whether any account on the platform held a number or a
	username. A clinic member gets one answer for any new value."""

	def auth(self) -> dict:
		return {"Authorization": f"token {self.api_key}:{self.api_secret}"}

	def save_own(self, **values) -> tuple:
		path = f"/api/resource/User/{self.f.A.staff}"
		return outcome(self.request("put", path, self.f.A.domain, headers=self.auth(), json=values))

	def stored(self, fieldname: str):
		frappe.db.commit()  # a fresh snapshot: the request committed on its own connection
		return frappe.db.get_value("User", self.f.A.staff, fieldname)

	def test_a_taken_and_a_free_mobile_get_one_answer(self):
		frappe.db.set_value("User", self.f.B.staff, "mobile_no", MOBILE_B)
		frappe.db.commit()
		before = self.stored("mobile_no")
		taken = self.save_own(mobile_no=MOBILE_B)
		self.assertEqual(self.stored("mobile_no"), before)
		free = self.save_own(mobile_no=f"+1555019{frappe.generate_hash(length=4).translate(DIGITS)}")
		self.assertEqual(self.stored("mobile_no"), before)
		self.assertEqual(taken, free)
		self.assertNotIn(MOBILE_B, " ".join(taken[2]))

	def test_a_taken_and_a_free_username_get_one_answer(self):
		username = f"bstaff{frappe.generate_hash(length=6)}"
		frappe.db.set_value("User", self.f.B.staff, "username", username)
		frappe.db.commit()
		before = self.stored("username")
		taken = self.save_own(username=username)
		self.assertEqual(self.stored("username"), before)
		free = self.save_own(username=f"free{frappe.generate_hash(length=6)}")
		self.assertEqual(self.stored("username"), before)
		self.assertEqual(taken, free)
		self.assertNotIn(username, " ".join(taken[2]))

	def test_other_profile_edits_still_save(self):
		self.assertEqual(self.save_own(bio=f"Synthetic {frappe.generate_hash(length=6)}")[0], 200)
		self.assertEqual(self.save_own(mobile_no="")[0], 200)  # removing one's number answers nothing


# hex digits a-f to 0-5, for a synthetic phone number from a random hash
DIGITS = str.maketrans("abcdef", "012345")


class TestEmailTimelineProbe(EndToEndCase):
	"""Post-merge review M3: Frappe links an email to every Contact with the address, site-wide, and
	to the records those Contacts link; another clinic's Contact made the Communication refuse ("A
	record can't link to another clinic's records") where any other address was accepted. Frappe's
	"New Email" inserts it with permissions off, and with send_email=0 nothing is sent."""

	MAKE = "frappe.core.doctype.communication.email.make"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Its own subject, and everything removed in tearDownClass: the requests commit on their own
		# connection, and other classes look for Communications on the same fixture Patient.
		cls.subject = f"Timeline probe {frappe.generate_hash(length=8)}"
		cls.sent = []
		cls.relative, cls.relative_contact = {}, {}
		for key in ("A", "B"):
			cls.relative[key] = f"relative-{key.lower()}-{frappe.generate_hash(length=6)}@example.test"
			cls.relative_contact[key] = (
				frappe.get_doc(
					{
						"doctype": "Contact",
						"first_name": f"Relative {key}",
						"company": cls.f[key].company,
						"email_ids": [{"email_id": cls.relative[key], "is_primary": 1}],
						"links": [{"link_doctype": "Patient", "link_name": cls.f[key].patient}],
					}
				)
				.insert()
				.name
			)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		communications = frappe.get_all("Communication", filters={"subject": cls.subject}, pluck="name")
		for name in set(communications) | set(cls.sent):
			frappe.db.delete("Communication Link", {"parent": name})
			frappe.db.delete("Communication", {"name": name})
		for name in cls.relative_contact.values():
			for child in ("Contact Email", "Contact Phone", "Dynamic Link"):
				frappe.db.delete(child, {"parenttype": "Contact", "parent": name})
			frappe.db.delete("Contact", {"name": name})
		frappe.db.commit()
		super().tearDownClass()

	def send(self, recipient: str) -> tuple[tuple, set]:
		"""(what the caller sees, (doctype, name) of each timeline link stored)."""
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}
		params = {
			"doctype": "Patient",
			"name": self.f.A.patient,
			"recipients": recipient,
			"subject": self.subject,
			"content": "Synthetic",
			"send_email": 0,
		}
		response = self.request(
			"post", f"/api/method/{self.MAKE}", self.f.A.domain, headers=auth, json=params
		)
		seen = outcome(response)
		name = ((response.json or {}).get("message") or {}).get("name")
		if name:
			self.sent.append(name)
		frappe.db.commit()
		links = frappe.get_all(
			"Communication Link", filters={"parent": name}, fields=["link_doctype", "link_name"]
		)
		return seen, {(row.link_doctype, row.link_name) for row in links}

	def test_another_clinics_contact_and_an_unknown_address_get_one_answer(self):
		known, known_links = self.send(self.relative["B"])
		unknown, unknown_links = self.send(f"nobody-{frappe.generate_hash(length=6)}@example.test")
		self.assertEqual(known[0], 200, known)
		self.assertEqual(known, unknown)
		self.assertEqual(known_links, unknown_links)
		self.assertNotIn(self.f.B.company, {company_of(dt, dn) for dt, dn in known_links})

	def test_the_own_clinics_contact_is_still_linked(self):
		seen, links = self.send(self.relative["A"])
		self.assertEqual(seen[0], 200, seen)
		self.assertIn(("Contact", self.relative_contact["A"]), links)
		self.assertIn(("Patient", self.f.A.patient), links)
