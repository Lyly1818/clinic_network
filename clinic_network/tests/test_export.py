"""Per-clinic export, patient export and purge notices (spec 3.5, 3.6, 7, 11, 12 Phase 2;
specs/006-export-purge US1-US3).

Written before clinic_network.data.export existed. Two clinics: Clinic A's export must hold every
one of A's records and none of B's (spec 12 Phase 2).
"""

import csv
import io
import json
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time, patch_hooks
from frappe.utils import add_days, getdate, today

from clinic_network import api, data, lifecycle, suspension, tenancy
from clinic_network.classification import clinic_scope
from clinic_network.data import export, notices
from clinic_network.tests.data_helpers import (
	attach_file,
	make_admin,
	no_commits,
	on_host,
	read_zip,
	throwaway_clinic,
	zip_records,
)
from clinic_network.tests.fixtures import ensure_master_key, make_two_clinics

SECRET_A = "synthetic secret of clinic A"
SECRET_B = "synthetic secret of clinic B"


class ExportTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		cls.admin = {key: make_admin(key, cls.f[key].company) for key in ("A", "B")}
		for key, secret in (("A", SECRET_A), ("B", SECRET_B)):
			clinic = cls.f[key]
			ciphertext = api.encrypt(secret, clinic.company)
			frappe.db.set_value("Patient", clinic.patient, "patient_details", ciphertext)
			attach_file("Patient", clinic.patient, f"note-{key}.txt", f"synthetic file {key}".encode())
		tenancy.clear_membership_cache()

	def export_as_admin(self, key="A") -> frappe._dict:
		with on_host(self.f[key].company, self.admin[key]):
			name = export.request_export()
		export.run_export(name)
		return frappe._dict(frappe.get_doc("Clinic Data Export", name).as_dict())

	def expected(self, company) -> dict[str, set[str]]:
		out = {}
		for dt in data.clinic_doctypes():
			names = set(frappe.get_all(dt, filters={"company": company}, pluck="name"))
			if names:
				out[dt] = names
		return out


class TestClinicExport(ExportTestCase):
	def test_registry_drives_the_doctypes(self):
		doctypes = set(data.clinic_doctypes())
		for dt in clinic_scope["direct"]:
			if frappe.db.exists("DocType", dt):
				self.assertIn(dt, doctypes)
		# standard `company` fields count too, and so does this feature's own DocType
		for dt in ("Patient Appointment", "Vital Signs", "Sales Invoice", "Clinic Data Export"):
			self.assertIn(dt, doctypes)
		for dt in ("Company", "Clinic Account", "Clinic Lifecycle Event", "Clinic Purge Log", "Item"):
			self.assertNotIn(dt, doctypes)

	def test_export_holds_every_record_of_the_clinic_and_none_of_another(self):
		doc = self.export_as_admin("A")
		self.assertEqual(doc.status, "Ready")
		zf = read_zip(export.export_path(doc))
		records = zip_records(zf)
		exported = {dt: {r["name"] for r in rs} for dt, rs in records.items() if rs}
		self.assertEqual(exported, self.expected(self.f.A.company))
		for dt, rs in records.items():
			for r in rs:
				self.assertEqual(r.get("company"), self.f.A.company, (dt, r["name"]))
		b_names = self.expected(self.f.B.company)
		for dt, names in exported.items():
			self.assertFalse(names & b_names.get(dt, set()), dt)
		blob = b"".join(zf.read(m) for m in zf.namelist())
		for needle in (self.f.B.company, SECRET_B, "synthetic file B", self.f.B.staff):
			self.assertNotIn(needle.encode(), blob)

	def test_values_are_decrypted_and_files_included(self):
		zf = read_zip(export.export_path(self.export_as_admin("A")))
		[patient] = [r for r in zip_records(zf)["Patient"] if r["name"] == self.f.A.patient]
		self.assertEqual(patient["patient_details"], SECRET_A)
		files = [m for m in zf.namelist() if m.startswith("files/")]
		self.assertIn(b"synthetic file A", [zf.read(m) for m in files])
		manifest = json.loads(zf.read("manifest.json"))
		self.assertEqual(manifest["company"], self.f.A.company)
		self.assertEqual(manifest["kind"], "Clinic")
		self.assertEqual(manifest["undecryptable"], [])

	def test_json_nests_child_rows_and_csv_per_doctype_and_table(self):
		zf = read_zip(export.export_path(self.export_as_admin("A")))
		[contact] = [r for r in zip_records(zf)["Contact"] if r["name"] == self.f.A.contact]
		self.assertEqual([link["link_name"] for link in contact["links"]], [self.f.A.patient])
		parent_csv = list(csv.DictReader(io.StringIO(zf.read("records/Contact.csv").decode())))
		self.assertIn(self.f.A.contact, [r["name"] for r in parent_csv])
		self.assertNotIn("links", parent_csv[0])
		links_csv = list(csv.DictReader(io.StringIO(zf.read("records/Contact.links.csv").decode())))
		self.assertIn(self.f.A.patient, [r["link_name"] for r in links_csv])

	def test_undecryptable_value_is_listed_not_fatal(self):
		foreign = api.encrypt("synthetic: copied from B", self.f.B.company)
		frappe.db.set_value("Patient", self.f.A.portal_patient, "patient_details", foreign)
		try:
			zf = read_zip(export.export_path(self.export_as_admin("A")))
		finally:
			frappe.db.set_value("Patient", self.f.A.portal_patient, "patient_details", None)
		manifest = json.loads(zf.read("manifest.json"))
		self.assertIn(
			{"doctype": "Patient", "name": self.f.A.portal_patient, "field": "patient_details"},
			manifest["undecryptable"],
		)


