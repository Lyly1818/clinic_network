"""US3: records belong to one clinic for life (FR-010 to FR-012)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network.tests.fixtures import make_two_clinics


class TestCompanyStamping(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def new_patient(self, **values):
		return frappe.get_doc({"doctype": "Patient", "first_name": "Stamp", "sex": "Female", **values})

	def test_company_taken_from_the_users_clinic(self):
		with set_user(self.f.A.staff):
			patient = self.new_patient().insert()
		self.assertEqual(patient.company, self.f.A.company)

	def test_naming_another_clinic_is_refused(self):
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			self.new_patient(company=self.f.B.company).insert()

	def test_company_inferred_from_linked_records(self):
		vitals = frappe.get_doc({"doctype": "Vital Signs", "patient": self.f.B.patient}).insert()
		self.assertEqual(vitals.company, self.f.B.company)
		note = frappe.get_doc({"doctype": "Clinical Note", "patient": self.f.A.patient}).insert()
		self.assertEqual(note.company, self.f.A.company)

	def test_links_to_another_clinic_are_refused(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "Vital Signs", "patient": self.f.B.patient, "company": self.f.A.company}
			).insert()

	def test_company_cannot_change_even_for_administrator(self):
		patient = self.new_patient(company=self.f.A.company).insert()
		patient.company = self.f.B.company
		with self.assertRaises(frappe.PermissionError):
			patient.save()

	def test_patient_and_practitioner_require_a_clinic(self):
		from unittest.mock import patch

		for doctype in ("Patient", "Healthcare Practitioner"):
			with self.subTest(doctype=doctype):
				self.assertTrue(frappe.get_meta(doctype).get_field("company").set_only_once)
		# Administrator with no default company: nothing to stamp, and this site hosts clinics.
		with patch("clinic_network.scope._default_company", return_value=None):
			with self.assertRaises(frappe.MandatoryError):
				self.new_patient().insert()

	def test_portal_client_clinic_comes_from_their_patient(self):
		from clinic_network import tenancy

		self.assertEqual(tenancy.user_clinics(self.f.A.client), {self.f.A.company})


class TestReviewFindingsStamping(IntegrationTestCase):
	"""Findings 4, 8 and 9 of the independent Wave 1 review."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_portal_link_cannot_capture_staff_platform_or_administrator(self):
		patient = frappe.get_doc("Patient", self.f.B.patient)
		for user in (self.f.A.staff, self.f.A.client, self.f.platform, "Administrator"):
			with self.subTest(user=user):
				patient.reload()
				patient.user_id = user
				with self.assertRaises(frappe.PermissionError):
					patient.save()

	def test_portal_link_to_a_fresh_client_is_allowed(self):
		from clinic_network.tests.fixtures import make_user

		client = make_user("new-client-b@clinic-b.test", [], user_type="Website User")
		patient = frappe.get_doc(
			{"doctype": "Patient", "first_name": "Fresh Portal", "sex": "Female", "company": self.f.B.company}
		).insert()
		patient.user_id = client
		patient.save()

	def test_clinic_company_cannot_be_renamed(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Company", self.f.A.company, "Clinic A Renamed (Test)")

	def test_company_cannot_change_inside_cross_clinic(self):
		from clinic_network import api

		patient = frappe.get_doc("Patient", self.f.A.patient)
		with api.cross_clinic("synthetic"):
			patient.company = self.f.B.company
			with self.assertRaises(frappe.PermissionError):
				patient.save()
