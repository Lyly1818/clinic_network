"""Patient.user_id tells a clinic member nothing about which accounts exist (post-merge review of
PR #47, H1; specs/039-patient-user-id).

Marley's `Patient.user_id` is a "Read Only" field (options User). Frappe doesn't enforce read-only
on the server and doesn't validate it as a link, so a clinic member could set it through the REST
API, and `tenancy.validate_patient_portal_user` answered differently for a platform account, an
account of another clinic, and an address with no account (saved, which also claimed it).
"""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import tenancy, user_links
from clinic_network.tests.fixtures import PLATFORM_USER, make_two_clinics, make_user
from clinic_network.tests.test_tenancy import EndToEndCase


def _key() -> str:
	return frappe.generate_hash(length=8)


def outcome(response) -> tuple:
	"""What the caller sees: status, exception type and the messages shown."""
	body = response.json or {}
	messages = frappe.parse_json(body.get("_server_messages") or "[]")
	return (
		response.status_code,
		body.get("exc_type"),
		tuple(frappe.parse_json(m).get("message") for m in messages),
	)


def new_patient(company: str, **values) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "Patient",
			"first_name": f"Probe {_key()}",
			"sex": "Female",
			"company": company,
			"invite_user": 0,
			**values,
		}
	).insert()
	frappe.db.commit()  # the test client runs on its own connection
	return doc.name


class TestPatientUserIdThroughTheApi(EndToEndCase):
	"""As Clinic A's staff (Physician: Patient write), on Clinic A's address, with an API key."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.loose = make_user(f"no-clinic-{_key()}@example.test", [], user_type="Website User")
		frappe.db.commit()

	def auth(self) -> dict:
		return {"Authorization": f"token {self.api_key}:{self.api_secret}"}

	def kinds(self) -> dict[str, str]:
		"""Every kind of account a value can name, and an address with none."""
		return {
			"another clinic's staff": self.f.B.staff,
			"another clinic's portal client": self.f.B.client,
			"another clinic's staff, other case": self.f.B.staff.upper(),
			"a platform user": PLATFORM_USER,
			"Administrator": "Administrator",
			"Guest": "Guest",
			"an account of no clinic": self.loose,
			"no account": f"nobody-{_key()}@example.test",
		}

	def put(self, patient: str, user_id: str):
		path = f"/api/resource/Patient/{patient}"
		return self.request("put", path, self.f.A.domain, headers=self.auth(), json={"user_id": user_id})

	def stored(self, patient: str) -> str | None:
		frappe.db.commit()  # a fresh snapshot: the request committed on its own connection
		return frappe.db.get_value("Patient", patient, "user_id")

	def test_setting_user_id_gives_one_answer_for_every_kind_of_account(self):
		patient = new_patient(self.f.A.company)
		answers = {}
		for kind, value in self.kinds().items():
			with self.subTest(kind=kind):
				answers[kind] = outcome(self.put(patient, value))
				self.assertEqual(answers[kind][0], 403, answers[kind])
				self.assertNotIn(value.lower(), " ".join(answers[kind][2]).lower())
				self.assertFalse(self.stored(patient))
		self.assertEqual(len(set(answers.values())), 1, answers)

	def test_a_new_patient_naming_any_account_gets_the_same_answer(self):
		answers = {}
		for kind, value in self.kinds().items():
			with self.subTest(kind=kind):
				name = f"Probe {_key()}"
				values = {"first_name": name, "sex": "Female", "invite_user": 0, "user_id": value}
				response = self.request(
					"post", "/api/resource/Patient", self.f.A.domain, headers=self.auth(), json=values
				)
				answers[kind] = outcome(response)
				self.assertEqual(answers[kind][0], 403, answers[kind])
				frappe.db.commit()
				self.assertFalse(frappe.db.exists("Patient", {"first_name": name}))
		self.assertEqual(len(set(answers.values())), 1, answers)

	def test_an_address_with_no_account_is_not_claimed(self):
		"""The address stays free for whichever clinic invites its owner later."""
		address = f"later-{_key()}@example.test"
		self.put(new_patient(self.f.A.company), address)
		frappe.db.commit()
		self.assertFalse(frappe.db.exists("Patient", {"user_id": address}))
		self.assertEqual(tenancy.user_clinics(address), set())

	def test_staff_still_link_a_portal_account_of_their_own_clinic(self):
		"""Unchanged: a clinic links one of its own portal accounts by hand (other apps rely on it)."""
		own = make_user(f"own-client-{_key()}@example.test", [], user_type="Website User")
		new_patient(self.f.A.company, user_id=own)  # makes it a portal client of Clinic A
		tenancy.clear_membership_cache()
		patient = new_patient(self.f.A.company)
		response = self.put(patient, own)
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.stored(patient), own)

	def test_other_edits_of_a_linked_patient_still_save(self):
		path = f"/api/resource/Patient/{self.f.A.portal_patient}"
		response = self.request(
			"put", path, self.f.A.domain, headers=self.auth(), json={"occupation": f"Synthetic {_key()}"}
		)
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.stored(self.f.A.portal_patient), self.f.A.client)


class TestPortalLoginMustExist(IntegrationTestCase):
	"""For every caller: Patient.user_id names an existing account, spelled as its name."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_the_guard_covers_patient_user_id(self):
		self.assertIn((None, "user_id"), user_links.user_link_fields("Patient"))
		self.assertIn("Patient", user_links.affected_doctypes())

	def test_no_one_links_an_address_without_an_account(self):
		for value in (f"nobody-{_key()}@example.test", self.f.A.client.upper()):
			linked = frappe.db.count("Patient", {"user_id": value})  # the database ignores case
			with self.subTest(value=value), set_user("Administrator"):
				with self.assertRaises(frappe.PermissionError):
					new_patient(self.f.A.company, user_id=value)
				self.assertEqual(frappe.db.count("Patient", {"user_id": value}), linked)

	def test_administrator_still_links_an_existing_account(self):
		own = make_user(f"admin-linked-{_key()}@example.test", [], user_type="Website User")
		patient = new_patient(self.f.A.company, user_id=own)
		self.assertEqual(frappe.db.get_value("Patient", patient, "user_id"), own)
