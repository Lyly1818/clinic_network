"""Suspension and banners: the capability matrix enforced on every path (spec 3.6, 12 Phase 2;
specs/005-suspension). Tests first (constitution V); expected outcomes come from the harness's
copy of spec 3.6, never from lifecycle.py.
"""

import ast
import json
import pathlib
import re
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import patch_hooks, set_user
from frappe.utils import getdate, today
from frappe.utils.password import update_password

from clinic_network import dispatch, lifecycle, suspension, tenancy
from clinic_network.tests.fixtures import make_two_clinics, make_user, whitelisted_for_test
from clinic_network.tests.harness import reachable_paths, via_print
from clinic_network.tests.suspension_harness import (
	EXPECTED,
	STATUSES,
	as_user,
	lifecycle_refused,
	make_clinic_s,
	put_in,
	read_refused,
)
from clinic_network.tests.test_tenancy import PASSWORD, EndToEndCase

CORE_READ_PATHS = {"list", "get", "api get"}


# --- stand-ins for what other apps register through hooks ----------------------------------------


def signing_capability(doc, ptype):
	"""A clinical app's classifier: this write signs a note that was started earlier."""
	return "sign_started_notes" if doc.flags.get("synthetic_signing") else None


def bad_capability(doc, ptype):
	return "read"


def synthetic_export_download():
	"""Stands in for the export task's download (B1). Whitelisted only while TestEndToEnd runs: a test
	module is importable in production, so a whitelisted function here would be a live endpoint."""
	return "synthetic export"


EXPORT_HOOK = {"clinic_export_methods": ["clinic_network.tests.test_suspension.synthetic_export_download"]}
# Vital Signs stands in for a clinical app's note: a draft that exists can be "signed".
SIGNING_HOOK = {
	"clinic_write_capability": {"Vital Signs": ["clinic_network.tests.test_suspension.signing_capability"]}
}


def delete_files(patient: str, file_name: str) -> None:
	"""A test's files on the shared Clinic S patient. The lifecycle transitions commit, so a probe
	file outlives its test's rollback; left behind, they reach Frappe's 50-attachment limit for the
	patient and the next run's end-to-end set-up fails."""
	filters = {"attached_to_doctype": "Patient", "attached_to_name": patient, "file_name": file_name}
	for name in frappe.get_all("File", filters=filters, pluck="name"):
		frappe.delete_doc("File", name)
	frappe.db.commit()


class SuspensionCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.s = make_clinic_s()

	def tearDown(self):
		put_in(self.s.company, "Active")
		super().tearDown()

	def each_status(self):
		"""Each status in turn (assertion messages name it; subTest can't wrap a generator's yield)."""
		for status in STATUSES:
			put_in(self.s.company, status)
			yield status, EXPECTED[status]

	def admin_patient(self, name):
		return frappe.get_doc(
			{"doctype": "Patient", "first_name": name, "sex": "Female", "company": self.s.company}
		).insert()

	def admin_vitals(self, submit=False):
		doc = frappe.get_doc(
			{
				"doctype": "Vital Signs",
				"patient": self.s.patient,
				"company": self.s.company,
				"temperature": "37",
			}
		).insert()
		if submit:
			doc.submit()
		return doc


# --- read and export ------------------------------------------------------------------------------


class TestReadAndExport(SuspensionCase):
	def test_reads_follow_the_matrix(self):
		for status, allowed in self.each_status():
			reached = set(reachable_paths(self.s.staff, "Patient", self.s.patient))
			if "read" in allowed:
				self.assertTrue(CORE_READ_PATHS <= reached, f"{status}: only {sorted(reached)}")
			else:
				self.assertEqual(reached, set(), status)

	def test_print_needs_read_and_export(self):
		for status, allowed in self.each_status():
			with as_user(self.s.staff):
				refused = read_refused(lambda: via_print("Patient", self.s.patient))
			self.assertEqual(refused, not {"read", "export"} <= allowed, status)

	def test_clinic_records_are_filtered_out_when_read_is_off(self):
		put_in(self.s.company, "Cancelled")
		self.assertEqual(suspension.query_conditions(self.s.staff, "Patient"), "1=0")
		self.assertEqual(suspension.query_conditions(self.s.staff, "Dynamic Link"), "1=0")
		doc = frappe.get_doc("Patient", self.s.patient)
		for ptype in ("read", "print", "export", "email", "share"):
			self.assertFalse(suspension.has_permission(doc, ptype, self.s.staff), ptype)
		put_in(self.s.company, "Suspended")
		self.assertEqual(suspension.query_conditions(self.s.staff, "Patient"), "")
		self.assertTrue(suspension.has_permission(doc, "read", self.s.staff))

	def test_request_needs_by_path(self):
		"""The request gate: which capabilities each kind of request needs."""
		cases = {
			"/api/method/frappe.auth.get_logged_user": {"sign_in"},
			"/api/method/logout": {"sign_in"},
			"/api/method/clinic_network.suspension.banner": {"sign_in"},
			"/clinic-export": {"sign_in"},
			"/api/resource/Patient": {"sign_in", "read"},
			"/api/v2/document/Patient/x": {"sign_in", "read"},
			"/desk": {"sign_in", "read"},
			"/private/files/x.txt": {"sign_in", "read"},
			"/api/method/frappe.desk.reportview.export_query": {"sign_in", "read", "export"},
			"/api/v2/method/frappe.desk.query_report.export_query": {"sign_in", "read", "export"},
			"/api/method/frappe.utils.print_format.download_pdf": {"sign_in", "read", "export"},
			"/printview": {"sign_in", "read", "export"},
			"/api/method/frappe.core.doctype.data_export.exporter.export_data": {"sign_in", "read", "export"},
			"/api/method/healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_status": {
				"sign_in",
				"read",
				"write",
			},
			"/api/method/clinic_network.tests.test_suspension.synthetic_export_download": {
				"sign_in",
				"export",
			},
		}
		with patch_hooks(EXPORT_HOOK):
			for path, needs in cases.items():
				with self.subTest(path=path):
					self.assertEqual(set(suspension.request_needs(path)), needs)
			self.assertEqual(
				set(suspension.request_needs("/", cmd="frappe.desk.reportview.export_query")),
				{"sign_in", "read", "export"},
			)


# --- writes ---------------------------------------------------------------------------------------


