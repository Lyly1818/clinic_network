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
		for doctype in ("Patient", "Healthcare Practitioner"):
			with self.subTest(doctype=doctype):
				df = frappe.get_meta(doctype).get_field("company")
				self.assertTrue(df and df.reqd and df.set_only_once)

	def test_portal_client_clinic_comes_from_their_patient(self):
		from clinic_network import tenancy

		self.assertEqual(tenancy.user_clinics(self.f.A.client), {self.f.A.company})