class TestDownload(ExportTestCase):
	def test_admin_downloads_and_both_steps_are_audited(self):
		doc = self.export_as_admin("A")
		with on_host(self.f.A.company, self.admin["A"]):
			export.download()
		response = frappe.local.response
		self.assertEqual(response.type, "download")
		with open(export.export_path(doc), "rb") as f:
			self.assertEqual(response.filecontent, f.read())
		reasons = frappe.get_all(
			"Clinic Audit Log",
			filters={
				"reference_doctype": "Clinic Data Export",
				"reference_name": doc.name,
				"action": "export",
			},
			pluck="reason",
		)
		self.assertEqual(sorted(reasons), ["Clinic data export downloaded", "Clinic data export requested"])

	def test_only_the_clinics_admins_on_its_address(self):
		doc = self.export_as_admin("A")
		not_admins = (
			(self.f.A.company, self.f.A.staff),  # staff without Clinic Admin
			(self.f.A.company, self.f.A.client),  # a patient
			(self.f.A.company, self.admin["B"]),  # another clinic's admin on A's address
			(self.f.B.company, self.admin["A"]),  # A's admin on another clinic's address
			(None, self.f.platform),  # a platform user
			(self.f.A.company, "Guest"),
		)
		for company, user in not_admins:
			for call in (lambda: export.download(export=doc.name), export.request_export):
				with self.subTest(user=user, company=company), on_host(company, user):
					with self.assertRaises(frappe.PermissionError):
						call()
		# B's admin on B's own address may export B, never fetch A's export by name
		with on_host(self.f.B.company, self.admin["B"]), self.assertRaises(frappe.PermissionError):
			export.download(export=doc.name)

	def test_primary_contact_counts_as_admin(self):
		self.export_as_admin("A")
		frappe.db.set_value("Clinic Account", self.f.A.company, "primary_contact", self.f.A.staff)
		frappe.clear_document_cache("Clinic Account", self.f.A.company)
		try:
			with on_host(self.f.A.company, self.f.A.staff):
				export.download()
		finally:
			frappe.db.set_value("Clinic Account", self.f.A.company, "primary_contact", None)
			frappe.clear_document_cache("Clinic Account", self.f.A.company)
		self.assertEqual(frappe.local.response.type, "download")

	def test_a_second_request_returns_the_pending_export(self):
		with on_host(self.f.A.company, self.admin["A"]):
			first = export.request_export()
			self.assertEqual(export.request_export(), first)

	def test_no_ready_export_is_a_page_not_an_error(self):
		frappe.db.delete("Clinic Data Export", {"company": self.f.B.company})
		with on_host(self.f.B.company, self.admin["B"]):
			export.download()
		self.assertEqual(frappe.local.response.type, "page")
		self.assertEqual(frappe.local.response.http_status_code, 404)

	def test_export_page_and_request_gate(self):
		with on_host(self.f.A.company, self.admin["A"]):
			context = suspension.export_page_context()
		self.assertEqual(context["download_url"], "/api/method/clinic_network.data.export.download")
		for method in ("download", "request_export"):
			path = f"/api/method/clinic_network.data.export.{method}"
			self.assertEqual(suspension.request_needs(path), ("sign_in", "export"))


