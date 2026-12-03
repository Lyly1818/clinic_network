"""Per-clinic export, patient export and purge notices (spec 3.5, 3.6, 7, 11, 12 Phase 2;
specs/006-export-purge US1-US3).

Written before clinic_network.data.export existed. Two clinics: Clinic A's export must hold every
one of A's records and none of B's (spec 12 Phase 2). Review fixes (PR 15) added: planted file
paths, the File update check, files attached but not stamped, stale jobs, carriers of withheld
records, CSV formulas.
"""

import contextlib
import csv
import io
import json
import math
import os
import shutil
import time
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time, patch_hooks
from frappe.utils import add_days, add_to_date, getdate, now_datetime, today

from clinic_network import api, data, domains, lifecycle, suspension, tenancy
from clinic_network.classification import clinic_scope
from clinic_network.data import export, files, notices
from clinic_network.tests.data_helpers import (
	attach_file,
	make_admin,
	no_commits,
	on_host,
	planted_file,
	read_zip,
	throwaway_clinic,
	zip_records,
)
from clinic_network.tests.fixtures import ensure_master_key, make_two_clinics, make_user

SECRET_A = "synthetic secret of clinic A"
SECRET_B = "synthetic secret of clinic B"
PLATFORM = "platform.test"  # the platform domain in these tests (as test_passwords)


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

	def setUp(self):
		# run_export commits its Running status; tests roll back instead
		commit = patch.object(export, "_commit")
		commit.start()
		self.addCleanup(commit.stop)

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

	def test_planted_paths_never_copy_another_clinics_file(self):
		b_file = frappe.get_all(
			"File", filters={"company": self.f.B.company, "file_name": "note-B.txt"}, pluck="file_url"
		)[0]
		base = os.path.basename(b_file)
		planted = [
			planted_file("Patient", self.f.A.patient, "file_url", f"/private/files//{base}"),
			planted_file("Patient", self.f.A.patient, "file_url", f"/private/files/{base}"),
			planted_file("Patient", self.f.A.patient, "file_url", "/private/files/../../site_config.json"),
		]
		zf = read_zip(export.export_path(self.export_as_admin("A")))
		blob = b"".join(zf.read(m) for m in zf.namelist())
		self.assertNotIn(b"synthetic file B", blob)
		self.assertNotIn(b"db_password", blob)
		missing = json.loads(zf.read("manifest.json"))["missing_files"]
		self.assertEqual(sorted(set(planted) & set(missing)), sorted(planted))

	def test_declared_doctypes_and_what_points_at_them_are_withheld_from_every_export(self):
		# clinic_export_exclude: author-only content (spec 7) a clinical app declares
		attach_file("Vital Signs", self.f.A.vitals, "withheld-full-A.txt", b"synthetic withheld full file")
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "Vital Signs",
				"reference_name": self.f.A.vitals,
				"content": "synthetic withheld full comment",
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "synthetic withheld full contact",
				"links": [{"link_doctype": "Vital Signs", "link_name": self.f.A.vitals}],
			}
		).insert()
		needles = (
			b"synthetic withheld full file",
			b"synthetic withheld full comment",
			b"synthetic withheld full contact",
			self.f.A.vitals.encode(),
		)
		with patch_hooks({"clinic_export_exclude": ["Vital Signs"]}):
			full = self.export_as_admin("A")
			name = export.export_patient(self.f.A.company, self.f.A.patient)
			export.run_export(name)
		for doc in (full, frappe.get_doc("Clinic Data Export", name)):
			with self.subTest(kind=doc.kind):
				zf = read_zip(export.export_path(doc))
				self.assertNotIn("Vital Signs", zip_records(zf))
				self.assertEqual(json.loads(zf.read("manifest.json"))["excluded"], ["Vital Signs"])
				blob = b"".join(zf.read(m) for m in zf.namelist())
				for needle in needles:
					self.assertNotIn(needle, blob)

	def test_file_usage_is_one_lookup_per_batch_not_one_scan_per_file(self):
		for i in range(3):
			attach_file("Patient", self.f.A.patient, f"many-{i}-A.txt", f"synthetic many {i}".encode())
		count = frappe.db.count("File", {"company": self.f.A.company, "is_folder": 0})
		self.assertGreater(count, 4)
		with patch.object(files, "_query_urls", wraps=files._query_urls) as lookups:
			self.export_as_admin("A")
		# stamped files and attached unstamped files: one batch each, two fields
		self.assertLessEqual(lookups.call_count, 4)

	def test_usage_counts_rows_by_canonical_url(self):
		b_url = frappe.get_all(
			"File", filters={"company": self.f.B.company, "file_name": "note-B.txt"}, pluck="file_url"
		)[0]
		path = files.stored_path(b_url)
		alias = planted_file(
			"Patient", self.f.A.patient, "file_url", "/private/files//" + os.path.basename(path)
		)
		[(found_path, users)] = files.usage({path}).items()
		self.assertEqual(found_path, path)
		names = {r["name"] for r in users}
		self.assertIn(frappe.get_all("File", filters={"file_url": b_url}, pluck="name")[0], names)
		self.assertNotIn(alias, names)  # never counted, and never treated as its file

	def test_unstamped_files_attached_to_the_clinics_records_are_exported(self):
		# the purge deletes these too, so the clinic must have received them
		name = attach_file("Vital Signs", self.f.A.vitals, "unstamped-A.txt", b"synthetic unstamped A")
		frappe.db.set_value("File", name, "company", None, update_modified=False)
		zf = read_zip(export.export_path(self.export_as_admin("A")))
		self.assertIn(b"synthetic unstamped A", [zf.read(m) for m in zf.namelist() if m.startswith("files/")])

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

	def test_csv_cells_never_start_a_formula_json_stays_exact(self):
		frappe.db.set_value("Contact", self.f.A.contact, "last_name", "=HYPERLINK(1)", update_modified=False)
		zf = read_zip(export.export_path(self.export_as_admin("A")))
		[row] = [
			r
			for r in csv.DictReader(io.StringIO(zf.read("records/Contact.csv").decode()))
			if r["name"] == self.f.A.contact
		]
		self.assertEqual(row["last_name"], "'=HYPERLINK(1)")
		[contact] = [r for r in zip_records(zf)["Contact"] if r["name"] == self.f.A.contact]
		self.assertEqual(contact["last_name"], "=HYPERLINK(1)")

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