class TestWrites(SuspensionCase):
	def assert_write_path(self, label, action, capability="write", hooks_only=False):
		for status, allowed in self.each_status():
			if "sign_in" not in allowed:
				continue  # can't act at all; sign-in is tested end to end
			refused = lifecycle_refused(action, hooks_only)
			self.assertEqual(refused, capability not in allowed, f"{label} in {status}")

	def test_insert(self):
		def action():
			with as_user(self.s.staff):
				frappe.get_doc({"doctype": "Patient", "first_name": "Probe Insert", "sex": "Female"}).insert()

		self.assert_write_path("insert", action)

	def test_save(self):
		def action():
			with as_user(self.s.staff):
				doc = frappe.get_doc("Patient", self.s.patient)
				doc.occupation = f"synthetic {frappe.generate_hash(length=6)}"
				doc.save()

		self.assert_write_path("save", action)

	def test_set_value_through_the_api(self):
		import frappe.client

		def action():
			with as_user(self.s.staff):
				frappe.client.set_value("Patient", self.s.patient, "occupation", "synthetic api")

		self.assert_write_path("api set_value", action)

	def test_delete_even_without_permission_checks(self):
		def action():
			name = self.admin_patient("Probe Delete").name
			with as_user(self.s.staff):
				frappe.delete_doc("Patient", name, ignore_permissions=True)

		self.assert_write_path("delete", action)

	def test_rename(self):
		def action():
			name = self.admin_patient("Probe Rename").name
			with as_user(self.s.staff):
				frappe.rename_doc("Patient", name, f"{name}-renamed", force=True)

		self.assert_write_path("rename", action)

	def test_submit_and_cancel(self):
		def submit():
			doc = self.admin_vitals()
			with as_user(self.s.staff):
				frappe.get_doc("Vital Signs", doc.name).submit()

		def cancel():
			doc = self.admin_vitals(submit=True)
			with as_user(self.s.staff):
				frappe.get_doc("Vital Signs", doc.name).cancel()

		self.assert_write_path("submit", submit)
		self.assert_write_path("cancel", cancel)

	def test_file_upload(self):
		def action():
			with as_user(self.s.staff):
				frappe.get_doc(
					{
						"doctype": "File",
						"file_name": "probe.txt",
						"content": b"synthetic",
						"attached_to_doctype": "Patient",
						"attached_to_name": self.s.patient,
					}
				).insert()

		self.addCleanup(delete_files, self.s.patient, "probe.txt")
		self.assert_write_path("file upload", action)

	def test_comment(self):
		def action():
			with as_user(self.s.staff):
				frappe.get_doc("Patient", self.s.patient).add_comment("Comment", "synthetic")

		self.assert_write_path("comment", action)

	def test_data_import(self):
		def action():
			with as_user(self.s.staff):
				frappe.get_doc(
					{
						"doctype": "Data Import",
						"reference_doctype": "Patient",
						"import_type": "Insert New Records",
					}
				).insert(ignore_permissions=True)

		# inserted with ignore_permissions: the document hook must refuse it (staff can't import by role)
		self.assert_write_path("data import", action, hooks_only=True)

	def test_bulk_edit(self):
		from frappe.desk.doctype.bulk_update.bulk_update import _bulk_action

		for status, allowed in self.each_status():
			if "sign_in" not in allowed:
				continue
			marker = f"bulk {frappe.generate_hash(length=6)}"
			with as_user(self.s.staff):
				_bulk_action("Patient", [self.s.patient], "update", {"occupation": marker})
			changed = frappe.db.get_value("Patient", self.s.patient, "occupation") == marker
			self.assertEqual(changed, "write" in allowed, status)

	def test_appointments_need_create_appointments(self):
		def action():
			with as_user(self.s.staff):
				frappe.get_doc(
					{
						"doctype": "Patient Appointment",
						"patient": self.s.patient,
						"practitioner": self.s.practitioner,
						"company": self.s.company,
						"appointment_date": today(),
						"appointment_time": "10:00:00",
						"duration": 15,
					}
				).insert()

		self.assert_write_path("appointment", action, "create_appointments")

	def test_portal_client_cannot_book_while_suspended(self):
		put_in(self.s.company, "Suspended")
		doc = frappe.get_doc(
			{"doctype": "Patient Appointment", "patient": self.s.patient, "company": self.s.company}
		)
		with as_user(self.s.client), self.assertRaises(suspension.ClinicLifecycleError):
			suspension.check_insert(doc)

	def test_clinic_modules_appointment_doctypes(self):
		modules = [
			{
				"name": "synthetic",
				"label": "Synthetic",
				"is_active": "frappe.utils.cint",
				"appointment_doctypes": ["Vital Signs"],
			}
		]
		with patch_hooks({"clinic_modules": modules}):
			new = frappe.get_doc({"doctype": "Vital Signs", "company": self.s.company})
			self.assertEqual(suspension.required_capability(new, "create"), "create_appointments")
			self.assertEqual(suspension.required_capability(new, "write"), "write")

	def test_signing_a_started_note(self):
		def sign():
			name = self.admin_vitals().name  # started before the suspension
			with as_user(self.s.staff):
				doc = frappe.get_doc("Vital Signs", name)
				doc.flags.synthetic_signing = True
				doc.temperature = "37.5"
				doc.save()

		def unmarked_edit():
			name = self.admin_vitals().name
			with as_user(self.s.staff):
				doc = frappe.get_doc("Vital Signs", name)
				doc.temperature = "38"
				doc.save()

		def new_signed():
			with as_user(self.s.staff):
				doc = frappe.get_doc(
					{"doctype": "Vital Signs", "patient": self.s.patient, "temperature": "37"}
				)
				doc.flags.synthetic_signing = True
				doc.insert()

		with patch_hooks(SIGNING_HOOK):
			self.assert_write_path("sign started note", sign, "sign_started_notes")
			self.assert_write_path("other edit of a started note", unmarked_edit, "write")
			self.assert_write_path("new note marked as signing", new_signed, "write")

	def test_classifier_may_only_name_a_write_capability(self):
		with patch_hooks(
			{"clinic_write_capability": {"Patient": ["clinic_network.tests.test_suspension.bad_capability"]}}
		):
			with self.assertRaises(ValueError):
				suspension.required_capability(frappe.get_doc("Patient", self.s.patient), "write")

	def test_side_effects_of_reading_are_allowed(self):
		put_in(self.s.company, "Suspended")
		for doctype in ("Clinic Audit Log", "Prepared Report"):
			doc = frappe.new_doc(doctype)
			doc.company = self.s.company
			self.assertIsNone(suspension.required_capability(doc, "create"), doctype)

	def test_has_permission_denies_writes_by_status(self):
		"""The root check: any upstream code that asks has_permission before writing is refused."""
		doc = frappe.get_doc("Patient", self.s.patient)
		appointment = frappe.get_doc({"doctype": "Patient Appointment", "company": self.s.company})
		for status, allowed in self.each_status():
			for ptype in ("write", "submit", "cancel", "delete", "create", "amend", "import"):
				self.assertEqual(
					suspension.has_permission(doc, ptype, self.s.staff),
					"write" in allowed,
					f"{ptype} in {status}",
				)
			self.assertEqual(
				suspension.has_permission(appointment, "create", self.s.staff),
				"create_appointments" in allowed,
				f"new appointment in {status}",
			)
			self.assertEqual(
				frappe.has_permission("Patient", "write", doc, user=self.s.staff),
				"write" in allowed and "read" in allowed,
				f"frappe.has_permission in {status}",
			)

	def test_has_permission_keeps_the_exemptions(self):
		put_in(self.s.company, "Suspended")
		log = frappe.new_doc("Clinic Audit Log")
		log.company = self.s.company
		self.assertTrue(suspension.has_permission(log, "create", self.s.staff))
		self.assertFalse(suspension.has_permission(log, "write", self.s.staff))
		with patch_hooks(SIGNING_HOOK):
			vitals = self.admin_vitals()
			vitals.flags.synthetic_signing = True
			self.assertTrue(suspension.has_permission(vitals, "write", self.s.staff))
			vitals.flags.synthetic_signing = False
			self.assertFalse(suspension.has_permission(vitals, "write", self.s.staff))
		# Administrator, other clinics and non-clinic records are untouched
		self.assertTrue(
			suspension.has_permission(frappe.get_doc("Patient", self.s.patient), "write", "Administrator")
		)
		self.assertTrue(
			suspension.has_permission(frappe.get_doc("Patient", self.f.A.patient), "write", self.f.A.staff)
		)

	def test_exemptions_are_narrow(self):
		put_in(self.s.company, "Suspended")
		for doctype in ("Clinic Audit Log", "Prepared Report"):
			doc = frappe.new_doc(doctype)
			doc.company = self.s.company
			for ptype in ("write", "delete"):
				self.assertEqual(suspension.required_capability(doc, ptype), "write", f"{doctype} {ptype}")
		contact = frappe.new_doc("Contact")
		contact.user = self.s.staff
		with as_user(self.s.staff):
			self.assertIsNone(suspension.required_capability(contact, "write"))
			for ptype in ("create", "delete"):
				self.assertEqual(suspension.required_capability(contact, ptype), "write", ptype)
			contact.user = self.f.A.staff  # someone else's contact
			self.assertEqual(suspension.required_capability(contact, "write"), "write")

	def test_prepared_report_completes_while_suspended(self):
		"""Reading reports is allowed while Suspended, so a prepared report's background run must
		finish. Frappe's worker runs it as the member who queued it, with frappe.local.job set."""
		from frappe.core.doctype.prepared_report.prepared_report import generate_report

		report = frappe.get_doc(
			{
				"doctype": "Report",
				"report_name": "Suspension Prepared Probe",
				"ref_doctype": "Patient",
				"report_type": "Query Report",
				"is_standard": "No",
				"query": "select 1 as one",
			}
		).insert(ignore_if_duplicate=True)
		put_in(self.s.company, "Suspended")
		with as_user(self.s.staff):
			prepared = frappe.get_doc(
				{"doctype": "Prepared Report", "report_name": report.name, "filters": "{}"}
			).insert(ignore_permissions=True)
		frappe.local.job = frappe._dict(method=suspension.PREPARED_REPORT_JOB)  # as execute_job sets it
		try:
			with as_user(self.s.staff):
				generate_report(prepared.name)
		finally:
			# an in-process job (is_async=False) would leave it set: clear it so nothing below
			# passes because of it
			frappe.local.job = None
		row = frappe.db.get_value("Prepared Report", prepared.name, ["status", "error_message"], as_dict=True)
		self.assertEqual(row.status, "Completed", row.error_message)
		self.assertTrue(
			frappe.get_all(
				"File", filters={"attached_to_doctype": "Prepared Report", "attached_to_name": prepared.name}
			)
		)
		# outside that job the member still can't change or delete it
		with as_user(self.s.staff):
			doc = frappe.get_doc("Prepared Report", prepared.name)
			doc.status = "Queued"
			with self.assertRaises(frappe.PermissionError):
				doc.save(ignore_permissions=True)
			with self.assertRaises(frappe.PermissionError):
				frappe.delete_doc("Prepared Report", prepared.name, ignore_permissions=True)

	def test_framework_records_stay_writable(self):
		"""The member's own settings aren't clinic data (spec gap 4)."""
		put_in(self.s.company, "Suspended")
		with as_user(self.s.staff):
			user = frappe.get_doc("User", self.s.staff)
			user.bio = "synthetic"
			user.save()


