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

from clinic_network import api, crypto
from clinic_network.data import export, files, restore
from clinic_network.tests.data_helpers import (
	archive,
	attach_file,
	no_commits,
	on_host,
	throwaway_clinic,
)
from clinic_network.tests.fixtures import ensure_master_key, make_company, make_two_clinics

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


def write_source(name: str, manifest: dict, records: dict, contents: dict) -> str:
	with zipfile.ZipFile(restore.inbox_path(name), "w") as zf:
		zf.writestr("manifest.json", json.dumps(manifest, default=str))
		for dt, rows in records.items():
			zf.writestr(f"records/{dt}.json", json.dumps(rows, default=str))
		for member, content in contents.items():
			zf.writestr(member, content)
	return name


def rewrite(source: str, change) -> str:
	"""A copy of `source` changed by change(manifest, records, contents), in the inbox."""
	manifest, records, contents = read_source(source)
	change(manifest, records, contents)
	return write_source(f"changed-{frappe.generate_hash(length=8)}.zip", manifest, records, contents)


@contextmanager
def drill_site():
	with patch.dict(frappe.local.conf, {"restore_drill_site": 1}):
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

	def test_declared_encrypted_fields_are_encrypted(self):
		r = self.r
		source = self.b1_export(r)
		frappe.db.delete("Vital Signs", {"name": r.vitals})
		hooks = {"clinic_encrypted_fields": {"Vital Signs": ["temperature"]}}
		real = frappe.get_hooks
		with patch.object(
			frappe, "get_hooks", side_effect=lambda h=None, *a, **k: hooks.get(h) or real(h, *a, **k)
		):
			out = self.check(r, source)
			self.assertEqual(out["report"]["encrypt"].get("Vital Signs.temperature"), 1)
			restore.restore_now(out["log"])
		value = frappe.db.get_value("Vital Signs", r.vitals, "temperature")
		self.assertEqual(api.decrypt(value, r.company), "37")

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

		self.refused(rewrite(self.source, change), "OtherClinicUser")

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
		with on_host(None, self.f.platform):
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

	def test_drill_wipe_runs_only_on_a_drill_site(self):
		with self.assertRaises(frappe.PermissionError):
			restore.drill_wipe(self.r.company)
		self.assertTrue(frappe.db.exists("Patient", self.r.patient))