class TestCancellationExport(ExportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.c = throwaway_clinic("C", "Export Clinic C (Test)", "ECCT")

	def setUp(self):
		commits = no_commits()
		commits.start()
		self.addCleanup(commits.stop)

	def cancellation_exports(self):
		return frappe.get_all(
			"Clinic Data Export",
			filters={"company": self.c.company, "source": "Cancellation"},
			fields=["name", "status", "expires_on"],
		)

	def test_cancellation_prepares_an_export_kept_until_purge(self):
		with patch("frappe.enqueue") as enqueue:
			lifecycle.cancel(self.c.company, "synthetic: clinic cancelled", "Clinic")
		[queued] = self.cancellation_exports()
		self.assertEqual((queued.status, queued.expires_on), ("Queued", None))
		jobs = [c for c in enqueue.call_args_list if c.args[0] == "clinic_network.data.export.run_export"]
		self.assertEqual([c.kwargs["export"] for c in jobs], [queued.name])
		self.assertTrue(all(c.kwargs.get("enqueue_after_commit") for c in jobs))

		export.run_export(queued.name)
		with on_host(self.c.company, self.c.admin):  # Cancelled: export only
			export.download()
			self.assertEqual(frappe.local.response.type, "download")
			self.assertTrue(export.request_export())
		with freeze_time(add_days(today(), 60)):
			export.expire_exports()
		self.assertEqual(self.cancellation_exports()[0].status, "Ready")

		# reactivated: the cancellation export expires like any other
		lifecycle.transition(self.c.company, "Active", "synthetic: reactivated", "Platform Admin")
		with freeze_time(add_days(today(), 8)):
			export.expire_exports()
		[expired] = self.cancellation_exports()
		self.assertEqual(expired.status, "Expired")
		self.assertFalse(
			os.path.exists(export.export_path(frappe.get_doc("Clinic Data Export", expired.name)))
		)

	def test_ready_exports_expire_after_seven_days(self):
		with on_host(self.c.company, self.c.admin):
			name = export.request_export()
		export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual(getdate(doc.expires_on), getdate(add_days(today(), 7)))
		with freeze_time(add_days(today(), 7)):
			export.expire_exports()
		self.assertEqual(frappe.db.get_value("Clinic Data Export", name, "status"), "Ready")
		with freeze_time(add_days(today(), 8)):
			export.expire_exports()
		self.assertEqual(frappe.db.get_value("Clinic Data Export", name, "status"), "Expired")
		self.assertFalse(os.path.exists(export.export_path(doc)))

	def test_archived_clinic_reaches_neither_method(self):
		self.assertFalse(lifecycle.ALLOWED[lifecycle.ARCHIVED] & {"export", "sign_in"})


class TestPatientExport(ExportTestCase):
	def run_patient_export(self, company, patient):
		name = export.export_patient(company, patient)
		export.run_export(name)
		return frappe.get_doc("Clinic Data Export", name)

	def test_only_that_patients_records_and_a_summary(self):
		doc = self.run_patient_export(self.f.A.company, self.f.A.patient)
		self.assertEqual((doc.kind, doc.patient, doc.status), ("Patient", self.f.A.patient, "Ready"))
		zf = read_zip(export.export_path(doc))
		records = zip_records(zf)
		self.assertEqual([r["name"] for r in records["Patient"]], [self.f.A.patient])
		self.assertIn(self.f.A.vitals, [r["name"] for r in records["Vital Signs"]])
		self.assertIn(self.f.A.contact, [r["name"] for r in records["Contact"]])
		self.assertEqual(records["Patient"][0]["patient_details"], SECRET_A)
		self.assertIn(b"synthetic file A", [zf.read(m) for m in zf.namelist() if m.startswith("files/")])
		blob = b"".join(zf.read(m) for m in zf.namelist())
		for other in (self.f.A.portal_patient, self.f.B.patient, SECRET_B):
			self.assertNotIn(other.encode(), blob)

		from pypdf import PdfReader

		text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(zf.read("summary.pdf"))).pages)
		self.assertIn(self.f.A.patient, text)
		self.assertIn("Vital Signs", text)
		[row] = frappe.get_all(
			"Clinic Audit Log",
			filters={"reference_doctype": "Clinic Data Export", "reference_name": doc.name},
			fields=["action", "patient"],
		)
		self.assertEqual((row.action, row.patient), ("export", self.f.A.patient))

	def test_another_clinics_patient_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			export.export_patient(self.f.A.company, self.f.B.patient)
		with self.assertRaises(frappe.PermissionError):
			export.export_patient(self.f.A.company, "no such patient")

	def test_excluded_doctypes_are_withheld(self):
		with patch_hooks({"clinic_patient_export_exclude": ["Vital Signs"]}):
			doc = self.run_patient_export(self.f.A.company, self.f.A.patient)
		zf = read_zip(export.export_path(doc))
		self.assertNotIn("Vital Signs", zip_records(zf))
		self.assertEqual(json.loads(zf.read("manifest.json"))["excluded"], ["Vital Signs"])