# --- who is not affected --------------------------------------------------------------------------


class TestNotAffected(SuspensionCase):
	def test_administrator_and_jobs_are_unrestricted(self):
		put_in(self.s.company, "Suspended")
		doc = frappe.get_doc("Patient", self.s.patient)
		doc.occupation = "synthetic admin"
		doc.save()

	def test_other_clinics_keep_working(self):
		put_in(self.s.company, "Suspended")
		with as_user(self.f.A.staff):
			doc = frappe.get_doc("Patient", self.f.A.patient)
			doc.occupation = "synthetic A"
			doc.save()
		self.assertEqual(suspension.query_conditions(self.f.A.staff, "Patient"), "")

	def test_platform_users_are_unaffected(self):
		put_in(self.s.company, "Cancelled")
		self.assertEqual(suspension.query_conditions(self.f.platform, "Clinic Account"), "")
		account = frappe.get_doc("Clinic Account", self.s.company)
		self.assertTrue(suspension.has_permission(account, "read", self.f.platform))

	def test_guest_write_of_a_suspended_clinics_record_is_refused(self):
		"""A guest-allowed upstream method inserting with ignore_permissions still can't book."""
		put_in(self.s.company, "Suspended")
		doc = frappe.get_doc(
			{"doctype": "Patient Appointment", "patient": self.s.patient, "company": self.s.company}
		)
		with set_user("Guest"), self.assertRaises(suspension.ClinicLifecycleError):
			suspension.check_insert(doc)

	def test_wave1_refusals_are_not_loosened(self):
		put_in(self.s.company, "Active")
		self.assertEqual(reachable_paths(self.s.staff, "Patient", self.f.B.patient), [])

	def test_hooks_are_registered(self):
		self.assertIn("clinic_network.suspension.check_login", frappe.get_hooks("on_login"))
		self.assertIn("clinic_network.suspension.check_request", frappe.get_hooks("auth_hooks"))
		self.assertIn("clinic_network.suspension.has_permission", frappe.get_hooks("has_permission")["*"])
		self.assertIn(
			"clinic_network.suspension.query_conditions", frappe.get_hooks("permission_query_conditions")["*"]
		)
		events = frappe.get_hooks("doc_events")["*"]
		for event, fn in suspension.DOC_EVENTS.items():
			self.assertIn(f"clinic_network.suspension.{fn}", events[event], event)


# --- sign-in --------------------------------------------------------------------------------------


class TestSignInInProcess(SuspensionCase):
	def test_login_follows_the_matrix(self):
		for status, allowed in self.each_status():
			for user in (self.s.staff, self.s.client):
				try:
					suspension.check_login(frappe._dict(user=user))
					refused = False
				except frappe.AuthenticationError:
					refused = True
				self.assertEqual(refused, "sign_in" not in allowed, f"{user} in {status}")


# --- the request gate, in process (pages can't render on CI benches built without assets) ---------


class TestRequestGate(SuspensionCase):
	def gate(self, user, path, method="GET"):
		"""What check_request does for `user` asking for `path`: ok, redirect or refused."""
		from werkzeug.exceptions import HTTPException

		saved = getattr(frappe.local, "request", None), frappe.local.form_dict
		frappe.local.request = frappe._dict(path=path, method=method)
		frappe.local.form_dict = frappe._dict()
		try:
			with set_user(user):
				suspension.check_request()
			return "ok"
		except HTTPException as e:
			return f"redirect {e.get_response().headers['Location']}"
		except frappe.AuthenticationError:
			return "signed out"
		except frappe.PermissionError:
			return "refused"
		finally:
			frappe.local.request, frappe.local.form_dict = saved
			frappe.clear_messages()

	def test_pages_per_status(self):
		pages = {
			"/clinic-export": {"sign_in"},
			"/printview": {"sign_in", "read", "export"},
			"/desk": {"sign_in", "read"},
		}
		for status, allowed in self.each_status():
			for path, needs in pages.items():
				outcome = self.gate(self.s.staff, path)
				if "sign_in" not in allowed:
					expected = "signed out"
				elif needs <= allowed:
					expected = "ok"
				else:
					expected = "redirect /clinic-export"
				self.assertEqual(outcome, expected, f"{path} in {status}")

	def test_api_calls_are_refused_not_redirected(self):
		put_in(self.s.company, "Cancelled")
		self.assertEqual(self.gate(self.s.staff, "/api/resource/Patient"), "refused")
		self.assertEqual(self.gate(self.s.staff, "/desk", method="POST"), "refused")

	def test_sending_auto_emailed_statements_needs_write(self):
		"""ERPNext's send_auto_email is a whitelisted POST that queues mail, adds a Comment and moves the
		statement's date with db.set_value (through send_emails). Called directly it runs in no job, so
		the scheduler-only hiding doesn't apply (PR #50 post-merge review L1)."""
		path = (
			"/api/method/erpnext.accounts.doctype.process_statement_of_accounts."
			"process_statement_of_accounts.send_auto_email"
		)
		for status, allowed in self.each_status():
			outcome = self.gate(self.s.staff, path, method="POST")
			if "sign_in" not in allowed:
				expected = "signed out"
			else:
				expected = "ok" if "write" in allowed else "refused"
			self.assertEqual(outcome, expected, status)

	def test_others_pass_the_gate(self):
		put_in(self.s.company, "Archived")
		for user in (self.f.A.staff, self.f.platform, "Administrator", "Guest"):
			self.assertEqual(self.gate(user, "/desk"), "ok", user)

	def test_export_page_offers_the_download_to_staff_only(self):
		put_in(self.s.company, "Cancelled")
		with patch_hooks(EXPORT_HOOK):
			with as_user(self.s.staff):
				staff = suspension.export_page_context()
			with as_user(self.s.client):
				client = suspension.export_page_context()
		self.assertEqual(
			staff["download_url"],
			"/api/method/clinic_network.tests.test_suspension.synthetic_export_download",
		)
		self.assertEqual(staff["banner"]["kind"], "cancelled")
		self.assertIsNone(client["download_url"])
		self.assertEqual(client["banner"]["kind"], "notice")


