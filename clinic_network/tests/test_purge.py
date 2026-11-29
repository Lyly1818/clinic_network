"""Purge of one clinic, 90 days after cancellation (spec 3.5, 3.6, 11; specs/006-export-purge US4).

Written before clinic_network.data.purge existed. Two clinics of their own (P is purged, Q must
stay byte-for-byte), with records, child rows, files (one with the same content in both, which
Frappe stores once), users, versions, shares, deleted-document copies and sealed audit rows.
"""

import hashlib
import json
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time

from clinic_network import api, audit, data, lifecycle, tenancy
from clinic_network.data import export, purge
from clinic_network.tests.data_helpers import archive, attach_file, no_commits, throwaway_clinic
from clinic_network.tests.fixtures import ensure_master_key, make_two_clinics

SHARED = b"synthetic content stored once for both clinics"


def file_path(name: str) -> str:
	return frappe.get_doc("File", name).get_full_path()


def snapshot(company: str) -> str:
	"""Everything of `company` that the purge of another clinic must not touch, as one string."""
	out = {}
	names_by_doctype = {}
	for dt in data.clinic_doctypes():
		rows = data.rows(dt, {"company": company})
		if not rows:
			continue
		names = [r["name"] for r in rows]
		names_by_doctype[dt] = names
		out[dt] = rows
		for fieldname, child in data.child_tables(dt):
			out[f"{dt}.{fieldname}"] = data.child_rows(dt, fieldname, child, names)
	out["files"] = {
		f.name: hashlib.sha256(open(file_path(f.name), "rb").read()).hexdigest()
		for f in frappe.get_all("File", filters={"company": company, "is_folder": 0})
	}
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user"
	)
	out["users"] = data.rows("User", {"name": ["in", members]}) if members else []
	out["user_permissions"] = data.rows("User Permission", {"user": ["in", members]}) if members else []
	out["versions"] = [
		v
		for dt, names in names_by_doctype.items()
		for v in data.rows("Version", {"ref_doctype": dt, "docname": ["in", names]})
	]
	out["shares"] = [
		s
		for dt, names in names_by_doctype.items()
		for s in data.rows("DocShare", {"share_doctype": dt, "share_name": ["in", names]})
	]
	out["account"] = data.rows("Clinic Account", {"name": company})
	out["domains"] = data.rows("Clinic Domain", {"company": company})
	out["seals"] = data.rows("Clinic Audit Seal", {"company": company})
	out["deleted"] = [
		d
		for d in data.rows("Deleted Document", {})
		if json.loads(d["data"] or "{}").get("company") == company
	]
	return json.dumps(out, default=str, sort_keys=True)


