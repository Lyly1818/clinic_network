"""US6: reads and cross-clinic operations leave a tamper-evident trail (FR-020 to FR-023; SC-006)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import api, audit, scope
from clinic_network.tests.fixtures import make_two_clinics


def _logs(company, **filters):
	return frappe.get_all(
		"Clinic Audit Log", filters={"company": company, **filters}, fields=["*"], order_by="creation asc"
	)


class TestAuditTrail(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_log_access_records_the_read_in_the_records_clinic(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		with set_user(self.f.A.staff):
			api.log_access(patient, "read")
		row = _logs(self.f.A.company, reference_name=patient.name)[-1]
		self.assertEqual((row.user, row.action, row.patient), (self.f.A.staff, "read", patient.name))

	def test_other_clinic_cannot_see_the_entries(self):
		api.log_access(frappe.get_doc("Patient", self.f.A.patient), "print")
		row = frappe.get_doc("Clinic Audit Log", _logs(self.f.A.company)[-1].name)
		self.assertFalse(scope.has_permission(row, "read", self.f.B.staff))
		self.assertIn(
			frappe.db.escape(self.f.B.company), scope.query_conditions(self.f.B.staff, "Clinic Audit Log")
		)

	def test_unknown_action_is_rejected(self):
		with self.assertRaises(ValueError):
			api.log_access(frappe.get_doc("Patient", self.f.A.patient), "peek")

	def test_cross_clinic_logs_user_reason_and_caller(self):
		with api.cross_clinic("synthetic platform report"):
			pass
		row = frappe.get_all("Cross Clinic Access Log", fields=["*"], order_by="creation desc", limit=1)[0]
		self.assertEqual(row.reason, "synthetic platform report")
		self.assertTrue(row.function.endswith("test_cross_clinic_logs_user_reason_and_caller"))

	def test_entries_cannot_be_edited_or_deleted_even_by_administrator(self):
		api.log_access(frappe.get_doc("Patient", self.f.A.patient), "read")
		row = frappe.get_doc("Clinic Audit Log", _logs(self.f.A.company)[-1].name)
		row.reason = "rewritten"
		with self.assertRaises(frappe.PermissionError):
			row.save()
		with self.assertRaises(frappe.PermissionError):
			row.delete()


class TestAuditSeal(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		# Each test tampers with the chain; roll its changes back afterwards.
		frappe.db.savepoint("audit_seal_test")
		self.addCleanup(frappe.db.rollback, save_point="audit_seal_test")
		patient = frappe.get_doc("Patient", self.f.B.patient)
		for _ in range(3):
			api.log_access(patient, "read")
		audit.seal_company(self.f.B.company)
		self.assertEqual(audit.verify_chain(self.f.B.company), [])
		self.rows = _logs(self.f.B.company, chain_index=[">", 0])

	def test_seal_covers_new_rows_only(self):
		self.assertEqual(audit.seal_company(self.f.B.company), 0)
		api.log_access(frappe.get_doc("Patient", self.f.B.patient), "export")
		self.assertEqual(audit.seal_company(self.f.B.company), 1)
		self.assertEqual(audit.verify_chain(self.f.B.company), [])

	def test_edited_row_detected(self):
		frappe.db.set_value("Clinic Audit Log", self.rows[1].name, "reason", "tampered")
		self.assertTrue(audit.verify_chain(self.f.B.company))

	def test_deleted_row_detected(self):
		frappe.db.delete("Clinic Audit Log", {"name": self.rows[1].name})
		self.assertTrue(audit.verify_chain(self.f.B.company))

	def test_deleted_last_row_detected(self):
		last = max(self.rows, key=lambda r: r.chain_index)
		frappe.db.delete("Clinic Audit Log", {"name": last.name})
		self.assertTrue(audit.verify_chain(self.f.B.company))

	def test_inserted_row_detected(self):
		forged = frappe.get_doc(
			{
				"doctype": "Clinic Audit Log",
				"company": self.f.B.company,
				"user": "Administrator",
				"action": "read",
				"chain_index": 2,
				"chain_hash": "0" * 64,
			}
		)
		forged.db_insert()
		self.assertTrue(audit.verify_chain(self.f.B.company))