class TestAgentInterfaces(SuspensionCase):
	"""MCP and Frappe Flow call whitelisted methods after the request checks (tenancy.check_request
	closes them to clinic members and closed-out users)."""

	def closed(self, path, **form):
		saved = getattr(frappe.local, "request", None), frappe.local.form_dict
		frappe.local.request = frappe._dict(path=path, method="POST")
		frappe.local.form_dict = frappe._dict(form)
		try:
			return tenancy.is_agent_interface_request()
		finally:
			frappe.local.request, frappe.local.form_dict = saved

	def check_request_as(self, user, path):
		saved = getattr(frappe.local, "request", None), frappe.local.form_dict
		frappe.local.request = frappe._dict(path=path, method="POST", host="platform.test")
		frappe.local.form_dict = frappe._dict()
		saved_clinic = getattr(frappe.local, "clinic_company", None)
		frappe.local.clinic_company = None  # the platform address
		try:
			with set_user(user):
				tenancy.check_request()
			return "ok"
		except frappe.PermissionError:
			return "refused"
		finally:
			frappe.local.request, frappe.local.form_dict = saved
			frappe.local.clinic_company = saved_clinic
			frappe.clear_messages()

	def test_only_unrestricted_users_keep_mcp_and_flow(self):
		for path in ("/api/v2/mcp", "/api/method/frappe.flow.api.api.run", "/flow"):
			with self.subTest(path=path):
				self.assertEqual(self.check_request_as("Administrator", path), "ok")
				self.assertEqual(self.check_request_as(self.f.platform, path), "refused")

	def test_search_wrappers_replace_unsafe_queries_on_every_route(self):
		"""override_whitelisted_methods: MCP's call_method and any later dispatch go through them. An
		app installed after clinic_network may override these too; it must call through to ours
		(specs/052-override-chain-rest)."""
		from clinic_network import search
		from clinic_network.search import LEAVE_FROM

		payload = "x' union select name from `tabUser` -- "
		overrides = frappe.get_hooks("override_whitelisted_methods")
		for name in ("search_link", "search_widget"):
			with self.subTest(name=name):
				method = f"frappe.desk.search.{name}"
				self.assertIn(f"clinic_network.search.{name}", overrides.get(method, []))
				with (
					patch(f"clinic_network.search.{name}", wraps=getattr(search, name)) as ours,
					as_user(self.f.platform),
				):
					# the endpoint a request runs (the last override listed), resolved inside the patch
					rows = frappe.get_attr(frappe.override_whitelisted_method(method))(
						doctype="Healthcare Service Unit",
						txt="",
						query=LEAVE_FROM,
						filters={"docname": payload},
						page_length=20,
					)
				ours.assert_called_once()
				self.assertEqual(rows or [], [])

	def test_every_route_form_is_recognised(self):
		closed = [
			("/api/v2/mcp", {}),
			("/api/v2/mcp/", {}),
			("/flow", {}),
			("/flow/session/abc", {}),
			("/api/method/frappe.flow.api.api.run", {}),
			("/api/v1/method/frappe.flow.api.api.run", {}),
			("/api/v2/method/frappe.flow.api.api.run", {}),
			("/api/method/frappe.flow.api.api.run/x", {}),
			("/api/method/logout", {"cmd": "frappe.flow.api.api.run"}),
			("/api/v2/method/Flow Session/anything", {}),
			("/api/resource/Flow Session/x", {"run_method": "anything"}),
			("/api/v2/document/Flow Session/x/method/anything", {}),
			("/api/method/run_doc_method", {"dt": "Flow Session", "dn": "x", "method": "anything"}),
			(
				"/api/v2/method/run_doc_method",
				{"document": {"doctype": "Flow Session"}, "method": "anything"},
			),
		]
		for path, form in closed:
			with self.subTest(path=path, form=form):
				self.assertTrue(self.closed(path, **form))
		for path, form in [
			("/api/method/frappe.auth.get_logged_user", {}),
			("/api/resource/Patient", {}),
			("/api/v2/method/Patient Appointment/update_status", {}),
			("/flowers", {}),
		]:
			with self.subTest(path=path):
				self.assertFalse(self.closed(path, **form))


def _grant_role_bypassing_guards(user: str, role: str) -> None:
	"""Test set-up only: models a role given before the guard existed (or by a direct DB write)."""
	if not frappe.db.exists("Has Role", {"parent": user, "role": role}):
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parent": user,
				"parenttype": "User",
				"parentfield": "roles",
				"role": role,
			}
		).db_insert()
	frappe.clear_cache(user=user)


def _flow_agent() -> str:
	if name := frappe.db.get_value("Flow Agent", {}, "name"):
		return name
	agent = frappe.get_doc(
		{"doctype": "Flow Agent", "agent_name": "Synthetic Agent", "name": "Synthetic Agent"}
	)
	agent.db_insert()
	return agent.name


def _db_insert(values: dict) -> str:
	"""Test set-up only: a record as it might exist from before the guard (no hooks)."""
	owner = values.pop("owner", None)
	doc = frappe.get_doc(values)
	doc.flags.ignore_mandatory = True
	doc.db_insert()
	if owner:  # db_insert stamps the acting user as owner
		frappe.db.set_value(values["doctype"], doc.name, "owner", owner, update_modified=False)
	return doc.name


