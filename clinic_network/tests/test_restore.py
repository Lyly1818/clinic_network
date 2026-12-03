"""Restore of one clinic from a backup copy (spec 3.5, 7, 11, 12 Phase 2; specs/010-restore).

Written before clinic_network.data.restore existed. Two clinics of their own (R is restored, S
must stay byte-for-byte) plus the shared Clinic A and B. Sources: a backup extract (made the way
the drill makes it: extract, wipe, restore) and a B1 clinic export (decrypted values, re-encrypted
on restore). Every refusal of contracts/restore.md has a test; none inserts anything.
"""

import json
import os
import re
import zipfile
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time
from frappe.utils import add_to_date, now_datetime

from clinic_network import api, crypto, tenancy
from clinic_network.data import export, files, restore
from clinic_network.tests.data_helpers import (
	archive,
	attach_file,
	no_commits,
	on_host,
	throwaway_clinic,
)
from clinic_network.tests.fixtures import (
	ensure_master_key,
	give_role_past_guards,
	make_company,
	make_two_clinics,
)

SHARED = b"synthetic content stored once for both restore clinics"
LOG = "Clinic Restore Log"


def secret(key: str) -> str:
	return f"synthetic restore secret {key}"


def stored(file_name: str) -> str | None:
	return files.stored_path(frappe.db.get_value("File", file_name, "file_url"))


def read_source(name: str):
	with zipfile.ZipFile(restore.inbox_path(name)) as zf:
		manifest = json.loads(zf.read("manifest.json"))
		records = {
			m[len("records/") : -len(".json")]: json.loads(zf.read(m))
			for m in zf.namelist()
			if m.startswith("records/") and m.endswith(".json")
		}
		contents = {m: zf.read(m) for m in zf.namelist() if m.startswith("files/")}
	return manifest, records, contents


def write_source(name: str, manifest: dict, records: dict, contents: dict, sign: bool = True) -> str:
	"""A source in the inbox. A backup extract is signed again (as `extract` signs it), so a test
	reaches the check it means; `sign=False` leaves it unsigned, or with a signature `contents` carries."""
	with zipfile.ZipFile(restore.inbox_path(name), "w") as zf:
		zf.writestr("manifest.json", json.dumps(manifest, default=str))
		for dt, rows in records.items():
			zf.writestr(f"records/{dt}.json", json.dumps(rows, default=str))
		for member, content in contents.items():
			zf.writestr(member, content)
	if sign and manifest.get("kind") == restore.EXTRACT:
		restore._sign_extract(restore.inbox_path(name))
	return name


def rewrite(source: str, change, sign: bool = True) -> str:
	"""A copy of `source` changed by change(manifest, records, contents), in the inbox."""
	manifest, records, contents = read_source(source)
	change(manifest, records, contents)
	return write_source(f"changed-{frappe.generate_hash(length=8)}.zip", manifest, records, contents, sign)


@contextmanager
def drill_site():
	"""A drill's scratch site: the flag in the site's own config, and "drill" in its name."""
	with (
		patch.object(restore, "_own_site_config", return_value={"restore_drill_site": 1}),
		patch.object(restore, "_site_name", return_value="restore-drill.localhost"),
	):
		yield


class RestoreCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		cls.r = throwaway_clinic("RX", "Restore Clinic RX (Test)", "RCXT")
		cls.s = throwaway_clinic("RY", "Restore Clinic RY (Test)", "RCYT")
		cls.files = {}
		for c in (cls.r, cls.s):
			frappe.db.set_value(
				"Patient", c.patient, "patient_details", api.encrypt(secret(c.key), c.company)
			)
			cls.files[c.key] = {
				# unique per run: Frappe gives known content the URL of the row that has it
				"own": attach_file(
					"Patient",
					c.patient,
					f"restore-own-{c.key}.txt",
					f"synthetic restore file {c.key} {frappe.generate_hash()}".encode(),
				),
				"shared": attach_file("Vital Signs", c.vitals, f"restore-shared-{c.key}.txt", SHARED),
			}
			frappe.get_doc(
				{
					"doctype": "Comment",
					"comment_type": "Comment",
					"reference_doctype": "Patient",
					"reference_name": c.patient,
					"content": f"synthetic restore comment {c.key}",
				}
			).insert()
		cls.clinics = (cls.r, cls.s, cls.f.A, cls.f.B)

	def setUp(self):
		# Each test starts from the class's data: rolled back to here afterwards.
		frappe.db.savepoint("restore_case")
		self.addCleanup(frappe.db.rollback, save_point="restore_case")
		# The restore commits; a savepoint stands in for each commit, and a rollback goes back to
		# the latest one, as it would.
		frappe.db.savepoint("restore_commit")
		for name, fake in (("_commit", self.fake_commit), ("_rollback", self.fake_rollback)):
			patcher = patch.object(restore, name, side_effect=fake)
			patcher.start()
			self.addCleanup(patcher.stop)
		self.addCleanup(self.remove_sources)
		# Disk isn't rolled back: the stored files of the class's clinics are put back as they were.
		kept = {}
		for names in self.files.values():
			for name in names.values():
				path = stored(name)
				with open(path, "rb") as f:
					kept[path] = f.read()
		self.addCleanup(self.put_back, kept)

	@staticmethod
	def put_back(kept: dict):
		for path, content in kept.items():
			if not os.path.isfile(path) or open(path, "rb").read() != content:
				with open(path, "wb") as f:
					f.write(content)

	def fake_commit(self):
		frappe.db.savepoint("restore_commit")

	def fake_rollback(self):
		frappe.db.rollback(save_point="restore_commit")

	def remove_sources(self):
		folder = restore.inbox_folder()
		for name in os.listdir(folder) if os.path.isdir(folder) else []:
			if name.endswith(".zip") and name.startswith(("extract-", "changed-", "b1-", "test-")):
				os.remove(os.path.join(folder, name))

	def fingerprints(self) -> dict:
		return {c.key: restore.fingerprint(c.company) for c in self.clinics}

	def extract(self, clinic) -> str:
		return restore.extract(
			clinic.company, f"extract-{clinic.key.lower()}-{frappe.generate_hash(length=6)}.zip"
		)

	def check(self, clinic, source) -> dict:
		return restore.check_now(clinic.company, source)

	def assertRefused(self, out: dict, reason: str):
		self.assertEqual(out["status"], "Refused", out["report"])
		self.assertIn(reason, out["report"]["refusals"])

	def nothing_inserted(self, before: dict):
		self.assertEqual(self.fingerprints(), before)


