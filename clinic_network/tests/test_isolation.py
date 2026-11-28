"""US1: staff only ever see their own clinic's records (FR-013, FR-015, FR-016; SC-001)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import scope, tenancy
from clinic_network.tests.fixtures import CLINIC_RECORDS, STAFF_ROLES, make_two_clinics, make_user
from clinic_network.tests.harness import reachable_paths, role_can_read, visible_names

CORE_PATHS = {"list", "get", "api get"}


class TestCrossClinicIsolation(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_other_clinic_records_unreachable_on_every_path(self):
		for me, other in (("A", "B"), ("B", "A")):
			for doctype, attr in CLINIC_RECORDS:
				with self.subTest(user=me, doctype=doctype):
					theirs = self.f[other][attr]
					self.assertEqual(reachable_paths(self.f[me].staff, doctype, theirs), [])

	def test_own_clinic_records_reachable(self):
		for me in ("A", "B"):
			for doctype, attr in CLINIC_RECORDS:
				if not role_can_read(self.f[me].staff, doctype):
					continue
				with self.subTest(user=me, doctype=doctype):
					reached = set(reachable_paths(self.f[me].staff, doctype, self.f[me][attr]))
					self.assertTrue(CORE_PATHS <= reached, f"only reached via {sorted(reached)}")

	def test_child_rows_follow_their_parent(self):
		with set_user(self.f.A.staff):
			rows = frappe.get_list(
				"Dynamic Link",
				parent_doctype="Contact",
				filters={"link_doctype": "Patient"},
				fields=["link_name"],
				pluck="link_name",
			)
		self.assertIn(self.f.A.patient, rows)
		self.assertNotIn(self.f.B.patient, rows)

	def test_platform_operator_sees_no_clinic_data(self):
		self.assertEqual(visible_names(self.f.platform, "Patient"), [])
		self.assertEqual(scope.query_conditions(self.f.platform, "Patient"), "1=0")
		self.assertIn(self.f.A.company, visible_names(self.f.platform, "Clinic Account"))

	def test_clinic_member_sees_no_platform_data(self):
		self.assertEqual(scope.query_conditions(self.f.A.staff, "Clinic Account"), "1=0")
		doc = frappe.get_doc("Clinic Account", self.f.A.company)
		self.assertFalse(scope.has_permission(doc, "read", self.f.A.staff))

	def test_member_of_two_clinics_sees_nothing(self):
		user = "two-clinics@platform.test"
		make_user(user, STAFF_ROLES)
		for key in ("A", "B"):
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": user,
					"allow": "Company",
					"for_value": self.f[key].company,
				}
			).db_insert()  # bypasses the guard on purpose: models data that predates it
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.access(user), (tenancy.NOBODY, None))
		self.assertEqual(visible_names(user, "Patient"), [])

	def test_global_data_is_read_only_for_clinic_members(self):
		department = frappe.get_doc({"doctype": "Medical Department", "department": "Isolation Dept"})
		self.assertTrue(scope.has_permission(department, "read", self.f.A.staff))
		self.assertFalse(scope.has_permission(department, "create", self.f.A.staff))
		self.assertFalse(scope.has_permission(department, "write", self.f.A.staff))

	def test_every_direct_and_child_doctype_is_filtered_for_members(self):
		"""Structural check over the whole registry, not just the fixture's DocTypes."""
		clinic = frappe.db.escape(self.f.A.company)
		for doctype in frappe.get_all("DocType", filters={"is_virtual": 0}, pluck="name"):
			s = scope.scope_of(doctype)
			if s not in (scope.DIRECT, scope.VIA_PARENT):
				continue
			with self.subTest(doctype=doctype):
				condition = scope.query_conditions(self.f.A.staff, doctype)
				self.assertNotEqual(condition, "", "clinic member is unfiltered")
				if s == scope.DIRECT:
					self.assertIn(clinic, condition)


class TestIsolationOutsidePermissionHooks(IntegrationTestCase):
	"""Leak paths research R5 found outside the permission hooks."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_sharing_with_another_clinics_user_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.share.add("Patient", self.f.B.patient, self.f.A.staff, read=1)

	def test_sharing_with_everyone_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.share.add("Patient", self.f.A.patient, everyone=1, read=1)

	def test_sharing_within_the_clinic_is_allowed(self):
		other_staff = "staff2-a@clinic-a.test"
		from clinic_network.tests.fixtures import grant_clinic, make_user

		make_user(other_staff, ["Physician"])
		grant_clinic(other_staff, self.f.A.company)
		frappe.share.add("Patient", self.f.A.patient, other_staff, read=1)

	def test_files_on_clinic_records_are_private_and_stamped(self):
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "lab.txt",
				"content": b"synthetic",
				"attached_to_doctype": "Patient",
				"attached_to_name": self.f.B.patient,
				"is_private": 0,
			}
		).insert()
		self.assertEqual(file.is_private, 1)
		self.assertEqual(file.company, self.f.B.company)
		self.assertEqual(reachable_paths(self.f.A.staff, "File", file.name), [])

	def test_comments_on_another_clinics_record_are_hidden(self):
		comment = frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "Patient",
				"reference_name": self.f.B.patient,
				"content": "synthetic note",
			}
		).insert(ignore_permissions=True)
		self.assertEqual(comment.company, self.f.B.company)
		self.assertFalse(scope.has_permission(comment, "read", self.f.A.staff))
		self.assertIn(frappe.db.escape(self.f.A.company), scope.query_conditions(self.f.A.staff, "Comment"))

	def test_unverified_sql_reports_are_refused_to_clinic_members(self):
		from frappe.desk.query_report import get_report_doc

		report = frappe.get_doc(
			{
				"doctype": "Report",
				"report_name": "Clinic Isolation Probe",
				"ref_doctype": "Patient",
				"report_type": "Query Report",
				"is_standard": "No",
				"query": "select name from `tabPatient`",
			}
		).insert(ignore_if_duplicate=True)
		with set_user(self.f.A.staff):
			with self.assertRaises(frappe.PermissionError):
				get_report_doc(report.name)
		with set_user("Administrator"):
			self.assertEqual(get_report_doc(report.name).name, report.name)

	def test_api_arguments_naming_another_clinics_record_are_refused(self):
		tenancy.check_arguments(self.f.A.company, {"patient": self.f.A.patient})
		refused = [
			{"patient": self.f.B.patient},
			{"practitioner": self.f.B.practitioner},
			{"doctype": "Patient", "name": self.f.B.patient},
			{"reference_doctype": "Vital Signs", "reference_name": self.f.B.vitals},
		]
		for args in refused:
			with self.subTest(args=args), self.assertRaises(frappe.PermissionError):
				tenancy.check_arguments(self.f.A.company, args)

	def test_upstream_practitioner_search_is_filtered(self):
		from clinic_network.search import same_clinic_search

		with set_user(self.f.A.staff):
			rows = same_clinic_search("Healthcare Practitioner", "Practitioner", "name", 0, 20)
		names = {r[0] for r in rows}
		self.assertIn(self.f.A.practitioner, names)
		self.assertNotIn(self.f.B.practitioner, names)

	def test_report_builder_reports_stay_available(self):
		from clinic_network.reports import report_allowed

		builder = frappe._dict(name="Any Builder Report", report_type="Report Builder")
		self.assertTrue(report_allowed(builder, self.f.A.staff))