class TestPurge(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()  # Clinic A and B of the shared fixture must survive too
		cls.p = throwaway_clinic("P", "Purge Clinic P (Test)", "PCPT")
		cls.q = throwaway_clinic("Q", "Purge Clinic Q (Test)", "PCQT")
		frappe.db.set_value("Clinic Account", cls.p.company, "primary_contact", cls.p.admin)
		frappe.clear_document_cache("Clinic Account", cls.p.company)
		cls.files = {}
		for c in (cls.p, cls.q):
			key = c.key
			frappe.db.set_value(
				"Patient", c.patient, "patient_details", api.encrypt(f"synthetic secret {key}", c.company)
			)
			cls.files[key] = {
				"own": attach_file(
					"Patient", c.patient, f"own-{key}.txt", f"synthetic own file {key}".encode()
				),
				"shared": attach_file("Vital Signs", c.vitals, f"shared-{key}.txt", SHARED),
			}
			frappe.get_doc(
				{
					"doctype": "Comment",
					"comment_type": "Comment",
					"reference_doctype": "Patient",
					"reference_name": c.patient,
					"content": f"synthetic comment {key}",
				}
			).insert()
			frappe.get_doc(
				{
					"doctype": "Version",
					"ref_doctype": "Patient",
					"docname": c.patient,
					"data": json.dumps({"changed": [["patient_details", "a", "b"]]}),
				}
			).insert()
			frappe.share.add("Patient", c.patient, user=c.staff, read=1)
			gone = frappe.get_doc(
				{"doctype": "Vital Signs", "patient": c.patient, "company": c.company, "temperature": "38"}
			).insert()
			frappe.delete_doc("Vital Signs", gone.name)  # leaves a Deleted Document copy
			patient = frappe.get_doc("Patient", c.patient)
			audit.write_entries([audit._entry(patient, "read", None)])
			audit.seal_company(c.company)
		cls.item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "Purge Test Item (Test)",
				"item_group": "All Item Groups",
				"stock_uom": "Nos",
				"item_defaults": [{"company": cls.p.company}, {"company": cls.q.company}],
			}
		).insert()
		tenancy.clear_membership_cache()

	def setUp(self):
		commits = no_commits()
		commits.start()
		self.addCleanup(commits.stop)
		for name in ("_commit", "_rollback"):  # the purge commits per batch; tests roll back
			patcher = patch.object(purge, name)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_a_purge_is_refused_unless_the_lifecycle_allows_it(self):
		def counts():
			return {dt: frappe.db.count(dt, {"company": self.p.company}) for dt in data.clinic_doctypes()}

		before = counts()
		self.assertIsNone(purge.run(self.p.company))  # Active
		with patch("frappe.enqueue"):
			lifecycle.cancel(self.p.company, "synthetic: clinic cancelled", "Clinic")
		self.assertIsNone(purge.run(self.p.company))  # Cancelled: export window running
		lifecycle.transition(self.p.company, "Active", "synthetic: reactivated", "Platform Admin")
		frappe.db.delete("Clinic Data Export", {"company": self.p.company})
		self.assertEqual(counts(), before)
		self.assertTrue(frappe.db.get_value("Clinic Account", self.p.company, "wrapped_data_key"))
		self.assertFalse(frappe.db.exists("Clinic Purge Log", {"company": self.p.company}))

	def test_b_purge_removes_the_clinic_and_leaves_every_other_byte_for_byte(self):
		p, q = self.p, self.q
		with patch("frappe.enqueue"):
			purge_due = archive(p.company)
		p_names = {
			dt: frappe.get_all(dt, filters={"company": p.company}, pluck="name")
			for dt in data.clinic_doctypes()
		}
		p_names = {dt: names for dt, names in p_names.items() if names}
		p_users = [p.admin, p.staff, p.client]
		self.assertTrue(frappe.db.exists("Contact", {"user": p.staff}))  # Frappe's own contact of the user
		own_contacts = frappe.db.count(
			"Contact", {"user": ["in", [p.staff, p.client]], "company": ["is", "not set"]}
		)
		p_paths = {k: file_path(n) for k, n in self.files["P"].items()}
		self.assertEqual(p_paths["shared"], file_path(self.files["Q"]["shared"]))  # stored once
		os.makedirs(os.path.dirname(export.folder_path(p.company)), exist_ok=True)
		os.makedirs(export.folder_path(p.company), exist_ok=True)
		before = {c: snapshot(c) for c in (q.company, self.f.A.company, self.f.B.company)}
		# (the anchor file is written after commit, which tests don't do: compare, don't expect [])
		chain_before = audit.verify_chain(q.company)

		with freeze_time(purge_due):
			self.assertTrue(lifecycle.purge_allowed(p.company))
			# interrupted after the first batch: the next run carries on
			calls = []

			def crash_after_first_batch():
				calls.append(1)
				if len(calls) == 2:
					raise RuntimeError("synthetic: worker killed")

			with (
				patch.object(purge, "BATCH", 2),
				patch.object(purge, "_commit", side_effect=crash_after_first_batch),
			):
				log = purge.run(p.company)
			self.assertEqual(frappe.db.get_value("Clinic Purge Log", log, "status"), "Failed")
			self.assertFalse(frappe.db.get_value("Clinic Account", p.company, "purged_on"))
			self.assertTrue(frappe.db.get_value("Clinic Account", p.company, "wrapped_data_key"))
			with patch.object(purge, "BATCH", 2):
				self.assertEqual(purge.run(p.company), log)

		# nothing of P remains
		for dt, names in p_names.items():
			with self.subTest(doctype=dt):
				self.assertFalse(frappe.get_all(dt, filters={"company": p.company}, pluck="name"))
				for fieldname, child in data.child_tables(dt):
					self.assertFalse(data.child_rows(dt, fieldname, child, names), (dt, fieldname))
				self.assertFalse(
					frappe.get_all("Version", filters={"ref_doctype": dt, "docname": ["in", names]})
				)
				self.assertFalse(
					frappe.get_all("DocShare", filters={"share_doctype": dt, "share_name": ["in", names]})
				)
		self.assertFalse(os.path.exists(p_paths["own"]))
		self.assertTrue(os.path.exists(p_paths["shared"]))  # Q's File row still uses it
		self.assertFalse(os.path.exists(export.folder_path(p.company)))
		self.assertFalse(
			[
				d
				for d in data.rows("Deleted Document", {})
				if json.loads(d["data"] or "{}").get("company") == p.company
			]
		)
		self.assertFalse(frappe.get_all("Clinic Audit Seal", filters={"company": p.company}))
		self.assertFalse(
			frappe.get_all("User Permission", filters={"allow": "Company", "for_value": p.company})
		)
		for user in (p.staff, p.client):
			self.assertFalse(frappe.db.exists("User", user), user)
			self.assertFalse(frappe.db.exists("Contact", {"user": user}), user)
		# a shared record keeps only the other clinics' rows
		defaults = frappe.get_all("Item Default", filters={"parent": self.item.name}, pluck="company")
		self.assertEqual(defaults, [q.company])
		# the primary contact is kept for the Clinic Account, disabled and in no clinic (D3)
		self.assertEqual(frappe.db.get_value("User", p.admin, "enabled"), 0)
		self.assertFalse(frappe.get_all("User Permission", filters={"user": p.admin}))
		self.assertEqual(tenancy.user_clinics(p.admin), frozenset())
		self.assertFalse(
			frappe.db.exists("Deleted Document", {"deleted_doctype": "User", "deleted_name": ["in", p_users]})
		)

		account = frappe.get_doc("Clinic Account", p.company)
		self.assertFalse(account.wrapped_data_key)
		self.assertEqual(account.status, lifecycle.ARCHIVED)
		self.assertTrue(account.purged_on)
		self.assertTrue(frappe.db.exists("Company", p.company))  # D4
		[purged] = frappe.get_all(
			"Clinic Lifecycle Event", filters={"company": p.company, "event": "Purged"}, pluck="reason"
		)
		self.assertTrue(purged)

		log = frappe.get_doc("Clinic Purge Log", log)
		self.assertEqual((log.status, log.attempts), ("Done", 2))
		counts = json.loads(log.deleted)
		expected = {dt: len(n) for dt, n in p_names.items()}
		expected["Contact"] += own_contacts
		self.assertEqual({dt: counts.get(dt) for dt in p_names}, expected)
		self.assertEqual(log.users_deleted, 2)
		self.assertGreaterEqual(log.files_deleted, 1)
		for name in (p.patient, "Patient P", p.admin):
			self.assertNotIn(name, log.as_json())

		# every other clinic is untouched
		for company, snap in before.items():
			with self.subTest(company=company):
				self.assertEqual(snapshot(company), snap)
		self.assertEqual(audit.verify_chain(q.company), chain_before)
		self.assertEqual(
			api.decrypt(frappe.db.get_value("Patient", q.patient, "patient_details"), q.company),
			"synthetic secret Q",
		)

		# a purged clinic is never purged again
		with freeze_time(purge_due):
			self.assertFalse(lifecycle.purge_allowed(p.company))
			self.assertIsNone(purge.run(p.company))

	def test_daily_enqueues_only_clinics_due(self):
		with (
			patch("frappe.enqueue") as enqueue,
			patch.object(lifecycle, "purge_allowed", side_effect=lambda c: c == self.q.company),
		):
			frappe.db.set_value(
				"Clinic Account", self.q.company, {"status": "Archived"}, update_modified=False
			)
			try:
				purge.daily()
			finally:
				frappe.db.set_value(
					"Clinic Account", self.q.company, {"status": "Active"}, update_modified=False
				)
		jobs = [c for c in enqueue.call_args_list if c.args[0] == "clinic_network.data.purge.run"]
		self.assertEqual([c.kwargs["company"] for c in jobs], [self.q.company])
		self.assertEqual(jobs[0].kwargs["job_id"], f"clinic_purge::{self.q.company}")
		self.assertTrue(jobs[0].kwargs["deduplicate"])