class TestRestoreFromBackupExtract(RestoreCase):
	def test_round_trip_restores_the_clinic_and_leaves_every_other_byte_for_byte(self):
		r = self.r
		before = self.fingerprints()
		own = stored(self.files["RX"]["own"])
		own_bytes = open(own, "rb").read()
		source = self.extract(r)
		with drill_site():
			restore.drill_wipe(r.company)
		self.assertFalse(frappe.db.exists("Patient", r.patient))
		self.assertFalse(os.path.exists(own))  # only R used it
		self.assertTrue(os.path.exists(stored(self.files["RY"]["shared"])))  # S still uses the content
		self.assertNotEqual(restore.fingerprint(r.company), before["RX"])
		for c in (self.s, self.f.A, self.f.B):
			self.assertEqual(restore.fingerprint(c.company), before[c.key], c.key)

		out = self.check(r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertEqual(out["report"]["refusals"], [])
		self.assertEqual(out["report"]["records"]["Patient"]["insert"], 2)
		done = restore.restore_now(out["log"])
		self.assertEqual(done["status"], "Restored")

		self.assertEqual(self.fingerprints(), before)
		value = frappe.db.get_value("Patient", r.patient, "patient_details")
		self.assertTrue(value.startswith(crypto.PREFIX))
		self.assertEqual(api.decrypt(value, r.company), secret("RX"))
		self.assertEqual(open(own, "rb").read(), own_bytes)
		self.assertFalse(os.path.exists(restore.staging_folder(out["log"])))

	def test_only_missing_records_are_inserted_and_live_ones_are_never_overwritten(self):
		r = self.r
		extra = frappe.get_doc(
			{"doctype": "Vital Signs", "patient": r.patient, "company": r.company, "temperature": "38"}
		).insert()
		source = self.extract(r)
		frappe.delete_doc("Vital Signs", extra.name)
		frappe.db.set_value("Vital Signs", r.vitals, "temperature", "39")  # changed after the backup
		s_before = restore.fingerprint(self.s.company)

		out = self.check(r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		vitals = out["report"]["records"]["Vital Signs"]
		self.assertEqual((vitals["insert"], vitals["skip"]), (1, vitals["source"] - 1))
		restore.restore_now(out["log"])

		self.assertEqual(frappe.db.get_value("Vital Signs", extra.name, "company"), r.company)
		self.assertEqual(frappe.db.get_value("Vital Signs", r.vitals, "temperature"), "39")
		self.assertEqual(restore.fingerprint(self.s.company), s_before)

	def test_naming_series_counters_are_raised_past_restored_names(self):
		r = self.r
		match = re.fullmatch(r"(.*?)(\d+)", r.vitals)
		prefix = match and match.group(1)
		series = frappe.qb.DocType("Series")
		if not prefix or not frappe.qb.from_(series).select(series.name).where(series.name == prefix).run():
			self.skipTest("Vital Signs isn't named by a naming series on this site")
		source = self.extract(r)
		with drill_site():
			restore.drill_wipe(r.company)
		frappe.qb.update(series).set(series.current, 0).where(series.name == prefix).run()
		out = self.check(r, source)
		restore.restore_now(out["log"])
		current = frappe.qb.from_(series).select(series.current).where(series.name == prefix).run()[0][0]
		self.assertGreaterEqual(current, int(match.group(2)))

	def test_a_failure_rolls_back_everything(self):
		r = self.r
		source = self.extract(r)
		with drill_site():
			restore.drill_wipe(r.company)
		out = self.check(r, source)
		with patch.object(restore, "_raise_series", side_effect=RuntimeError("synthetic failure")):
			done = restore.restore_now(out["log"])
		self.assertEqual(done["status"], "Failed")
		self.assertEqual(frappe.db.get_value(LOG, out["log"], "error"), "RuntimeError")
		self.assertFalse(frappe.db.exists("Patient", r.patient))
		self.assertFalse(os.path.exists(stored_url_path(source, self.files["RX"]["own"])))
		self.assertFalse(os.path.exists(restore.staging_folder(out["log"])))

	def test_files_staged_by_a_job_that_died_after_its_commit_are_put_in_place(self):
		r = self.r
		own = stored(self.files["RX"]["own"])
		source = self.extract(r)
		with drill_site():
			restore.drill_wipe(r.company)
		out = self.check(r, source)
		with patch.object(restore, "_finish_staging"):  # the worker died here
			restore.restore_now(out["log"])
		self.assertFalse(os.path.exists(own))
		self.assertTrue(os.path.isdir(restore.staging_folder(out["log"])))
		restore.daily()
		self.assertTrue(os.path.exists(own))
		self.assertFalse(os.path.exists(restore.staging_folder(out["log"])))


def stored_url_path(source: str, file_name: str) -> str:
	_manifest, records, _contents = read_source(source)
	[row] = [f for f in records["File"] if f["name"] == file_name]
	return files.stored_path(row["file_url"])


class TestRestoreFromClinicExport(RestoreCase):
	def b1_export(self, clinic) -> str:
		with patch.object(export, "_commit"):
			name = export._queue(clinic.company, export.CLINIC, export.ADMIN_SOURCE, audit_request=False)
			export.run_export(name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual(doc.status, "Ready")
		target = f"b1-{doc.name}.zip"
		os.makedirs(restore.inbox_folder(), exist_ok=True)
		with open(export.export_path(doc), "rb") as src, open(restore.inbox_path(target), "wb") as dst:
			dst.write(src.read())
		return target

	def test_a_clinic_export_restores_lost_records_and_encrypts_them_again(self):
		r = self.r
		own = stored(self.files["RX"]["own"])
		own_bytes = open(own, "rb").read()
		source = self.b1_export(r)
		# lost: the patient and its file (row and stored content)
		frappe.db.delete("Patient", {"name": r.patient})
		frappe.db.delete("File", {"name": self.files["RX"]["own"]})
		os.remove(own)
		s_before = restore.fingerprint(self.s.company)

		out = self.check(r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertEqual(out["report"]["encrypt"].get("Patient.patient_details"), 1)
		restore.restore_now(out["log"])

		value = frappe.db.get_value("Patient", r.patient, "patient_details")
		self.assertTrue(value.startswith(crypto.PREFIX))
		self.assertEqual(api.decrypt(value, r.company), secret("RX"))
		self.assertEqual(open(own, "rb").read(), own_bytes)
		self.assertEqual(restore.fingerprint(self.s.company), s_before)

	def register(self, clinic, source: str) -> None:
		"""A changed export recorded as one the platform made, to reach the checks after provenance."""
		sha = restore._sha256(restore.inbox_path(source))
		frappe.db.set_value(
			"Clinic Data Export", {"company": clinic.company, "kind": "Clinic"}, "sha256", sha
		)

	def test_the_export_manifest_lists_the_fields_it_decrypted(self):
		manifest, _records, _contents = read_source(self.b1_export(self.r))
		self.assertEqual(manifest["decrypted_fields"].get("Patient"), ["patient_details"])
		self.assertNotIn("Vital Signs", manifest["decrypted_fields"])

	def test_review_h2_values_are_encrypted_again_with_no_ciphertext_left_in_the_site(self):
		r = self.r
		source = self.b1_export(r)
		frappe.db.delete("Patient", {"name": r.patient})
		patient = frappe.qb.DocType("Patient")
		frappe.qb.update(patient).set(patient.patient_details, None).where(
			patient.patient_details.like(f"{crypto.PREFIX}%")
		).run()  # the only clinic using the field
		out = self.check(r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		restore.restore_now(out["log"])
		value = frappe.db.get_value("Patient", r.patient, "patient_details")
		self.assertTrue(value.startswith(crypto.PREFIX))
		self.assertEqual(api.decrypt(value, r.company), secret("RX"))

	def test_review_m1_ciphertext_typed_by_another_clinic_marks_no_field_encrypted(self):
		r = self.r
		frappe.db.set_value("Patient", self.s.patient, "occupation", f"{crypto.PREFIX}AAAA")
		frappe.db.set_value("Patient", r.patient, "occupation", "Teacher")
		source = self.b1_export(r)
		frappe.db.delete("Patient", {"name": r.patient})
		out = self.check(r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertNotIn("Patient.occupation", out["report"]["encrypt"])
		restore.restore_now(out["log"])
		self.assertEqual(frappe.db.get_value("Patient", r.patient, "occupation"), "Teacher")

	def test_review_h2_an_export_without_its_decrypted_fields_is_refused(self):
		source = rewrite(self.b1_export(self.r), lambda m, rec, c: m.pop("decrypted_fields"))
		self.register(self.r, source)
		self.assertRefused(self.check(self.r, source), "ExportWithoutFields")

	def test_review_h2_ciphertext_in_a_decrypted_field_is_refused(self):
		def change(m, rec, c):
			for row in rec["Patient"]:
				if row.get("patient_details"):
					row["patient_details"] = f"{crypto.PREFIX}planted"

		source = rewrite(self.b1_export(self.r), change)
		self.register(self.r, source)
		frappe.db.delete("Patient", {"name": self.r.patient})  # lost: the planted row would be inserted
		self.assertRefused(self.check(self.r, source), "PlantedCiphertext")

	def test_an_export_changed_after_it_was_made_is_refused(self):
		source = self.b1_export(self.r)
		changed = rewrite(source, lambda m, rec, c: None)  # same content, other bytes: unknown SHA-256
		out = self.check(self.r, changed)
		self.assertRefused(out, "UnknownExport")


class TestRestoreRefusals(RestoreCase):
	"""Each refusal leaves every clinic as it was."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.source = restore.extract(cls.r.company, f"class-r-{frappe.generate_hash(length=6)}.zip")
		cls.addClassCleanup(os.remove, restore.inbox_path(cls.source))

	def refused(self, source: str, reason: str, clinic=None):
		before = self.fingerprints()
		out = self.check(clinic or self.r, source)
		self.assertRefused(out, reason)
		with self.assertRaises(frappe.ValidationError):
			restore.request_restore(out["log"])
		self.nothing_inserted(before)
		return out

	def new_vitals(self, records, **values):
		row = dict(records["Vital Signs"][0], name=f"restore-test-{frappe.generate_hash(length=8)}", **values)
		records["Vital Signs"].append(row)

	def test_another_clinics_source(self):
		self.refused(self.extract(self.s), "OtherCompany")

	def test_a_record_of_another_company(self):
		self.refused(
			rewrite(self.source, lambda m, rec, c: self.new_vitals(rec, company=self.s.company)),
			"MixedCompany",
		)

	def test_a_name_of_another_clinics_record(self):
		source = rewrite(
			self.source,
			lambda m, rec, c: rec["Vital Signs"].append(dict(rec["Vital Signs"][0], name=self.s.vitals)),
		)
		self.refused(source, "Collision")

	def test_a_child_row_name_already_in_the_site(self):
		[s_link] = frappe.get_all(
			"Dynamic Link", filters={"parenttype": "Contact", "parent": self.s.contact}, pluck="name"
		)

		def change(m, rec, c):
			contact = dict(rec["Contact"][0], name=f"restore-test-{frappe.generate_hash(length=8)}")
			contact["links"] = [dict(contact["links"][0], name=s_link, parent=contact["name"])]
			rec["Contact"].append(contact)

		self.refused(rewrite(self.source, change), "Collision")

	def test_a_link_to_another_clinics_record(self):
		self.refused(
			rewrite(self.source, lambda m, rec, c: self.new_vitals(rec, patient=self.s.patient)),
			"ForeignLink",
		)

	def test_a_portal_user_of_another_clinic(self):
		def change(m, rec, c):
			rec["Patient"].append(
				dict(
					rec["Patient"][0],
					name=f"restore-test-{frappe.generate_hash(length=8)}",
					user_id=self.s.client,
				)
			)

		self.refused(rewrite(self.source, change), "PortalUser")

	def test_a_file_path_holding_another_clinics_content(self):
		s_url = frappe.db.get_value("File", self.files["RY"]["own"], "file_url")

		def change(m, rec, c):
			row = dict(rec["File"][0], name=f"restoretst{frappe.generate_hash(length=6)}", file_url=s_url)
			row["attached_to_name"] = self.r.patient
			rec["File"].append(row)
			c[f"files/{row['name']}/x.txt"] = b"synthetic other content"

		self.refused(rewrite(self.source, change), "FileCollision")

	def test_a_duplicate_name_or_a_child_of_another_record(self):
		self.refused(
			rewrite(self.source, lambda m, rec, c: rec["Vital Signs"].append(dict(rec["Vital Signs"][0]))),
			"Malformed",
		)

	def test_ciphertext_no_live_key_decrypts(self):
		other = api.encrypt(secret("RY"), self.s.company)  # another clinic's key: as a lost master key

		def change(m, rec, c):
			for row in rec["Patient"]:
				if row.get("patient_details"):
					row["name"] = f"restore-test-{frappe.generate_hash(length=8)}"
					row["patient_details"] = other
					row["user_id"] = None

		self.refused(rewrite(self.source, change), "KeyMismatch")

	def test_an_unknown_source(self):
		self.refused(rewrite(self.source, lambda m, rec, c: m.update(kind="Patient")), "UnknownSource")

	def test_an_archived_clinic(self):
		# the status is cached: rolled back with the test, the cache must go too
		self.addCleanup(frappe.clear_document_cache, "Clinic Account", self.r.company)
		with patch("frappe.enqueue"), no_commits():
			purge_due = archive(self.r.company)
		with freeze_time(purge_due):
			self.refused(self.source, "ClinicStatus")

	def test_a_company_that_is_not_a_clinic(self):
		company = make_company("Restore Not A Clinic (Test)", "RNCT")
		out = restore.check_now(company, self.source)
		self.assertIn("NotAClinic", out["report"]["refusals"])


class TestRestoreProcedure(RestoreCase):
	"""Who may restore, the dry run it needs, and what is logged."""

	def ready(self) -> tuple[str, dict]:
		source = self.extract(self.r)
		with drill_site():
			restore.drill_wipe(self.r.company)
		out = self.check(self.r, source)
		self.assertEqual(out["status"], "Ready", out["report"])
		return source, out

	def test_only_platform_admins_and_system_managers(self):
		source = self.extract(self.r)
		for user in (self.r.admin, self.r.staff, self.r.client):
			with on_host(self.r.company, user):
				with self.assertRaises(frappe.PermissionError):
					restore.request_dry_run(self.r.company, source)
		# (no request object in tests: the support-grant lookup answers "no grant")
		with (
			on_host(None, self.f.platform),
			patch.object(tenancy, "_support_grant_clinic", return_value=None),
		):
			log = restore.request_dry_run(self.r.company, source)
		self.assertEqual(frappe.db.get_value(LOG, log, "status"), "Checking")
		for user in (self.r.admin, self.r.staff):
			with on_host(self.r.company, user):
				with self.assertRaises(frappe.PermissionError):
					restore.request_restore(log)

	def test_a_source_is_a_file_name_in_the_inbox(self):
		for name in ("../site_config.json", "a/b.zip", "x.txt", "", "..zip/x.zip"):
			with self.assertRaises(frappe.ValidationError, msg=name):
				restore.request_dry_run(self.r.company, name)
		with self.assertRaises(frappe.ValidationError):
			restore.request_dry_run(self.r.company, "missing-restore-source.zip")

	def test_a_restore_needs_a_recent_dry_run_that_passed(self):
		_source, out = self.ready()
		with freeze_time(add_to_date(now_datetime(), hours=restore.VALID_HOURS + 1)):
			with self.assertRaises(frappe.ValidationError):
				restore.request_restore(out["log"])
		restore.request_restore(out["log"])
		with self.assertRaises(frappe.ValidationError):  # already queued
			restore.request_restore(out["log"])

	def test_a_site_changed_since_the_dry_run_is_refused(self):
		_source, out = self.ready()
		# a record of the source is back in the site meanwhile: the plan is no longer the dry run's
		frappe.get_doc(
			{
				"doctype": "Patient",
				"first_name": "Restore Changed",
				"sex": "Female",
				"company": self.r.company,
			}
		).insert(set_name=self.r.patient)
		done = restore.restore_now(out["log"])
		self.assertEqual(done["status"], "Refused")
		self.assertEqual(frappe.db.get_value(LOG, out["log"], "error"), "ChangedSinceDryRun")
		self.assertFalse(frappe.db.exists("Vital Signs", self.r.vitals))

	def test_a_source_changed_since_the_dry_run_is_refused(self):
		source, out = self.ready()
		manifest, records, contents = read_source(source)
		records["Vital Signs"] = []
		write_source(source, manifest, records, contents)
		done = restore.restore_now(out["log"])
		self.assertEqual(done["status"], "Refused")
		self.assertEqual(frappe.db.get_value(LOG, out["log"], "error"), "ChangedSinceDryRun")
		self.assertFalse(frappe.db.exists("Patient", self.r.patient))

	def test_the_log_holds_counts_never_names_or_values_and_the_clinic_trail_records_it(self):
		_source, out = self.ready()
		restore.restore_now(out["log"])
		log = frappe.get_doc(LOG, out["log"])
		self.assertEqual(log.status, "Restored")
		blob = json.dumps(log.as_dict(), default=str)
		for needle in (self.r.patient, self.r.vitals, self.r.contact, secret("RX"), "restore-own-RX"):
			self.assertNotIn(needle, blob)
		self.assertTrue(
			frappe.db.exists(
				"Clinic Audit Log",
				{"company": self.r.company, "reference_doctype": LOG, "reference_name": out["log"]},
			)
		)
		with self.assertRaises(frappe.PermissionError):
			log.delete(ignore_permissions=True)

	def test_review_m6_drill_wipe_runs_only_on_a_drill_site(self):
		with self.assertRaises(frappe.PermissionError):
			restore.drill_wipe(self.r.company)
		# `bench set-config -g`: the flag in the common config reaches frappe.conf of every site
		with patch.dict(frappe.local.conf, {"restore_drill_site": 1}):
			with self.assertRaises(frappe.PermissionError):
				restore.drill_wipe(self.r.company)
		# the flag in the site's own config, on a site whose name isn't a drill's
		with patch.object(restore, "_own_site_config", return_value={"restore_drill_site": 1}):
			with self.assertRaises(frappe.PermissionError):
				restore.drill_wipe(self.r.company)
		self.assertTrue(frappe.db.exists("Patient", self.r.patient))

	def test_review_l2_a_clinic_member_or_support_user_with_a_platform_role_is_refused(self):
		source = self.extract(self.r)
		give_role_past_guards(self.r.staff, "Platform Admin")  # the User guards refuse it (specs/029)
		with on_host(self.r.company, self.r.staff):
			with self.assertRaises(frappe.PermissionError):
				restore.request_dry_run(self.r.company, source)
		# a support user under a grant to the clinic: the clinic's access class
		with patch("clinic_network.tenancy._support_grant_clinic", return_value=self.r.company):
			with on_host(self.r.company, self.f.platform):
				with self.assertRaises(frappe.PermissionError):
					restore.request_dry_run(self.r.company, source)


class TestReviewFindings(RestoreCase):
	"""Independent review of 2026-12-01 (spec.md, "Independent review"): each finding's reproduction.
	Every refusal leaves the four clinics as they were."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.source = restore.extract(cls.r.company, f"class-rv-{frappe.generate_hash(length=6)}.zip")
		cls.addClassCleanup(os.remove, restore.inbox_path(cls.source))

	def refused(self, source: str, reason: str, **kwargs):
		before = self.fingerprints()
		out = restore.check_now(self.r.company, source, **kwargs)
		self.assertRefused(out, reason)
		self.nothing_inserted(before)
		return out

	def new_vitals(self, records, **values) -> str:
		row = dict(records["Vital Signs"][0], name=f"restore-test-{frappe.generate_hash(length=8)}", **values)
		records["Vital Signs"].append(row)
		return row["name"]

	# H1: names compared as the database compares them

	def test_h1_a_case_variant_link_to_another_clinics_record(self):
		variant = self.s.patient.swapcase()
		self.refused(
			rewrite(self.source, lambda m, rec, c: self.new_vitals(rec, patient=variant)), "LooseName"
		)

	def test_h1_a_trailing_space_link_to_another_clinics_record(self):
		spaced = self.s.patient + " "
		self.refused(
			rewrite(self.source, lambda m, rec, c: self.new_vitals(rec, patient=spaced)), "LooseName"
		)

	def test_h1_a_case_variant_dynamic_link(self):
		def change(m, rec, c):
			contact = dict(rec["Contact"][0], name=f"restore-test-{frappe.generate_hash(length=8)}")
			link = dict(
				contact["links"][0], name=f"rt{frappe.generate_hash(length=8)}", parent=contact["name"]
			)
			link["link_name"] = self.s.patient.swapcase()
			contact["links"] = [link]
			rec["Contact"].append(contact)

		self.refused(rewrite(self.source, change), "LooseName")

	def test_h1_a_case_variant_attached_to_name(self):
		def change(m, rec, c):
			row = dict(rec["File"][0], name=f"restoretst{frappe.generate_hash(length=6)}")
			row.update(attached_to_doctype="Patient", attached_to_name=self.s.patient.upper(), file_url=None)
			row["is_folder"] = 0
			row["file_url"] = "https://example.com/synthetic.txt"
			rec["File"].append(row)

		self.refused(rewrite(self.source, change), "LooseName")

	def test_h1_a_case_variant_of_another_clinics_record_or_child_name(self):
		self.refused(
			rewrite(
				self.source,
				lambda m, rec, c: rec["Vital Signs"].append(
					dict(rec["Vital Signs"][0], name=self.s.vitals.lower())
				),
			),
			"Collision",
		)
		[s_link] = frappe.get_all(
			"Dynamic Link", filters={"parenttype": "Contact", "parent": self.s.contact}, pluck="name"
		)

		def change(m, rec, c):
			contact = dict(rec["Contact"][0], name=f"restore-test-{frappe.generate_hash(length=8)}")
			contact["links"] = [dict(contact["links"][0], name=s_link.upper() + " ", parent=contact["name"])]
			rec["Contact"].append(contact)

		self.refused(rewrite(self.source, change), "Collision")

	def test_h1_two_source_names_the_database_holds_as_one(self):
		def change(m, rec, c):
			name = f"restore-test-{frappe.generate_hash(length=8)}"
			rec["Vital Signs"].append(dict(rec["Vital Signs"][0], name=name))
			rec["Vital Signs"].append(dict(rec["Vital Signs"][0], name=name.upper()))

		self.refused(rewrite(self.source, change), "Malformed")

	# M2: portal and practitioner users

	def test_m2_a_portal_user_holding_a_superuser_role(self):
		user = "restore-sm@platform.test"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": "Restore SM",
					"roles": [{"role": "System Manager"}],
				}
			).insert()
		self.refused(rewrite(self.source, self.patient_with_user(user)), "PortalUser")

	def test_m2_a_portal_user_that_is_clinic_staff_or_missing_or_a_variant(self):
		for user in (self.r.staff, "nobody-restore@clinic-rx.test", self.r.client.upper(), "Administrator"):
			with self.subTest(user=user):
				self.refused(rewrite(self.source, self.patient_with_user(user)), "PortalUser")

	def patient_with_user(self, user):
		def change(m, rec, c):
			row = dict(rec["Patient"][0], name=f"restore-test-{frappe.generate_hash(length=8)}", user_id=user)
			row["patient_details"] = None
			rec["Patient"].append(row)

		return change

	def test_m2_a_practitioner_user_of_another_clinic(self):
		def change(m, rec, c):
			row = dict(
				rec["Healthcare Practitioner"][0],
				name=f"restore-test-{frappe.generate_hash(length=8)}",
				user_id=self.s.staff,
			)
			rec["Healthcare Practitioner"].append(row)

		self.refused(rewrite(self.source, change), "PractitionerUser")

	# M3: files of clinic records stay private

	def test_m3_a_public_file_of_a_clinic_record(self):
		name = self.files["RX"]["own"]
		base = os.path.basename(stored(name))

		def change(m, rec, c):
			for row in rec["File"]:
				if row["name"] == name:
					row.update(is_private=0, file_url=f"/files/{base}")

		source = rewrite(self.source, change)
		frappe.db.delete("File", {"name": name})
		self.refused(source, "PublicFile")
		self.assertFalse(
			files.stored_path(f"/files/{base}") and os.path.exists(files.stored_path(f"/files/{base}"))
		)

	# M4: backup extracts are signed

	def test_m4_a_changed_extract_or_a_relabelled_source_is_refused(self):
		with zipfile.ZipFile(restore.inbox_path(self.source)) as zf:
			signature = zf.read(restore.SIGNATURE)

		def changed_keeping_the_signature(m, rec, c):
			self.new_vitals(rec)
			c[restore.SIGNATURE] = signature  # read_source keeps files/ only: put the old one back

		self.refused(rewrite(self.source, changed_keeping_the_signature, sign=False), "BadSignature")
		self.refused(rewrite(self.source, lambda m, rec, c: None, sign=False), "BadSignature")  # none
		with patch.object(crypto, "derived_key", return_value=b"x" * 32):  # another master key
			self.refused(self.source, "BadSignature")

	# L1: missing link targets

	def test_l1_a_link_to_a_clinic_record_that_exists_nowhere(self):
		source = rewrite(self.source, lambda m, rec, c: self.new_vitals(rec, patient="restore-test-nobody"))
		self.refused(source, "MissingLink")
		self.refused(source, "MissingLink", allow_missing_links=True)  # never waived

	def test_l1_a_link_to_a_global_record_that_exists_nowhere(self):
		def change(m, rec, c):
			row = dict(
				rec["Patient"][0], name=f"restore-test-{frappe.generate_hash(length=8)}", sex="Nobody Gender"
			)
			row.update(user_id=None, patient_details=None)
			rec["Patient"].append(row)

		source = rewrite(self.source, change)
		out = self.refused(source, "MissingGlobalLink")
		self.assertEqual(out["report"]["missing_links"].get("Patient.sex"), 1)
		out = restore.check_now(self.r.company, source, allow_missing_links=True)
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertTrue(frappe.db.get_value(LOG, out["log"], "allow_missing_links"))

	# L3: unstamped files only on clinic records of the source

	def test_l3_an_unstamped_file_attached_to_a_non_clinic_record(self):
		def change(m, rec, c):
			rec["Item"] = [{"name": "restore-test-item", "company": self.r.company}]
			row = dict(rec["File"][0], name=f"restoretst{frappe.generate_hash(length=6)}", company=None)
			row.update(attached_to_doctype="Item", attached_to_name="restore-test-item")
			row["file_url"] = "https://example.com/synthetic.txt"
			rec["File"].append(row)

		self.refused(rewrite(self.source, change), "MixedCompany")

	# L4: size limits from the ZIP's own directory

	def test_l4_too_many_or_too_large_members(self):
		with patch.object(restore, "MAX_MEMBERS", 3):
			self.refused(self.source, "TooLarge")
		with patch.object(restore, "MAX_MEMBER_BYTES", 10):
			self.refused(self.source, "TooLarge")
		with patch.object(restore, "MAX_TOTAL_BYTES", 100):
			self.refused(self.source, "TooLarge")

	# L6: a naming series is never pushed far past its counter

	def test_l6_a_name_far_beyond_its_series_counter(self):
		match = re.fullmatch(r"(.*?)(\d+)", self.r.vitals)
		series = frappe.qb.DocType("Series")
		current = (
			match
			and frappe.qb.from_(series).select(series.current).where(series.name == match.group(1)).run()
		)
		if not current:
			self.skipTest("Vital Signs isn't named by a naming series on this site")
		far = f"{match.group(1)}{current[0][0] + restore.MAX_SERIES_JUMP + 1:0{len(match.group(2))}d}"

		def change(m, rec, c):
			rec["Vital Signs"].append(dict(rec["Vital Signs"][0], name=far))

		self.refused(rewrite(self.source, change), "SeriesJump")

	# L7: the drill proves the master key opens the clinic's key

	def test_l7_key_check_proves_the_master_key(self):
		self.assertTrue(restore.key_check(self.r.company)["unwraps"])
		with patch.object(crypto, "_master_key", return_value=b"y" * 32):
			crypto.tenancy.local_cache("clinic_data_keys").pop(self.r.company, None)
			self.assertFalse(restore.key_check(self.r.company)["unwraps"])
		crypto.tenancy.local_cache("clinic_data_keys").pop(self.r.company, None)


class TestWave2IsolationReview(RestoreCase):
	"""Wave 2 isolation review H3, restore half (spec 3.4, 3.5, 11; specs/010-restore). The database
	compares `file_url` without case, accents or trailing spaces (utf8mb4_unicode_ci); the disk is
	case-sensitive. A restored row whose URL the database holds equal to another clinic's stored file
	is the setup for downloading that file (specs/028-private-file-case): refused as `FileCollision`,
	and nothing is written, on disk or in the database."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.source = restore.extract(cls.r.company, f"class-h3-{frappe.generate_hash(length=6)}.zip")
		cls.addClassCleanup(os.remove, restore.inbox_path(cls.source))

	def setUp(self):
		super().setUp()
		key = frappe.generate_hash(length=8)
		self.url = f"/private/files/scan-{key}.txt"  # what R's source restores
		self.path = files.stored_path(self.url)
		self.addCleanup(self.remove, self.path)

	@staticmethod
	def remove(path: str):
		if os.path.lexists(path):
			os.remove(path)

	def store_for_s(self, url: str) -> str:
		"""S stores a file under `url` (its row and its content on disk); returns its row's name."""
		name = attach_file("Patient", self.s.patient, f"s-{frappe.generate_hash(length=8)}.txt", b"S's scan")
		stored_at = stored(name)
		target = files.stored_path(url)
		self.addCleanup(self.remove, stored_at)
		self.addCleanup(self.remove, target)
		os.replace(stored_at, target)
		# the URL of a file stored before the case guard of specs/028, or by another route
		frappe.db.set_value("File", name, "file_url", url, update_modified=False)
		return name

	def with_scan(self, m, rec, c):
		row = dict(rec["File"][0], name=f"restoretst{frappe.generate_hash(length=6)}", file_url=self.url)
		row.update(attached_to_doctype="Patient", attached_to_name=self.r.patient, is_private=1)
		row.update(file_name=os.path.basename(self.url), content_hash=None)
		rec["File"].append(row)
		c[f"files/{row['name']}/{os.path.basename(self.url)}"] = b"synthetic R scan"

	def refused_writing_nothing(self, variant: str):
		self.store_for_s(variant)
		self.assertTrue(os.path.isfile(files.stored_path(variant)))
		if os.path.lexists(self.path):
			self.skipTest("the site's files folder is case-insensitive: the variant is the same file")
		source = rewrite(self.source, self.with_scan)
		before = self.fingerprints()
		out = self.check(self.r, source)
		self.assertRefused(out, "FileCollision")
		self.assertGreaterEqual(out["report"]["files"]["collisions"], 1)
		self.assertEqual(out["report"]["files"]["write"], 0)
		with self.assertRaises(frappe.ValidationError):
			restore.request_restore(out["log"])
		self.nothing_inserted(before)
		self.assertFalse(os.path.lexists(self.path))

	def test_h3_a_case_variant_of_another_clinics_stored_file(self):
		prefix, name = self.url.rsplit("/", 1)
		self.refused_writing_nothing(f"{prefix}/{name[0].upper()}{name[1:]}")  # Scan-<key>.txt

	def test_h3_a_trailing_space_variant_of_another_clinics_stored_file(self):
		self.refused_writing_nothing(f"{self.url} ")

	def test_h3_an_accented_variant_of_another_clinics_stored_file(self):
		"""PR #51 review L2: the column's collation ignores accents too (`scán` for `scan`)."""
		prefix, name = self.url.rsplit("/", 1)
		self.refused_writing_nothing(f"{prefix}/scán{name[4:]}")

	def test_h3_an_identical_file_already_on_disk_does_not_skip_the_check(self):
		"""PR #51 review M1: the orphan of a deleted R row, with the same content, sits at the path;
		reusing it would still insert a URL the database holds equal to S's."""
		prefix, name = self.url.rsplit("/", 1)
		variant = f"{prefix}/{name[0].upper()}{name[1:]}"
		self.store_for_s(variant)
		if os.path.lexists(self.path):
			self.skipTest("the site's files folder is case-insensitive: the variant is the same file")
		with open(self.path, "wb") as orphan:
			orphan.write(b"synthetic R scan")
		before = self.fingerprints()
		out = self.check(self.r, rewrite(self.source, self.with_scan))
		self.assertRefused(out, "FileCollision")
		self.assertEqual(out["report"]["files"]["reuse"], 0)
		self.nothing_inserted(before)

	def test_h3_an_identical_file_already_on_disk_is_reused_without_a_variant(self):
		"""The control for M1: same content at the same path, no other spelling, is reused."""
		with open(self.path, "wb") as orphan:
			orphan.write(b"synthetic R scan")
		out = self.check(self.r, rewrite(self.source, self.with_scan))
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertEqual(out["report"]["files"]["reuse"], 1)

	def test_h3_a_variant_stored_after_the_dry_run_is_refused_at_restore(self):
		"""PR #51 review L1: the restore job checks again; a variant stored since the dry run makes
		the plan differ, and nothing is written."""
		out = self.check(self.r, rewrite(self.source, self.with_scan))
		self.assertEqual(out["status"], "Ready", out["report"])
		prefix, name = self.url.rsplit("/", 1)
		self.store_for_s(f"{prefix}/{name[0].upper()}{name[1:]}")
		if os.path.lexists(self.path):
			self.skipTest("the site's files folder is case-insensitive: the variant is the same file")
		before = self.fingerprints()
		done = restore.restore_now(out["log"])
		self.assertEqual(done["status"], "Refused")
		self.assertEqual(frappe.db.get_value(LOG, out["log"], "error"), "ChangedSinceDryRun")
		self.nothing_inserted(before)
		self.assertFalse(os.path.lexists(self.path))

	def test_h3_without_the_variant_the_same_source_writes_the_file(self):
		"""The control: the refusal above comes from the variant alone."""
		out = self.check(self.r, rewrite(self.source, self.with_scan))
		self.assertEqual(out["status"], "Ready", out["report"])
		self.assertEqual(out["report"]["files"]["write"], 1)