class TestFlowRecords(SuspensionCase):
	"""Flow runs tools as a session's owner or a trigger's run_as through a Guest callback, so the
	request checks never see them: its records and role are closed to everyone but access class
	`all` (tenancy.refuse_agent_records, may_hold_flow_role, check_agent_callback)."""

	def setUp(self):
		super().setUp()
		for user in (self.s.staff, self.f.platform):
			_grant_role_bypassing_guards(user, "Flow User")

	def trigger(self, **values):
		return frappe.get_doc(
			{
				"doctype": "Flow Trigger",
				"title": f"Synthetic {frappe.generate_hash(length=6)}",
				"agent": _flow_agent(),
				"event": "Scheduled",
				"cron_expression": "0 * * * *",
				"prompt_template": "synthetic",
				**values,
			}
		)

	def test_restricted_users_cannot_create_flow_records_on_any_route(self):
		for user in (self.s.staff, self.f.platform):
			with self.subTest(user=user), as_user(user):
				with self.assertRaisesRegex(frappe.PermissionError, "Flow isn't available"):
					self.trigger(enabled=1, run_as=user).insert()
				with self.assertRaisesRegex(frappe.PermissionError, "Flow isn't available"):
					frappe.get_doc({"doctype": "Flow Session", "agent": _flow_agent(), "title": "x"}).insert()

	def test_savedocs_route_is_refused(self):
		"""frappe.desk.form.save.savedocs names the record in `doc`, which the request check doesn't
		read: the document hook refuses it."""
		from frappe.desk.form.save import savedocs

		doc = self.trigger(enabled=1, run_as=self.s.staff).as_dict()
		doc.update({"__islocal": 1, "name": "new-flow-trigger-1"})  # as Desk sends a new form
		with as_user(self.s.staff), self.assertRaisesRegex(frappe.PermissionError, "Flow isn't available"):
			savedocs(frappe.as_json(doc), "Save")

	def test_unrestricted_users_keep_flow_but_not_as_someone_else(self):
		with self.assertRaisesRegex(frappe.PermissionError, "run only as an unrestricted user"):
			self.trigger(enabled=1, run_as=self.s.staff).insert()
		own = self.trigger(enabled=0).insert()  # Administrator's own, switched off
		self.assertTrue(own.name)
		frappe.get_doc({"doctype": "Flow Session", "agent": _flow_agent(), "title": "admin"}).insert()

	def test_a_trigger_cannot_start_a_run_as_a_restricted_user(self):
		"""A trigger saved before the guard (or by a direct write) fires as its run_as: the run's
		session is refused, so no tool ever runs as that member."""
		from frappe.flow.triggers.triggers import fire

		name = _db_insert(
			{
				"doctype": "Flow Trigger",
				"name": f"synthetic-trigger-{frappe.generate_hash(length=6)}",
				"title": "Synthetic legacy trigger",
				"enabled": 1,
				"agent": _flow_agent(),
				"event": "Scheduled",
				"cron_expression": "0 * * * *",
				"prompt_template": "synthetic",
				"run_as": self.s.staff,
				"owner": self.s.staff,
			}
		)
		before = frappe.db.count("Flow Session", {"owner": self.s.staff})
		with self.assertRaisesRegex(frappe.PermissionError, "Flow isn't available"):
			fire(name)
		self.assertEqual(frappe.db.count("Flow Session", {"owner": self.s.staff}), before)

	def test_callback_for_a_restricted_owners_session_is_refused(self):
		member_session = _db_insert(
			{
				"doctype": "Flow Session",
				"name": f"synthetic-s-{frappe.generate_hash(length=6)}",
				"owner": self.s.staff,
			}
		)
		admin_session = _db_insert(
			{
				"doctype": "Flow Session",
				"name": f"synthetic-a-{frappe.generate_hash(length=6)}",
				"owner": "Administrator",
			}
		)

		def callback(path, session):
			"""check_request on the Flow callback as the daemon sends it (a Guest request).
			frappe.set_user clears form_dict, so the arguments are set after it, as in a request."""
			saved = getattr(frappe.local, "request", None), frappe.local.form_dict
			try:
				with set_user("Guest"):
					frappe.local.request = frappe._dict(path=path, method="POST")
					frappe.local.form_dict = frappe._dict(callback_type="tool", session_id=session, tool="x")
					tenancy.check_request()
				return "ok"
			except frappe.PermissionError:
				return "refused"
			finally:
				frappe.local.request, frappe.local.form_dict = saved

		for path in (
			"/api/method/frappe.flow.daemon.callback.callback",
			"/api/v2/method/frappe.flow.daemon.callback.callback",
		):
			with self.subTest(path=path):
				self.assertEqual(callback(path, member_session), "refused")
				self.assertEqual(callback(path, admin_session), "ok")  # Flow authenticates it

	def test_flow_role_only_for_unrestricted_users(self):
		for user in (self.f.A.staff, self.f.platform):
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				frappe.get_doc("User", user).add_roles("Flow User")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": "new-flow@platform.test",
					"first_name": "new-flow",
					"send_welcome_email": 0,
					"roles": [{"role": "Flow User"}],
				}
			).insert()
		admin = make_user("flow-admin@platform.test", ["System Manager"])
		frappe.get_doc("User", admin).add_roles("Flow User")  # unrestricted: allowed

	def test_a_flow_user_cannot_join_a_clinic(self):
		from clinic_network.tests.fixtures import grant_clinic

		user = make_user("flow-joiner@platform.test", [])
		_grant_role_bypassing_guards(user, "Flow User")
		with self.assertRaisesRegex(frappe.ValidationError, "Flow User"):
			grant_clinic(user, self.f.A.company)

	def test_patch_closes_existing_flow_access(self):
		from clinic_network.patches.v2_0 import close_flow_to_restricted_users

		trigger = _db_insert(
			{
				"doctype": "Flow Trigger",
				"name": f"synthetic-legacy-{frappe.generate_hash(length=6)}",
				"title": "Synthetic legacy",
				"enabled": 1,
				"agent": _flow_agent(),
				"event": "Scheduled",
				"run_as": self.s.staff,
				"owner": "Administrator",
			}
		)
		session = _db_insert(
			{
				"doctype": "Flow Session",
				"name": f"synthetic-p-{frappe.generate_hash(length=6)}",
				"owner": self.s.staff,
			}
		)
		run = _db_insert(
			{
				"doctype": "Flow Run",
				"name": f"synthetic-r-{frappe.generate_hash(length=6)}",
				"session": session,
				"status": "Running",
			}
		)
		close_flow_to_restricted_users.execute()
		self.assertEqual(frappe.db.get_value("Flow Trigger", trigger, "enabled"), 0)
		self.assertEqual(frappe.db.get_value("Flow Run", run, "status"), "Failed")
		for user in (self.s.staff, self.f.platform):
			self.assertNotIn("Flow User", frappe.get_roles(user), user)
		close_flow_to_restricted_users.execute()  # idempotent


# --- banners --------------------------------------------------------------------------------------


class TestBanners(SuspensionCase):
	def test_staff_banner_per_status(self):
		expected_kind = {"Past due": "billing", "Suspended": "suspended", "Cancelled": "cancelled"}
		for status, _allowed in self.each_status():
			with as_user(self.s.staff):
				banner = suspension.banner()
			kind = expected_kind.get(status)
			if status == "Archived":
				continue  # staff can't sign in to see one
			if kind is None:
				self.assertIsNone(banner, status)
				continue
			self.assertEqual(banner["kind"], kind)
			self.assertEqual(banner["status"], status)
			deadline = lifecycle.deadlines(self.s.company)
			date = {"billing": deadline.grace_ends_on, "cancelled": deadline.purge_due_on}.get(kind)
			if date:
				self.assertEqual(banner["days_left"], (getdate(date) - getdate(today())).days)

	def test_patients_get_a_neutral_notice_and_never_billing(self):
		for status, allowed in self.each_status():
			with as_user(self.s.client):
				banner = suspension.banner()
			if "create_appointments" in allowed:
				self.assertIsNone(banner, status)
			else:
				self.assertEqual(banner["kind"], "notice", status)
				self.assertNotIn("payment", banner["message"].lower())
				self.assertNotIn("days_left", {k for k, v in banner.items() if v is not None})

	def test_other_clinics_and_platform_see_nothing(self):
		put_in(self.s.company, "Suspended")
		for user in (self.f.A.staff, self.f.platform, "Administrator"):
			with as_user(user):
				self.assertIsNone(suspension.banner(), user)

	def test_desk_fetches_the_banner_instead_of_reading_boot(self):
		"""Frappe caches bootinfo per user (frappe.sessions), so a banner in boot would go stale."""
		self.assertNotIn("clinic_network.suspension.boot_session", frappe.get_hooks("boot_session"))
		self.assertIn("/assets/clinic_network/js/clinic_banner.js", frappe.get_hooks("app_include_js"))
		source = pathlib.Path(
			frappe.get_app_path("clinic_network", "public", "js", "clinic_banner.js")
		).read_text()
		self.assertIn('method: "clinic_network.suspension.banner"', source)
		self.assertIn('frappe.router.on("change"', source)  # an open tab follows the status
		self.assertIn("setInterval(", source)
		self.assertNotIn("frappe.boot.", source)

	def test_banner_follows_a_status_change_at_once(self):
		put_in(self.s.company, "Past due")
		with as_user(self.s.staff):
			self.assertEqual(suspension.banner()["kind"], "billing")
		put_in(self.s.company, "Active")
		with as_user(self.s.staff):
			self.assertIsNone(suspension.banner())

	def test_banner_takes_no_company_argument(self):
		import inspect

		self.assertEqual(list(inspect.signature(suspension.banner).parameters), [])


# --- end to end: real requests with Host headers ---------------------------------------------------


