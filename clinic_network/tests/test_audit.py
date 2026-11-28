"""US6: reads and cross-clinic operations leave a tamper-evident trail (FR-020 to FR-023; SC-006)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import api, audit, scope
from clinic_network.tests.fixtures import make_two_clinics


def seal(company):
	"""Seal, then run the post-commit callbacks a real commit would run (the anchor write)."""
	sealed = audit.seal_company(company)
	frappe.db.after_commit.run()
	return sealed


def use_temporary_anchor(test):
	"""Each test gets its own anchor file: its sealing is rolled back, the file isn't."""
	import os
	import tempfile

	fd, path = tempfile.mkstemp(suffix=".jsonl")
	os.close(fd)
	frappe.local.conf["clinic_audit_anchor_path"] = path
	test.addCleanup(os.remove, path)
	test.addCleanup(frappe.local.conf.pop, "clinic_audit_anchor_path", None)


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
		use_temporary_anchor(self)
		frappe.db.savepoint("audit_seal_test")
		self.addCleanup(frappe.db.rollback, save_point="audit_seal_test")
		patient = frappe.get_doc("Patient", self.f.B.patient)
		for _ in range(3):
			api.log_access(patient, "read")
		seal(self.f.B.company)
		self.assertEqual(audit.verify_chain(self.f.B.company), [])
		self.rows = _logs(self.f.B.company, chain_index=[">", 0])

	def test_seal_covers_new_rows_only(self):
		self.assertEqual(seal(self.f.B.company), 0)
		api.log_access(frappe.get_doc("Patient", self.f.B.patient), "export")
		self.assertEqual(seal(self.f.B.company), 1)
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


class TestReviewFindingsAudit(IntegrationTestCase):
	"""Findings 5, 6 and 9 of the independent Wave 1 review."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		use_temporary_anchor(self)
		frappe.db.savepoint("audit_review_test")
		self.addCleanup(frappe.db.rollback, save_point="audit_review_test")
		patient = frappe.get_doc("Patient", self.f.B.patient)
		for _ in range(2):
			api.log_access(patient, "read")
		seal(self.f.B.company)
		api.log_access(patient, "export")
		seal(self.f.B.company)
		self.assertEqual(audit.verify_chain(self.f.B.company), [])

	def test_removing_the_latest_seal_and_its_rows_is_detected(self):
		seal = frappe.get_all(
			"Clinic Audit Seal",
			filters={"company": self.f.B.company},
			fields=["name", "row_count"],
			order_by="row_count desc",
			limit=1,
		)[0]
		frappe.db.delete("Clinic Audit Log", {"company": self.f.B.company, "chain_index": seal.row_count})
		frappe.db.delete("Clinic Audit Seal", {"name": seal.name})
		self.assertTrue(audit.verify_chain(self.f.B.company))

	def test_chain_recomputed_without_the_key_is_detected(self):
		import hashlib

		rows = frappe.get_all(
			"Clinic Audit Log",
			filters={"company": self.f.B.company, "chain_index": [">", 0]},
			fields=["*"],
			order_by="chain_index asc",
		)
		frappe.db.set_value("Clinic Audit Log", rows[0].name, "reason", "tampered")
		rows[0].reason = "tampered"
		previous = ""
		for row in rows:  # what an attacker with only database access can compute
			previous = hashlib.sha256(f"{previous}:{audit.row_digest(row)}".encode()).hexdigest()
			frappe.db.set_value("Clinic Audit Log", row.name, "chain_hash", previous)
		self.assertTrue(audit.verify_chain(self.f.B.company))

	def test_clinic_auditor_reads_own_trail_only(self):
		auditor = "auditor-b@clinic-b.test"
		from clinic_network.tests.fixtures import grant_clinic, make_user

		make_user(auditor, ["Clinic Auditor"])
		grant_clinic(auditor, self.f.B.company)
		with set_user(auditor):
			companies = set(frappe.get_list("Clinic Audit Log", pluck="company"))
		self.assertEqual(companies, {self.f.B.company})

	def test_cross_clinic_log_survives_a_failing_block(self):
		before = frappe.db.count("Cross Clinic Access Log")
		with self.assertRaises(RuntimeError), api.cross_clinic("synthetic failing block"):
			raise RuntimeError
		self.assertEqual(frappe.db.count("Cross Clinic Access Log"), before + 1)