class TestFilePaths(ExportTestCase):
	def test_a_file_update_cant_point_outside_its_folder(self):
		name = attach_file("Patient", self.f.A.patient, "path-A.txt", b"synthetic path A")
		bad = (
			("thumbnail_url", "/private/files/../../site_config.json"),
			("thumbnail_url", "/files/../private/files/x.txt"),
			("file_url", "/private/files//path-A.txt"),
			("file_url", "/private/files/sub/path-A.txt"),
		)
		for field, url in bad:
			with self.subTest(field=field, url=url):
				doc = frappe.get_doc("File", name)
				doc.set(field, url)
				# (upstream refuses a path to no file before this check runs)
				with self.assertRaises((frappe.ValidationError, OSError)):
					doc.save()
		# not even a file directly in the folder: upstream deletes the thumbnail by name with the row
		doc = frappe.get_doc("File", name)
		doc.thumbnail_url = doc.file_url
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		# nor a remote one: upstream deletes the thumbnail's last segment from the files folder
		doc = frappe.get_doc("File", name)
		doc.thumbnail_url = "https://cdn.example.test/" + os.path.basename(doc.file_url)
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		# nor a switch to a remote file_url, which would leave the stored file without a row
		doc = frappe.get_doc("File", name)
		doc.file_url = "https://cdn.example.test/elsewhere.txt"
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_deleting_a_file_never_deletes_another_clinics(self):
		b_url = frappe.get_all(
			"File", filters={"company": self.f.B.company, "file_name": "note-B.txt"}, pluck="file_url"
		)[0]
		b_path = files.stored_path(b_url)
		name = attach_file("Patient", self.f.A.patient, "borrow-A.txt", b"synthetic borrow A")
		remote = "https://x.test/" + os.path.basename(b_url)
		for field, value in (("thumbnail_url", b_url), ("file_url", b_url), ("thumbnail_url", remote)):
			with self.subTest(field=field, value=value):
				doc = frappe.get_doc("File", name)
				doc.set(field, value)
				with self.assertRaises(frappe.ValidationError):
					doc.save()
		copy = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "borrow-remote-A.txt",
				"attached_to_doctype": "Patient",
				"attached_to_name": self.f.A.patient,
				"content": b"synthetic borrow remote A",
				"is_private": 1,
				"thumbnail_url": remote,
			}
		).insert()
		self.assertFalse(frappe.db.get_value("File", copy.name, "thumbnail_url"))  # dropped
		frappe.delete_doc("File", copy.name)
		frappe.delete_doc("File", name)
		self.assertTrue(os.path.exists(b_path))

	def test_control_characters_are_refused_not_a_crash(self):
		# (a NUL in a new row's file_url makes upstream's own before_insert raise; nothing is stored)
		nul = "/private/files/\x00/report.pdf"
		self.assertIsNone(files.stored_path(nul))
		new = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "nul-thumb-A.txt",
				"attached_to_doctype": "Patient",
				"attached_to_name": self.f.A.patient,
				"is_private": 1,
				"content": b"synthetic nul A",
				"thumbnail_url": nul,
			}
		).insert()
		self.assertFalse(frappe.db.get_value("File", new.name, "thumbnail_url"))  # dropped
		doc = frappe.get_doc(
			"File", attach_file("Patient", self.f.A.patient, "nul-url-A.txt", b"synthetic nul url A")
		)
		doc.file_url = nul
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_a_new_file_never_keeps_a_local_thumbnail_from_the_client(self):
		# dropped, not refused: upstream's create_attachment_copy copies the source's thumbnail
		for thumb in ("/private/files/../../site_config.json", "/private/files/note-B.txt"):
			with self.subTest(thumb=thumb):
				doc = frappe.get_doc(
					{
						"doctype": "File",
						"file_name": f"thumb-{frappe.generate_hash(length=6)}-A.txt",
						"attached_to_doctype": "Patient",
						"attached_to_name": self.f.A.patient,
						"content": f"synthetic thumb {thumb}".encode(),
						"is_private": 1,
						"thumbnail_url": thumb,
					}
				).insert()
				self.assertFalse(frappe.db.get_value("File", doc.name, "thumbnail_url"))

	def test_a_client_cant_switch_a_file_to_the_public_file_of_the_same_name(self):
		# an unattached private upload, switched in one save to /files/<same name> and public:
		# deleting it would then delete whoever's public file has that name
		doc = frappe.get_doc(
			{"doctype": "File", "file_name": "logo-switch.png", "content": b"synthetic logo", "is_private": 1}
		).insert()
		public = frappe.get_site_path("public", "files", os.path.basename(doc.file_url))
		with open(public, "wb") as f:
			f.write(b"synthetic platform logo")
		self.addCleanup(lambda: os.path.exists(public) and os.remove(public))
		doc.file_url = "/files/" + os.path.basename(doc.file_url)
		doc.is_private = 0
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		frappe.delete_doc("File", doc.name)
		self.assertTrue(os.path.exists(public))

	def test_case_and_accent_variants_are_other_files(self):
		# the database matches names without case or accents, the disk doesn't
		pairs = (("Scan-Case.txt", "scan-case.txt"), ("résumé-case.txt", "resume-case.txt"))
		for a_name, b_name in pairs:
			with self.subTest(name=a_name):
				a = frappe.get_doc("File", attach_file("Patient", self.f.A.patient, a_name, a_name.encode()))
				b = frappe.get_doc("File", attach_file("Patient", self.f.B.patient, b_name, b_name.encode()))
				self.assertNotEqual(files.stored_path(a.file_url), files.stored_path(b.file_url))
				usage = files.usage({files.stored_path(a.file_url)})
				self.assertEqual([r["name"] for r in usage[files.stored_path(a.file_url)]], [a.name])

	def test_a_symlink_out_of_the_folder_isnt_a_stored_file(self):
		link = frappe.get_site_path("private", "files", "symlink-out-test.txt")
		with contextlib.suppress(FileNotFoundError):
			os.remove(link)
		os.symlink(os.path.abspath(frappe.get_site_path("site_config.json")), link)
		self.addCleanup(os.remove, link)
		self.assertIsNone(files.stored_path("/private/files/symlink-out-test.txt"))