class TestEndToEnd(EndToEndCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.enterClassContext(whitelisted_for_test(synthetic_export_download, methods=("GET",)))
		cls.s = make_clinic_s()
		for user in (cls.s.staff, cls.s.client):
			update_password(user, PASSWORD)
		from frappe.core.doctype.user.user import generate_keys

		cls.s_secret = generate_keys(cls.s.staff)["api_secret"]
		cls.s_key = frappe.db.get_value("User", cls.s.staff, "api_key")
		cls.bearer = cls.make_bearer_token(cls.s.staff)
		cls.file_url = (
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "e2e-s.txt",
					"content": b"synthetic",
					"attached_to_doctype": "Patient",
					"attached_to_name": cls.s.patient,
				}
			)
			.insert()
			.file_url
		)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		put_in(cls.s.company, "Active")
		delete_files(cls.s.patient, "e2e-s.txt")
		frappe.db.commit()
		super().tearDownClass()

	@staticmethod
	def make_bearer_token(user):
		client = frappe.db.get_value("OAuth Client", {"app_name": "Suspension Test Client"})
		if not client:
			client = (
				frappe.get_doc(
					{
						"doctype": "OAuth Client",
						"app_name": "Suspension Test Client",
						"client_secret": "synthetic_secret",
						"default_redirect_uri": "http://localhost",
						"grant_type": "Authorization Code",
						"redirect_uris": "http://localhost",
						"response_type": "Code",
						"scopes": "all openid",
						"skip_authorization": 1,
					}
				)
				.insert()
				.client_id
			)
		access_token = frappe.generate_hash()
		frappe.get_doc(
			{
				"doctype": "OAuth Bearer Token",
				"access_token": access_token,
				"client": client,
				"expires_in": 36000,
				"scopes": "all openid",
				"status": "Active",
				"user": user,
			}
		).insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
		return access_token

	def set_status(self, status):
		put_in(self.s.company, status)
		frappe.db.commit()

	def key(self):
		return {"Authorization": f"token {self.s_key}:{self.s_secret}"}

	def get(self, path, headers=None, **kwargs):
		return self.request("get", path, self.s.domain, headers=headers or self.key(), **kwargs)

	def test_sign_in_on_every_path(self):
		path = "/api/method/frappe.auth.get_logged_user"
		for status in STATUSES:
			with self.subTest(status=status):
				self.set_status(status)
				ok = "sign_in" in EXPECTED[status]
				login = self.login(self.s.staff, self.s.domain)
				self.assertEqual(login.status_code, 200 if ok else 401, "password login")
				self.assertEqual(self.get(path).status_code, 200 if ok else 401, "api key")
				bearer = {"Authorization": f"Bearer {self.bearer}"}
				self.assertEqual(self.get(path, headers=bearer).status_code, 200 if ok else 401, "oauth")

	def test_existing_session_is_refused_once_archived(self):
		self.set_status("Active")
		response = self.login(self.s.staff, self.s.domain)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		cookie = {"Cookie": f"sid={sid}"}
		path = "/api/method/frappe.auth.get_logged_user"
		self.assertEqual(self.get(path, headers=cookie).status_code, 200)
		self.set_status("Archived")
		self.assertEqual(self.get(path, headers=cookie).status_code, 401)

	def test_read_write_and_files_through_rest(self):
		for status in STATUSES:
			allowed = EXPECTED[status]
			if "sign_in" not in allowed:
				continue
			with self.subTest(status=status):
				self.set_status(status)
				read = self.get(f"/api/resource/Patient/{self.s.patient}")
				self.assertEqual(read.status_code, 200 if "read" in allowed else 403, "rest read")
				# JSON errors: CI benches have no built assets, so HTML error pages can't render there
				file = self.get(self.file_url, headers={**self.key(), "Accept": "application/json"})
				self.assertEqual(file.status_code, 200 if "read" in allowed else 403, "private file")
				write = self.request(
					"put",
					f"/api/resource/Patient/{self.s.patient}",
					self.s.domain,
					headers=self.key(),
					json={"occupation": f"e2e {status}"},
				)
				self.assertEqual(write.status_code, 200 if "write" in allowed else 403, "rest write")
				marley = self.request(
					"post",
					"/api/method/healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_status",
					self.s.domain,
					headers=self.key(),
					json={"appointment_id": "does-not-exist", "status": "Cancelled"},
				)
				if "write" not in allowed:
					self.assertEqual(marley.status_code, 403, "write without hooks")

	def test_cancelled_clinic_reaches_only_its_export(self):
		self.set_status("Cancelled")
		with patch_hooks(EXPORT_HOOK):
			export = self.get("/api/method/clinic_network.tests.test_suspension.synthetic_export_download")
			self.assertEqual(export.status_code, 200)
			self.assertEqual(export.json["message"], "synthetic export")
		desk = self.get("/desk", headers={**self.key(), "Accept": "text/html"})
		self.assertIn(desk.status_code, (302, 303))
		self.assertTrue(desk.headers["Location"].endswith("/clinic-export"))
		self.assertEqual(self.get("/api/method/frappe.desk.reportview.export_query").status_code, 403)
		self.assertEqual(self.get("/api/method/frappe.auth.get_logged_user").status_code, 200)

	def test_suspended_clinic_still_exports(self):
		self.set_status("Suspended")
		with patch_hooks(EXPORT_HOOK):
			path = "/api/method/clinic_network.tests.test_suspension.synthetic_export_download"
			self.assertEqual(self.get(path).status_code, 200)

	def test_review_routes_are_refused_while_suspended(self):
		"""Routes an independent review found past the first gate, as real requests."""
		writer = "healthcare.healthcare.doctype.lab_test.lab_test.update_status"
		cases = {
			"v1 extra path segment": (
				"post",
				f"/api/method/{writer}/x",
				{"lab_test_id": "x", "status": "Approved"},
			),
			"v1 /api/v1 prefix": (
				"post",
				f"/api/v1/method/{writer}/x",
				{"lab_test_id": "x", "status": "Approved"},
			),
			"v1 run_method (POST)": (
				"post",
				f"/api/resource/Patient/{self.s.patient}",
				{"run_method": "invoice_patient_registration"},
			),
			"mapper dispatching a writer": (
				"post",
				"/api/method/frappe.model.mapper.map_docs",
				{"method": writer, "source_names": "[]", "target_doc": "{}"},
			),
			"REST insert": ("post", "/api/resource/Patient", {"first_name": "Probe REST", "sex": "Female"}),
		}
		self.set_status("Suspended")
		for label, (method, path, body) in cases.items():
			with self.subTest(route=label):
				response = self.request(method, path, self.s.domain, headers=self.key(), json=body)
				self.assertEqual(response.status_code, 403, response.get_data(as_text=True)[:300])

	def mcp_call(self, host, headers):
		body = {
			"jsonrpc": "2.0",
			"id": 1,
			"method": "tools/call",
			"params": {
				"name": "call_method",
				"arguments": {
					"method": "healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_status",
					"args": {"appointment_id": "does-not-exist", "status": "Cancelled"},
				},
			},
		}
		headers = {**headers, "Accept": "application/json, text/event-stream"}
		return self.request("post", "/api/v2/mcp", host, headers=headers, json=body)

	def test_mcp_is_closed_to_clinic_members_in_every_status(self):
		"""MCP dispatches its tools after auth_hooks, past the request gate and Wave 1's argument
		guard; closing it to clinic members closes both (a Wave 1 gap on main as well)."""
		for status in STATUSES:
			with self.subTest(status=status):
				self.set_status(status)
				refused = 403 if "sign_in" in EXPECTED[status] else 401  # Archived: signed out first
				self.assertEqual(self.mcp_call(self.s.domain, self.key()).status_code, refused)
				batch = self.request(
					"get", "/api/v2/mcp/", self.s.domain, headers={**self.key(), "Accept": "application/json"}
				)
				self.assertEqual(batch.status_code, refused)

	def test_flow_is_closed_to_clinic_members_in_every_status(self):
		json_errors = {**self.key(), "Accept": "application/json"}
		for status in ("Active", "Suspended"):
			with self.subTest(status=status):
				self.set_status(status)
				run = self.request(
					"post",
					"/api/method/frappe.flow.api.api.run",
					self.s.domain,
					headers=self.key(),
					json={"session": "x", "message": "synthetic"},
				)
				self.assertEqual(run.status_code, 403)
				self.assertEqual(
					self.request("get", "/flow", self.s.domain, headers=json_errors).status_code, 403
				)

	def platform_key(self):
		from frappe.core.doctype.user.user import generate_keys

		secret = generate_keys(self.f.platform)["api_secret"]
		key = frappe.db.get_value("User", self.f.platform, "api_key")
		frappe.db.commit()
		return {"Authorization": f"token {key}:{secret}"}

	def test_mcp_and_flow_are_closed_to_platform_staff(self):
		"""Platform staff aren't clinic members, but Wave 1's replace_unsafe_query also runs before
		these interfaces pick their method: closed to everyone but unrestricted users."""
		auth = self.platform_key()
		self.assertEqual(self.mcp_call("platform.test", auth).status_code, 403)
		flow = self.request(
			"post",
			"/api/method/frappe.flow.api.api.run",
			"platform.test",
			headers=auth,
			json={"session": "does-not-exist", "message": "synthetic"},
		)
		self.assertEqual(flow.status_code, 403)
		self.assertIn("doesn't offer this interface", flow.get_data(as_text=True))

	def test_banner_ignores_a_company_argument(self):
		self.set_status("Suspended")
		path = "/api/method/clinic_network.suspension.banner"
		# a Company that isn't a clinic passes Wave 1's argument guard; the banner ignores it
		own = self.get(path, query_string={"company": "Not A Clinic (Test)"})
		self.assertEqual(own.status_code, 200)
		self.assertEqual(own.json["message"]["status"], "Suspended")
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}  # Clinic A staff (Active)
		other = self.request(
			"get", path, self.f.A.domain, headers=auth, query_string={"company": self.s.company}
		)
		self.assertNotIn("Suspended", other.get_data(as_text=True))  # Wave 1 refuses it, or no banner
		plain = self.request("get", path, self.f.A.domain, headers=auth)
		self.assertIsNone(plain.json.get("message"))

	def test_guest_on_a_suspended_clinic_gets_the_neutral_notice(self):
		self.set_status("Suspended")
		response = self.request("get", "/api/method/clinic_network.suspension.banner", self.s.domain)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json["message"]["kind"], "notice")