class TestPurgeNotices(ExportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.n = throwaway_clinic("N", "Notice Clinic N (Test)", "NCNT")
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": "notice-n.test", "company": cls.n.company, "is_primary": 1}
		).insert()
		if not frappe.db.exists("Email Account", {"default_outgoing": 1}):
			frappe.get_doc(
				{
					"doctype": "Email Account",
					"email_account_name": "Platform Notices (Test)",
					"email_id": "notices@platform.test",
					"enable_outgoing": 1,
					"default_outgoing": 1,
					"no_smtp_authentication": 1,
					"smtp_server": "smtp.platform.test",
				}
			).insert()
		frappe.db.set_value("Clinic Account", cls.n.company, "primary_contact", cls.n.staff)
		frappe.clear_document_cache("Clinic Account", cls.n.company)

	def test_each_notice_goes_once_to_admins_and_primary_contact_after_commit(self):
		with no_commits(), patch("frappe.enqueue") as enqueue:
			lifecycle.cancel(self.n.company, "synthetic: clinic cancelled", "Clinic")
		[event] = frappe.get_all(
			"Clinic Lifecycle Event",
			filters={"company": self.n.company, "event": "Purge notice"},
			pluck="name",
		)
		jobs = [
			c for c in enqueue.call_args_list if c.args[0] == "clinic_network.data.notices.send_purge_notice"
		]
		self.assertEqual([c.kwargs["event"] for c in jobs], [event])
		self.assertTrue(jobs[0].kwargs["enqueue_after_commit"])

		notices.send_purge_notice(event)
		notices.send_purge_notice(event)  # a retried job sends nothing twice
		mails = frappe.get_all(
			"Email Queue",
			filters={"reference_doctype": "Clinic Lifecycle Event", "reference_name": event},
			fields=["name", "message"],
		)
		self.assertEqual(len(mails), 1)
		recipients = set(
			frappe.get_all("Email Queue Recipient", filters={"parent": mails[0].name}, pluck="recipient")
		)
		self.assertEqual(recipients, {self.n.admin, self.n.staff})
		self.assertNotIn(self.n.client, recipients)
		alerts = frappe.get_all(
			"Notification Log", filters={"for_user": ["in", [self.n.admin, self.n.staff]]}, pluck="for_user"
		)
		self.assertEqual(sorted(alerts), sorted([self.n.admin, self.n.staff]))
		purge_due = frappe.db.get_value("Clinic Account", self.n.company, "purge_due_on")
		message = mails[0].message
		self.assertIn("https://notice-n.test/clinic-export", message)
		self.assertIn(frappe.utils.formatdate(purge_due), message)
		for clinical in (self.n.patient, "Patient N", self.n.vitals):
			self.assertNotIn(clinical, message)