class TestStaleExports(ExportTestCase):
	def age(self, name, hours, field="creation"):
		frappe.db.set_value(
			"Clinic Data Export",
			name,
			field,
			add_to_date(now_datetime(), hours=-hours),
			update_modified=False,
		)

	def test_running_is_committed_with_a_start_time(self):
		with on_host(self.f.A.company, self.admin["A"]):
			name = export.request_export()
		export.run_export(name)
		self.assertTrue(export._commit.called)
		self.assertTrue(frappe.db.get_value("Clinic Data Export", name, "started_on"))
		export.run_export(name)  # a second job for the same export does nothing
		self.assertEqual(frappe.db.get_value("Clinic Data Export", name, "status"), "Ready")

	def test_a_lost_job_doesnt_block_the_next_request(self):
		with on_host(self.f.A.company, self.admin["A"]):
			first = export.request_export()
			self.age(first, 8)
			second = export.request_export()
		self.assertNotEqual(second, first)
		self.assertEqual(frappe.db.get_value("Clinic Data Export", first, "status"), "Failed")
		running = second
		frappe.db.set_value("Clinic Data Export", running, "status", "Running")
		self.age(running, 8, "started_on")
		with on_host(self.f.A.company, self.admin["A"]):
			third = export.request_export()
		self.assertNotIn(third, (first, second))

	def closed_clinic(self, key, status):
		c = throwaway_clinic(key, f"Closed Clinic {key} (Test)", f"CC{key[:2].upper()}T")
		name = export.queue_cancellation_export(c.company)
		frappe.db.set_value("Clinic Account", c.company, "status", status, update_modified=False)
		frappe.clear_document_cache("Clinic Account", c.company)
		return c, name

	def test_no_export_is_built_for_an_archived_clinic(self):
		_c, name = self.closed_clinic("Arch", "Archived")
		export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual((doc.status, doc.error), ("Failed", "ClinicClosed"))
		self.assertFalse(os.path.exists(export.export_path(doc)))

	def test_a_job_that_ends_after_the_clinic_closed_drops_its_zip(self):
		_c, name = self.closed_clinic("Late", "Cancelled")
		with patch.object(export, "may_export", side_effect=[True, False]):
			export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual((doc.status, doc.error), ("Failed", "ClinicClosed"))
		self.assertFalse(os.path.exists(export.export_path(doc)))

	def test_a_job_whose_export_the_purge_failed_drops_its_zip(self):
		c, name = self.closed_clinic("Raced", "Cancelled")
		real = export._Builder.write_clinic

		def purge_meanwhile(builder, zf):
			real(builder, zf)
			export.fail_pending(c.company)  # the purge starting while the job writes

		with patch.object(export._Builder, "write_clinic", purge_meanwhile):
			export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual(doc.status, "Failed")
		self.assertFalse(os.path.exists(export.export_path(doc)))

	def test_an_archived_clinics_lost_export_isnt_queued_again(self):
		c, name = self.closed_clinic("Gone", "Archived")
		self.age(name, 8)
		with patch("frappe.enqueue"):
			export.check_exports()
		self.assertEqual(frappe.db.get_value("Clinic Data Export", name, "status"), "Failed")
		self.assertEqual(frappe.db.count("Clinic Data Export", {"company": c.company}), 1)

	def test_the_purge_fails_pending_exports_first(self):
		c, name = self.closed_clinic("Pend", "Archived")
		export.fail_pending(c.company)
		self.assertEqual(frappe.db.get_value("Clinic Data Export", name, "status"), "Failed")

	def test_retries_stop_after_three_failures_with_one_alert(self):
		c, name = self.closed_clinic("Cap", "Cancelled")
		frappe.db.set_value("Clinic Data Export", name, {"status": "Failed", "finished_on": now_datetime()})
		for _i in range(2):
			extra = export.queue_cancellation_export(c.company)
			frappe.db.set_value(
				"Clinic Data Export", extra, {"status": "Failed", "finished_on": now_datetime()}
			)
		with patch("frappe.enqueue"):
			export.check_exports()
		self.assertFalse(
			frappe.db.exists(
				"Clinic Data Export", {"company": c.company, "status": ["in", ["Queued", "Running"]]}
			)
		)
		subjects = frappe.get_all("Notification Log", filters={"for_user": self.f.platform}, pluck="subject")
		self.assertTrue([s for s in subjects if "Closed Clinic Cap (Test)" in s and "won't be retried" in s])

	def test_a_lost_job_leaves_no_decrypted_leftovers(self):
		c, name = self.closed_clinic("Left", "Cancelled")
		folder = export.folder_path(c.company)
		os.makedirs(os.path.join(folder, "tmpleftover"), exist_ok=True)
		with open(os.path.join(folder, "tmpleftover", "0.csv"), "w") as f:
			f.write("synthetic decrypted")
		with open(os.path.join(folder, f"{name}.zip.part"), "wb") as f:
			f.write(b"synthetic partial")
		ready = export.queue_cancellation_export(c.company)
		frappe.db.set_value("Clinic Data Export", ready, "status", "Ready")
		with open(os.path.join(folder, f"{ready}.zip"), "wb") as f:
			f.write(b"synthetic ready export")
		self.addCleanup(export.remove_folder, c.company)
		self.age(name, 8)
		with patch("frappe.enqueue"):
			export.check_exports()
		self.assertEqual(sorted(os.listdir(folder)), [f"{ready}.zip"])

	def test_daily_sweep_removes_old_exports_nothing_points_at(self):
		def aged(path, hours=8):
			when = time.time() - hours * 3600
			os.utime(path, (when, when))

		c, name = self.closed_clinic("Sweep", "Cancelled")
		folder = export.folder_path(c.company)
		os.makedirs(folder, exist_ok=True)
		self.addCleanup(export.remove_folder, c.company)
		orphan, running = os.path.join(folder, "no-such-export.zip"), os.path.join(folder, f"{name}.zip")
		fresh_name = export.queue_cancellation_export(c.company)
		fresh = os.path.join(folder, f"{fresh_name}.zip")  # moved into place; its row not Ready yet
		for path in (orphan, running, fresh):
			with open(path, "wb") as f:
				f.write(b"synthetic decrypted export")
		for path in (orphan, running):
			aged(path)
		frappe.db.set_value("Clinic Data Export", name, {"status": "Running", "started_on": now_datetime()})
		root = os.path.dirname(folder)
		purged = throwaway_clinic("Swept", "Swept Clinic (Test)", "SWCT")
		unknown, stray = os.path.join(root, "0123456789abcdef"), os.path.join(root, "lost+found")
		for path in (export.folder_path(purged.company), unknown, stray):
			os.makedirs(path, exist_ok=True)
			aged(path)
			self.addCleanup(shutil.rmtree, path, True)
		frappe.db.set_value("Clinic Account", purged.company, "purged_on", now_datetime())
		export.sweep_folders()
		self.assertFalse(os.path.exists(orphan))
		self.assertTrue(os.path.exists(running))  # its job is still writing it
		self.assertTrue(os.path.exists(fresh))  # newer than the stale limit
		self.assertFalse(os.path.exists(export.folder_path(purged.company)))
		self.assertFalse(os.path.exists(unknown))
		self.assertTrue(os.path.exists(stray))  # not a clinic folder's name

	def test_the_sweeps_age_check_ignores_the_sites_time_zone(self):
		# file times are epoch seconds; a site 14 hours ahead of the server must not make a fresh
		# folder look stale
		folder = os.path.join(frappe.get_site_path("private", "clinic_exports"), "fedcba9876543211")
		os.makedirs(folder, exist_ok=True)
		self.addCleanup(shutil.rmtree, folder, True)
		with patch("frappe.utils.data.get_system_timezone", return_value="Pacific/Kiritimati"):
			export.sweep_folders()
		self.assertTrue(os.path.exists(folder))

	def test_a_file_removed_during_the_sweeps_scan_is_skipped(self):
		folder = os.path.join(frappe.get_site_path("private", "clinic_exports"), "fedcba9876543210")
		os.makedirs(folder, exist_ok=True)
		self.addCleanup(shutil.rmtree, folder, True)
		kept, gone = os.path.join(folder, "kept.zip"), os.path.join(folder, "gone.zip")
		for path in (kept, gone):
			with open(path, "wb") as f:
				f.write(b"synthetic")
		real_stat = os.stat

		def stat(path, *args, **kwargs):
			if path == gone:  # another job removed it after os.walk listed it
				raise FileNotFoundError(path)
			return real_stat(path, *args, **kwargs)

		with patch("clinic_network.data.export.os.stat", side_effect=stat):
			newest = export._newest(folder)
		self.assertEqual(newest, max(real_stat(p).st_mtime for p in (folder, kept)))

	def test_a_folder_removed_during_the_sweeps_scan_counts_as_new(self):
		# an unknown or purged clinic's folder removed between the sweep's listing and _newest
		missing = os.path.join(frappe.get_site_path("private", "clinic_exports"), "fedcba9876543212")
		self.assertFalse(os.path.exists(missing))
		self.assertEqual(export._newest(missing), math.inf)

	def test_a_clinic_folder_removed_during_the_sweeps_scan_is_skipped(self):
		# a running purge removes the folder before it sets purged_on: the sweep still reads the
		# clinic as not purged, and its folder is gone when the sweep looks inside
		gone_folder, other = export.folder_path(self.f.A.company), export.folder_path(self.f.B.company)
		for folder in (gone_folder, other):
			os.makedirs(folder, exist_ok=True)
		orphan = os.path.join(other, f"orphan-{frappe.generate_hash(length=8)}.zip")
		with open(orphan, "wb") as f:
			f.write(b"synthetic")
		when = time.time() - 8 * 3600
		os.utime(orphan, (when, when))
		self.addCleanup(lambda: os.path.exists(orphan) and os.remove(orphan))
		real_scandir = os.scandir
		root = os.path.realpath(os.path.dirname(gone_folder))

		class Listing(list):  # the sweep uses os.scandir as a context manager
			def __enter__(self):
				return self

			def __exit__(self, *exc):
				return False

		def scandir(path="."):
			if not isinstance(path, str):  # shutil.rmtree's file descriptor
				return real_scandir(path)
			if os.path.realpath(path) == os.path.realpath(gone_folder):
				raise FileNotFoundError(path)  # removed after the root listing
			if os.path.realpath(path) != root:
				return real_scandir(path)
			with real_scandir(path) as listed:
				entries = list(listed)
			gone = [e for e in entries if os.path.realpath(e.path) == os.path.realpath(gone_folder)]
			return Listing(gone + [e for e in entries if e not in gone])  # the removed one first

		with patch("clinic_network.data.export.os.scandir", side_effect=scandir):
			export.sweep_folders()
		self.assertFalse(os.path.exists(orphan))  # the sweep carried on to the next clinic

	def test_a_zip_removed_during_the_sweeps_scan_is_skipped(self):
		folder = export.folder_path(self.f.A.company)
		os.makedirs(folder, exist_ok=True)
		key = frappe.generate_hash(length=8)
		gone, orphan = (os.path.join(folder, f"{n}-{key}.zip") for n in ("gone", "orphan"))
		for path in (gone, orphan):
			with open(path, "wb") as f:
				f.write(b"synthetic")
			when = time.time() - 8 * 3600
			os.utime(path, (when, when))
			self.addCleanup(lambda path=path: os.path.exists(path) and os.remove(path))
		real_scandir = os.scandir

		class Removed:
			"""An entry another job removed after os.scandir listed it."""

			def __init__(self, entry):
				self.name, self.path = entry.name, entry.path

			def is_file(self, follow_symlinks=True):
				return True

			def stat(self, follow_symlinks=True):
				raise FileNotFoundError(self.path)

		class Listing(list):  # os.walk uses os.scandir as a context manager
			def __enter__(self):
				return self

			def __exit__(self, *exc):
				return False

		def scandir(path="."):
			# shutil.rmtree passes a file descriptor (an int): every other folder gets the real listing
			if not isinstance(path, str) or os.path.realpath(path) != os.path.realpath(folder):
				return real_scandir(path)
			with real_scandir(path) as listed:
				entries = list(listed)
			first = [Removed(e) for e in entries if e.path == gone]
			return Listing(first + [e for e in entries if e.path != gone])  # the removed one first

		with patch("clinic_network.data.export.os.scandir", side_effect=scandir):
			export.sweep_folders()
		self.assertFalse(os.path.exists(orphan))  # the sweep carried on past the removed ZIP

	def test_daily_requeues_a_lost_cancellation_export_and_alerts_the_platform(self):
		c = throwaway_clinic("Lost", "Stale Clinic Lost (Test)", "SCLT")
		with no_commits(), patch("frappe.enqueue"):
			lifecycle.cancel(c.company, "synthetic: clinic cancelled", "Clinic")
		[lost] = frappe.get_all(
			"Clinic Data Export", filters={"company": c.company, "source": "Cancellation"}, pluck="name"
		)
		self.age(lost, 8)
		with patch("frappe.enqueue") as enqueue:
			export.check_exports()
		self.assertEqual(frappe.db.get_value("Clinic Data Export", lost, "status"), "Failed")
		[again] = frappe.get_all(
			"Clinic Data Export",
			filters={"company": c.company, "source": "Cancellation", "status": "Queued"},
			pluck="name",
		)
		jobs = [k.kwargs["export"] for k in enqueue.call_args_list if k.args[0].endswith("run_export")]
		mine = frappe.get_all("Clinic Data Export", filters={"company": c.company}, pluck="name")
		self.assertEqual([j for j in jobs if j in mine], [again])  # other clinics' leftovers aside
		alerts = frappe.get_all(
			"Notification Log", filters={"for_user": self.f.platform}, fields=["subject", "email_content"]
		)
		self.assertTrue([a for a in alerts if "Stale Clinic Lost (Test)" in a.subject])
		with patch("frappe.enqueue"):
			export.check_exports()  # nothing new while the new export is pending
		self.assertEqual(
			frappe.db.count("Clinic Data Export", {"company": c.company, "source": "Cancellation"}), 2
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

	def test_a_support_user_under_a_grant_cant_export(self):
		from clinic_network import support_access

		doc = self.export_as_admin("A")
		support = make_user("support-export@platform.test", [support_access.SUPPORT_ROLE, "Clinic Admin"])
		with (
			patch.object(tenancy, "_support_grant_clinic", return_value=self.f.A.company),
			on_host(self.f.A.company, support),
		):
			self.assertEqual(tenancy.access(support), (tenancy.CLINIC, self.f.A.company))
			for call in (lambda: export.download(export=doc.name), export.download, export.request_export):
				with self.assertRaises(frappe.PermissionError):
					call()
		for method in ("download", "request_export"):  # and support access refuses them by route
			self.assertTrue(support_access.NO_FILE_METHODS.search(f"clinic_network.data.export.{method}"))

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
		super().setUp()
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

	def test_deleting_an_export_removes_its_file(self):
		name = export.queue_cancellation_export(self.c.company)  # no audit row links to it
		export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertTrue(os.path.exists(export.export_path(doc)))
		frappe.delete_doc("Clinic Data Export", name)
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

	def test_excluded_doctypes_are_withheld_with_what_is_attached_to_them(self):
		attach_file("Vital Signs", self.f.A.vitals, "withheld-A.txt", b"synthetic withheld file")
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "Vital Signs",
				"reference_name": self.f.A.vitals,
				"content": "synthetic withheld comment",
			}
		).insert()
		with patch_hooks({"clinic_patient_export_exclude": ["Vital Signs"]}):
			doc = self.run_patient_export(self.f.A.company, self.f.A.patient)
		zf = read_zip(export.export_path(doc))
		self.assertNotIn("Vital Signs", zip_records(zf))
		self.assertEqual(json.loads(zf.read("manifest.json"))["excluded"], ["Vital Signs"])
		blob = b"".join(zf.read(m) for m in zf.namelist())
		for needle in (b"synthetic withheld file", b"synthetic withheld comment", self.f.A.vitals.encode()):
			self.assertNotIn(needle, blob)