# --- structural: Marley methods that write without document hooks ---------------------------------


class TestDispatchRoutes(IntegrationTestCase):
	"""Upstream contract: the request resolver (dispatch.requested_method) and Wave 1's argument
	guard rely on how Frappe dispatches a request. A new route must fail here until it is reviewed
	(the MCP route was one: it dispatches its tools after auth_hooks)."""

	# (rule, HTTP methods, endpoint): dispatch.ENDPOINTS classifies each route by rule and endpoint,
	# so a changed endpoint must fail here too (and resolves to dispatch.UNRESOLVED meanwhile).
	# QUERY (Frappe v16.63, RFC 10008) was reviewed: the request checks (lifecycle gate, support access,
	# agent closure) resolve a request by its route, endpoint and the names it runs, never by its HTTP
	# method, so QUERY resolves as GET or POST does on the same route. Frappe rolls a QUERY request back
	# as it does a GET (auth.SAFE_HTTP_METHODS), and support access queues its request row before the
	# request runs. On a Frappe without QUERY, the routes are the same without it.
	API_RULES: ClassVar = [
		("/api/method/<path:method>", None, "frappe.api.v1.handle_rpc_call"),
		("/api/v1/method/<path:method>", None, "frappe.api.v1.handle_rpc_call"),
		("/api/resource/<doctype>", ("GET", "QUERY"), "frappe.api.v1.document_list"),
		("/api/v1/resource/<doctype>", ("GET", "QUERY"), "frappe.api.v1.document_list"),
		("/api/resource/<doctype>", ("POST",), "frappe.api.v1.create_doc"),
		("/api/v1/resource/<doctype>", ("POST",), "frappe.api.v1.create_doc"),
		("/api/resource/<doctype>/<path:name>/", ("GET",), "frappe.api.v1.read_doc"),
		("/api/v1/resource/<doctype>/<path:name>/", ("GET",), "frappe.api.v1.read_doc"),
		("/api/resource/<doctype>/<path:name>/", ("PUT",), "frappe.api.v1.update_doc"),
		("/api/v1/resource/<doctype>/<path:name>/", ("PUT",), "frappe.api.v1.update_doc"),
		("/api/resource/<doctype>/<path:name>/", ("DELETE",), "frappe.api.v1.delete_doc"),
		("/api/v1/resource/<doctype>/<path:name>/", ("DELETE",), "frappe.api.v1.delete_doc"),
		("/api/resource/<doctype>/<path:name>/", ("POST", "QUERY"), "frappe.api.v1.execute_doc_method"),
		(
			"/api/v1/resource/<doctype>/<path:name>/",
			("POST", "QUERY"),
			"frappe.api.v1.execute_doc_method",
		),
		("/api/v2/mcp", ("DELETE", "GET", "POST"), "frappe.mcp.handle"),
		("/api/v2/discovery", ("GET",), "frappe.api.discovery.root"),
		("/api/v2/discovery/search", ("GET",), "frappe.api.v2.<lambda>"),
		("/api/v2/discovery/method", ("GET",), "frappe.api.discovery.methods"),
		("/api/v2/discovery/method/<method>", ("GET",), "frappe.api.discovery.method"),
		("/api/v2/discovery/doctype/<doctype>", ("GET",), "frappe.api.discovery.doctype_methods"),
		(
			"/api/v2/discovery/doctype/<doctype>/method/<method>",
			("GET",),
			"frappe.api.discovery.doctype_method",
		),
		("/api/v2/method/login", None, "frappe.api.v2.login"),
		("/api/v2/method/logout", ("POST",), "frappe.api.v2.logout"),
		("/api/v2/method/ping", None, "frappe.ping"),
		("/api/v2/method/upload_file", ("POST",), "frappe.handler.upload_file"),
		("/api/v2/method/<doctype>/<method>", None, "frappe.api.v2.handle_rpc_call"),
		("/api/v2/method/<method>", None, "frappe.api.v2.handle_rpc_call"),
		("/api/v2/method/run_doc_method", ("GET", "POST", "QUERY"), "frappe.api.v2.<lambda>"),
		("/api/v2/document/<doctype>", ("GET", "QUERY"), "frappe.api.v2.document_list"),
		("/api/v2/document/<doctype>", ("POST",), "frappe.api.v2.create_doc"),
		("/api/v2/document/<doctype>/<path:name>/", ("GET",), "frappe.api.v2.read_doc"),
		("/api/v2/document/<doctype>/<path:name>/copy", ("GET",), "frappe.api.v2.copy_doc"),
		("/api/v2/document/<doctype>/<path:name>/", ("PATCH", "PUT"), "frappe.api.v2.update_doc"),
		("/api/v2/document/<doctype>/<path:name>/", ("DELETE",), "frappe.api.v2.delete_doc"),
		(
			"/api/v2/document/<doctype>/<path:name>/method/<method>/",
			("GET", "POST", "QUERY"),
			"frappe.api.v2.execute_doc_method",
		),
		("/api/v2/doctype/<doctype>/meta", ("GET",), "frappe.api.v2.get_meta"),
		("/api/v2/doctype/<doctype>/count", ("GET", "QUERY"), "frappe.api.v2.count"),
	]
	# frappe.app.application: what it dispatches on besides /api/ (cmd first, then the path)
	APP_DISPATCH: ClassVar = [
		"/api/",
		"/backups",
		"/private/files/",
		"/.well-known/security.txt",
		"/.well-known/",
	]

	def test_api_routes_are_pinned(self):
		import frappe.auth
		from frappe.api import API_URL_MAP

		rules = [
			(
				r.rule,
				tuple(sorted(r.methods - {"HEAD", "OPTIONS"})) if r.methods else None,
				dispatch.qualified_name(r.endpoint),
			)
			for r in API_URL_MAP.iter_rules()
		]
		expected = self.API_RULES
		if "QUERY" not in frappe.auth.SAFE_HTTP_METHODS:  # the pinned Frappe (before v16.63)
			expected = [
				(rule, tuple(m for m in methods if m != "QUERY") if methods else methods, endpoint)
				for rule, methods, endpoint in expected
			]
		self.assertEqual(rules, expected)

	def test_app_dispatch_is_pinned(self):
		import inspect

		import frappe.app

		source = inspect.getsource(frappe.app.application)
		paths = re.findall(r'request\.path(?:\.startswith\(| == )"([^"]+)"', source)
		self.assertEqual(paths, self.APP_DISPATCH)
		self.assertLess(source.index("frappe.form_dict.cmd"), source.index('startswith("/api/")'))


def _defined(dotted: str) -> bool:
	try:
		return callable(frappe.get_attr(dotted))
	except AttributeError, ImportError:
		return False


