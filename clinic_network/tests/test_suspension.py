"""Suspension and banners: the capability matrix enforced on every path (spec 3.6, 12 Phase 2;
specs/005-suspension). Tests first (constitution V); expected outcomes come from the harness's
copy of spec 3.6, never from lifecycle.py.
"""

import ast
import json
import pathlib

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import patch_hooks, set_user
from frappe.utils import getdate, today
from frappe.utils.password import update_password

from clinic_network import lifecycle, suspension, tenancy
from clinic_network.tests.fixtures import make_two_clinics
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


@frappe.whitelist(methods=["GET"])
def synthetic_export_download():
	"""Stands in for the export task's download (B1)."""
	return "synthetic export"


EXPORT_HOOK = {"clinic_export_methods": ["clinic_network.tests.test_suspension.synthetic_export_download"]}
# Vital Signs stands in for a clinical app's note: a draft that exists can be "signed".
SIGNING_HOOK = {
	"clinic_write_capability": {"Vital Signs": ["clinic_network.tests.test_suspension.signing_capability"]}
}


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
	def assert_write_path(self, label, action, capability="write"):
		for status, allowed in self.each_status():
			if "sign_in" not in allowed:
				continue  # can't act at all; sign-in is tested end to end
			refused = lifecycle_refused(action)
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

		self.assert_write_path("data import", action)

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

	def test_boot_carries_the_banner(self):
		put_in(self.s.company, "Past due")
		boot = frappe._dict()
		with as_user(self.s.staff):
			suspension.boot_session(boot)
		self.assertEqual(boot.clinic_banner["kind"], "billing")

	def test_banner_takes_no_company_argument(self):
		import inspect

		self.assertEqual(list(inspect.signature(suspension.banner).parameters), [])


# --- end to end: real requests with Host headers ---------------------------------------------------


class TestEndToEnd(EndToEndCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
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


class TestWritesWithoutHooks(IntegrationTestCase):
	WRITE_CALLS = ("db.set_value", "db_set(", "db.delete(", "db.bulk_update(")

	@staticmethod
	def _whitelisted(node) -> bool:
		return isinstance(node, ast.FunctionDef) and any(
			"whitelist" in ast.unparse(d) for d in node.decorator_list
		)

	def _writes(self, node) -> bool:
		body = ast.unparse(node)
		return any(call in body for call in self.WRITE_CALLS)

	def whitelisted_writers(self) -> tuple[set[str], set[str]]:
		"""(module functions, "DocType.method" document methods) of Marley that are whitelisted and
		write with db.set_value / db_set / db.delete, which fire no document hooks."""
		root = pathlib.Path(frappe.get_app_path("healthcare"))
		functions, doc_methods = set(), set()
		for path in root.rglob("*.py"):
			if "tests" in path.parts or path.name.startswith("test_"):
				continue
			try:
				tree = ast.parse(path.read_text())
			except SyntaxError:
				continue
			module = "healthcare." + ".".join(path.relative_to(root).with_suffix("").parts)
			for node in tree.body:
				if self._whitelisted(node) and self._writes(node):
					functions.add(f"{module}.{node.name}")
				if isinstance(node, ast.ClassDef) and path.with_suffix(".json").exists():
					doctype = json.loads(path.with_suffix(".json").read_text()).get("name")
					for item in node.body:
						if self._whitelisted(item) and self._writes(item):
							doc_methods.add(f"{doctype}.{item.name}")
		return functions, doc_methods

	def test_every_marley_method_writing_without_hooks_is_gated_or_reviewed(self):
		functions, doc_methods = self.whitelisted_writers()
		reviewed = suspension.REVIEWED_NOT_CLINIC_WRITES
		self.assertEqual(sorted(functions - suspension.WRITES_WITHOUT_HOOKS - reviewed), [])
		self.assertEqual(sorted(doc_methods - suspension.WRITE_DOC_METHODS - reviewed), [])
		self.assertTrue(functions and doc_methods, "the scan found nothing: is Marley installed?")

	def test_gated_methods_still_exist(self):
		for method in sorted(suspension.WRITES_WITHOUT_HOOKS | suspension.EXPORT_METHODS):
			with self.subTest(method=method):
				self.assertTrue(callable(frappe.get_attr(method)))
		for doc_method in sorted(suspension.WRITE_DOC_METHODS):
			doctype, method = doc_method.split(".")
			with self.subTest(method=doc_method):
				from frappe.model.base_document import get_controller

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