class TestPurgeNotices(ExportTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.n = throwaway_clinic("N", "Notice Clinic N (Test)", "NCNT")
		# its own domain (primary, not verified: a cancelled clinic lets it lapse) and its
		# verified platform subdomain, the only address a notice may link to
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": "notice-n.test", "company": cls.n.company, "is_primary": 1}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": f"notice-n.{PLATFORM}",
				"company": cls.n.company,
				"dns_verified": 1,
			}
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

	def setUp(self):
		super().setUp()
		patcher = patch("clinic_network.domains.platform_domain", return_value=PLATFORM)
		patcher.start()
		self.addCleanup(patcher.stop)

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
		# this notice's alerts only: another alert to the admin made the test flaky (CI of #47, #49, #50)
		alerts = frappe.get_all(
			"Notification Log",
			filters={
				"for_user": ["in", [self.n.admin, self.n.staff]],
				"subject": ["like", "%your clinic's data will be deleted on%"],
			},
			pluck="for_user",
		)
		self.assertEqual(sorted(alerts), sorted([self.n.admin, self.n.staff]))
		purge_due = frappe.db.get_value("Clinic Account", self.n.company, "purge_due_on")
		message = mails[0].message
		scheme = domains.settings().url_scheme or "https"
		self.assertIn(f"{scheme}://notice-n.{PLATFORM}/clinic-export", message)
		self.assertNotIn("notice-n.test", message)
		self.assertIn(frappe.utils.formatdate(purge_due), message)
		for clinical in (self.n.patient, "Patient N", self.n.vitals):
			self.assertNotIn(clinical, message)

	def test_no_platform_subdomain_means_no_link(self):
		with patch("clinic_network.domains.platform_domain", return_value=""):
			self.assertIsNone(notices.export_url(self.n.company))

	def test_a_primary_contact_outside_the_clinic_gets_nothing(self):
		self.assertNotIn(self.f.B.staff, notices.recipients(self.n.company, self.f.B.staff))
		self.assertNotIn(self.f.platform, notices.recipients(self.n.company, self.f.platform))