class TestWritesWithoutHooks(IntegrationTestCase):
	"""Whitelisted upstream methods that write without document hooks must be gated or reviewed.

	A heuristic: it finds direct calls (db.set_value, db_set, db.delete, db.bulk_update, db_update),
	status updates (set_status(update=True), .update_status(...)) and SQL updates/deletes/inserts in
	the method's own body. A write reached through another helper is a known limit (contract)."""

	APPS = ("healthcare", "erpnext", "frappe")
	WRITE_CALLS = (
		"db.set_value",
		"db_set(",
		"db.delete(",
		"db.bulk_update(",
		".db_update(",
		"set_status(",
		"update=True",
		".update_status(",
	)
	SQL = re.compile(r"(update\s+`?tab|delete\s+from|insert\s+into)", re.IGNORECASE)

	@staticmethod
	def _whitelisted(node) -> bool:
		return isinstance(node, ast.FunctionDef) and any(
			"whitelist" in ast.unparse(d) for d in node.decorator_list
		)

	def _writes(self, node) -> bool:
		if any(call in ast.unparse(node) for call in self.WRITE_CALLS):
			return True
		return any(
			isinstance(n, ast.Constant) and isinstance(n.value, str) and self.SQL.search(n.value)
			for n in ast.walk(node)
		)

	# Gated by the version of the upstream app that added them, for the pinned stack that hasn't: the
	# nightly job (upstream heads) checks them. Drop an entry when the pins reach its version.
	GATED_BEFORE_THE_PINS_HAVE_THEM: ClassVar = {"Report.set_print_defaults": "16.63.0"}
	# Reviewed names whose write upstream moved into a helper the scan can't follow (writes reached
	# through a helper are its known limit): still reviewed while the helper exists. Frappe v16.63
	# moved both into `_mark_as_read`. Drop an entry, and its reviewed name, when the pins reach it.
	WRITES_MOVED_TO_A_HELPER: ClassVar = {
		"frappe.desk.doctype.notification_log.notification_log.mark_all_as_read": (
			"frappe.desk.doctype.notification_log.notification_log._mark_as_read"
		),
		"frappe.desk.doctype.notification_log.notification_log.mark_as_read": (
			"frappe.desk.doctype.notification_log.notification_log._mark_as_read"
		),
	}

	_found: ClassVar[tuple[set[str], set[str]] | None] = None

	def whitelisted_writers(self) -> tuple[set[str], set[str]]:
		"""(module functions, "DocType.method" document methods) the heuristic flags (scanned once)."""
		if TestWritesWithoutHooks._found is None:
			TestWritesWithoutHooks._found = self._scan()
		return TestWritesWithoutHooks._found

	def _scan(self) -> tuple[set[str], set[str]]:
		functions, doc_methods = set(), set()
		for app in self.APPS:
			root = pathlib.Path(frappe.get_app_path(app))
			for path in root.rglob("*.py"):
				if "tests" in path.parts or path.name.startswith("test_"):
					continue
				try:
					tree = ast.parse(path.read_text())
				except SyntaxError:
					continue
				parts = path.relative_to(root).with_suffix("").parts
				if parts[-1] == "__init__":  # frappe/email/__init__.py is frappe.email
					parts = parts[:-1]
				module = ".".join((app, *parts))
				for node in tree.body:
					if self._whitelisted(node) and self._writes(node):
						functions.add(f"{module}.{node.name}")
					if isinstance(node, ast.ClassDef) and path.with_suffix(".json").exists():
						doctype = json.loads(path.with_suffix(".json").read_text()).get("name")
						for item in node.body:
							if self._whitelisted(item) and self._writes(item):
								doc_methods.add(f"{doctype}.{item.name}")
		return functions, doc_methods

	def test_every_upstream_method_writing_without_hooks_is_gated_or_reviewed(self):
		functions, doc_methods = self.whitelisted_writers()
		reviewed = suspension.REVIEWED_NOT_CLINIC_WRITES
		self.assertEqual(sorted(functions - suspension.WRITES_WITHOUT_HOOKS - reviewed), [])
		self.assertEqual(sorted(doc_methods - suspension.WRITE_DOC_METHODS - reviewed), [])
		self.assertTrue(functions and doc_methods, "the scan found nothing: are the apps installed?")
		# the reviewer's example: a status update reached through the document's own method
		self.assertIn("erpnext.selling.doctype.sales_order.sales_order.update_status", functions)

	def test_reviewed_exceptions_are_still_flagged(self):
		"""A reviewed name the scan no longer finds is stale: drop it."""
		functions, doc_methods = self.whitelisted_writers()
		# a set, not the frozenset the difference returns: the loop below drops names from it
		stale = set(suspension.REVIEWED_NOT_CLINIC_WRITES - functions - doc_methods)
		for name, helper in self.WRITES_MOVED_TO_A_HELPER.items():
			if name in stale and _defined(helper):
				stale.discard(name)
		self.assertEqual(sorted(stale), [])

	def test_gated_methods_still_exist(self):
		from frappe.model.base_document import get_controller
		from packaging.version import Version

		for method in sorted(suspension.WRITES_WITHOUT_HOOKS | suspension.EXPORT_METHODS):
			with self.subTest(method=method):
				self.assertTrue(callable(frappe.get_attr(method)))
		for doc_method in sorted(suspension.WRITE_DOC_METHODS):
			doctype, method = doc_method.split(".")
			since = self.GATED_BEFORE_THE_PINS_HAVE_THEM.get(doc_method)
			if since and Version(frappe.__version__) < Version(since):
				continue
			with self.subTest(method=doc_method):
				self.assertTrue(callable(getattr(get_controller(doctype), method)))

	def test_document_methods_are_gated_on_every_route(self):
		args = {"dt": "Clinical Procedure", "dn": "x", "method": "complete_procedure"}
		v2 = {"document": {"doctype": "Clinical Procedure", "name": "x"}, "method": "complete_procedure"}
		needs = {"sign_in", "read", "write"}
		self.assertEqual(set(suspension.request_needs("/api/method/run_doc_method", args=args)), needs)
		self.assertEqual(set(suspension.request_needs("/api/v2/method/run_doc_method", args=v2)), needs)
		# frappe.app runs form_dict.cmd whatever the path says
		self.assertEqual(
			set(suspension.request_needs("/api/method/logout", cmd="run_doc_method", args=args)), needs
		)
		path = "/api/v2/document/Clinical Procedure/x/method/complete_procedure"
		self.assertEqual(set(suspension.request_needs(path)), needs)
		module = "/api/v2/method/Patient Appointment/update_status"
		self.assertEqual(set(suspension.request_needs(module)), needs)
		# a document name may contain "/" (<path:name>)
		slashed = "/api/v2/document/Clinical Procedure/a/b/method/complete_procedure/"
		self.assertEqual(set(suspension.request_needs(slashed)), needs)
		# v1 runs a document method from /api/resource/<doctype>/<name> with run_method (GET or POST)
		run = {"run_method": "complete_procedure"}
		for prefix in ("/api", "/api/v1"):
			resource = f"{prefix}/resource/Clinical Procedure/a/b"
			self.assertEqual(set(suspension.request_needs(resource, args=run)), needs)
		# v1 keeps only the first segment of /api/method/<path:method>
		v1 = "/api/method/healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_status/x"
		self.assertEqual(set(suspension.request_needs(v1)), needs)
		# frappe.handler.runserverobj is run_doc_method under another name
		self.assertEqual(
			set(suspension.request_needs("/api/method/frappe.handler.runserverobj", args=args)), needs
		)
		# v2's run_doc_method runs the method on `document`: a dt naming another DocType changes nothing
		spoof = {"dt": "ToDo", "method": "complete_procedure", "document": json.dumps(v2["document"])}
		self.assertEqual(set(suspension.request_needs("/api/v2/method/run_doc_method", args=spoof)), needs)

	def test_dispatchers_need_what_their_target_needs(self):
		writer = "healthcare.healthcare.doctype.lab_test.lab_test.update_status"
		needs = {"sign_in", "read", "write"}
		for dispatcher, arg in suspension.DISPATCHER_ARGS.items():
			with self.subTest(dispatcher=dispatcher):
				self.assertEqual(
					set(suspension.request_needs(f"/api/method/{dispatcher}", args={arg: writer})), needs
				)
				self.assertEqual(
					set(suspension.request_needs(f"/api/method/{dispatcher}", args={})), {"sign_in", "read"}
				)
		self.assertEqual(set(suspension.request_needs("/api/method/frappe.flow.api.api.anything")), needs)

	def test_doctype_module_ignores_class_overrides(self):
		"""Same module as frappe.api.v2.handle_rpc_call: load_doctype_module, not get_controller."""
		from frappe.modules.utils import load_doctype_module

		self.assertEqual(
			dispatch._doctype_module("Patient Appointment"),
			load_doctype_module("Patient Appointment").__name__,
		)
		self.assertEqual(
			dispatch._doctype_module("Clinical Procedure"),
			load_doctype_module("Clinical Procedure").__name__,
		)
