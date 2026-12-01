"""Purge of one clinic, 90 days after cancellation (spec 3.5, 3.6, 11; specs/006-export-purge US4).

Written before clinic_network.data.purge existed. Two clinics of their own (P is purged, Q must
stay byte-for-byte), with records, child rows, files (one with the same content in both, which
Frappe stores once), users, versions, shares, deleted-document copies and sealed audit rows.
Review fixes (PR 15) added: planted file paths, global search and password rows, a record name
reused by the other clinic, the users' own framework rows, a crash inside a record batch with a
real rollback, and the audit log kept (decision D5).
The clinic's addresses (review N4-S3 of PR 19): after the purge none of its hosts resolves to it.
The signup that made the clinic (decision D11): kept, without the request's IP.
"""

import hashlib
import json
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time
from frappe.utils import add_to_date, now_datetime
from frappe.utils.global_search import sync_value
from frappe.utils.password import set_encrypted_password

from clinic_network import api, audit, data, domains, lifecycle, provisioning, tenancy
from clinic_network.data import export, purge
from clinic_network.tests.data_helpers import (
	archive,
	attach_file,
	no_commits,
	planted_file,
	table_rows,
	throwaway_clinic,
)
from clinic_network.tests.fixtures import ensure_master_key, make_two_clinics
from clinic_network.tests.provisioning_helpers import PLATFORM_DOMAIN, configure

SHARED = b"synthetic content stored once for both clinics"
FRAMEWORK_TABLES = ("__global_search", "__Auth")
USER_ROWS = (("Activity Log", "user"), ("Notification Log", "for_user"))
CLAIM = "Clinic Domain Claim"
HOLD = "Clinic Reset Hold"
SIGNUP = "Clinic Signup"
SIGNUP_IP = "203.0.113.7"  # documentation range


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
	members += frappe.get_all(
		"Patient", filters={"company": company, "user_id": ["is", "set"]}, pluck="user_id"
	)
	members = sorted(set(members))
	for table in FRAMEWORK_TABLES:
		out[table] = [r for dt, names in names_by_doctype.items() for r in table_rows(table, dt, names)]
	for dt, field in USER_ROWS:
		out[dt] = data.rows(dt, {field: ["in", members]}) if members else []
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
	out["claims"] = data.rows(CLAIM, {"company": company})
	out["holds"] = data.rows(HOLD, {"company": company})
	out["signup"] = data.rows(SIGNUP, {"company": company})
	out["seals"] = data.rows("Clinic Audit Seal", {"company": company})
	out["audit"] = data.rows("Clinic Audit Log", {"company": company})
	out["deleted"] = [
		d
		for d in data.rows("Deleted Document", {})
		if json.loads(d["data"] or "{}").get("company") == company
	]
	return json.dumps(out, default=str, sort_keys=True)


class PurgeCase(IntegrationTestCase):
	def setUp(self):
		commits = no_commits()
		commits.start()
		self.addCleanup(commits.stop)
		# The purge commits per batch and rolls back a failed one. Tests can't commit: a savepoint
		# stands in for each commit, and a rollback goes back to the latest one, as it would.
		self.crashes, self.record_commits, self.in_records = [], 0, False
		for name, fake in (("_commit", self.fake_commit), ("_rollback", self.fake_rollback)):
			patcher = patch.object(purge, name, side_effect=fake)
			patcher.start()
			self.addCleanup(patcher.stop)
		real_doctype = purge._Purge._doctype

		def tracking(purger, doctype):
			self.in_records = True  # past the users step
			return real_doctype(purger, doctype)

		patcher = patch.object(purge._Purge, "_doctype", tracking)
		patcher.start()
		self.addCleanup(patcher.stop)
		# DNS: a purge test never asks a real resolver; `records` is what the fake one answers.
		self.records: dict[str, list[str]] = {}
		patcher = patch.object(
			domains, "txt_records", side_effect=lambda name: list(self.records.get(name, []))
		)
		patcher.start()
		self.addCleanup(patcher.stop)

	def fake_commit(self):
		if self.in_records:
			self.record_commits += 1
		for crash in list(self.crashes):
			if crash():  # a worker killed while committing: this batch is lost
				self.crashes.remove(crash)
				raise RuntimeError("synthetic: worker killed")
		frappe.db.savepoint("purge_test")

	def fake_rollback(self):
		frappe.db.rollback(save_point="purge_test")
		self.in_records = False


class TestPurge(PurgeCase):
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
		# R1: P's File rows with planted paths must not reach files outside P's own
		canary = frappe.get_site_path("purge-canary-test.txt")
		with open(canary, "wb") as f:
			f.write(b"synthetic canary")
		self.addCleanup(lambda: os.path.exists(canary) and os.remove(canary))
		q_own = file_path(self.files["Q"]["own"])
		planted_file("Patient", p.patient, "thumbnail_url", "/private/files/../../purge-canary-test.txt")
		planted_file("Patient", p.patient, "file_url", "/private/files//" + os.path.basename(q_own))
		planted_file("Patient", p.patient, "thumbnail_url", "/private/files/" + os.path.basename(q_own))
		# a file attached to a P user (its avatar), whose thumbnail names Q's file: deleting the
		# user must not let upstream delete Q's file by name
		planted_file("User", p.staff, "thumbnail_url", "/private/files/" + os.path.basename(q_own))
		# the user's own settings, named by hash: their Deleted Document copies go too
		sidebar = frappe.get_doc({"doctype": "Custom Sidebar", "module": "Core", "user": p.staff}).insert(
			ignore_permissions=True
		)

		# R2: global search and stored passwords of both clinics' records
		for c in (p, q):
			sync_value(
				{
					"doctype": "Patient",
					"name": c.patient,
					"content": f"Patient Name : synthetic search {c.key}",
					"published": 0,
					"title": "",
					"route": "",
				}
			)
			set_encrypted_password("Patient", c.patient, f"synthetic password {c.key}", "password")
			# the users' own framework rows
			frappe.get_doc(
				{
					"doctype": "Activity Log",
					"user": c.staff,
					"subject": f"synthetic sign-in {c.key}",
					"operation": "Login",
					"status": "Success",
				}
			).insert(ignore_permissions=True)
			frappe.get_doc(
				{"doctype": "Notification Log", "for_user": c.staff, "subject": "synthetic", "type": "Alert"}
			).insert(ignore_permissions=True)

		# A name P used for a deleted record, reused by Q's next record: Q's share and user
		# permission on it, and a Version of Q's older deleted record whose name P reused, stay.
		[gone] = [
			d.deleted_name
			for d in data.rows("Deleted Document", {"deleted_doctype": "Vital Signs"})
			if json.loads(d.data).get("company") == p.company
		]
		frappe.get_doc(
			{"doctype": "Vital Signs", "patient": q.patient, "company": q.company, "temperature": "36"}
		).insert(set_name=gone)
		frappe.share.add("Vital Signs", gone, user=q.staff, read=1)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": q.staff,
				"allow": "Vital Signs",
				"for_value": gone,
				"apply_to_all_doctypes": 0,
				"applicable_for": "Vital Signs",
			}
		).insert(ignore_permissions=True)
		older = frappe.get_doc(
			{"doctype": "Version", "ref_doctype": "Vital Signs", "docname": p.vitals, "data": "{}"}
		).insert()
		p_vitals_created = frappe.db.get_value("Vital Signs", p.vitals, "creation")
		frappe.db.set_value(
			"Version", older.name, "creation", add_to_date(p_vitals_created, days=-1), update_modified=False
		)

		# The signup that made each clinic (platform record): kept, with the address it holds; only
		# the request's IP goes (D11).
		signups = {}
		for c in (p, q):
			slug = f"purge-{c.key.lower()}-{frappe.generate_hash(length=6).lower()}"
			frappe.db.delete(SIGNUP, {"company": c.company})
			signup = {
				"doctype": SIGNUP,
				"clinic_name": f"Purge Clinic {c.key}",
				"slug": slug,
				"email": c.admin,
			}
			signup |= {
				"first_name": "Synthetic",
				"last_name": f"Signer {c.key}",
				"address_line1": "1 Test Street",
			}
			signup |= {"status": "Provisioned", "claimed_slug": slug, "company": c.company}
			signups[c.key] = frappe.get_doc({**signup, "request_ip": SIGNUP_IP}).insert(
				ignore_permissions=True
			)

		with patch("frappe.enqueue"):
			purge_due = archive(p.company)
		p_names = {
			dt: frappe.get_all(dt, filters={"company": p.company}, pluck="name")
			for dt in data.clinic_doctypes()
		}
		p_names = {dt: names for dt, names in p_names.items() if names}
		audit_before = {c.company: data.rows("Clinic Audit Log", {"company": c.company}) for c in (p, q)}
		self.assertTrue(p_names.pop("Clinic Audit Log"))  # kept (D5), checked below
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
		chain_before = {c.company: audit.verify_chain(c.company) for c in (p, q)}

		with freeze_time(purge_due):
			self.assertTrue(lifecycle.purge_allowed(p.company))
			small = (patch.object(purge, "BATCH", 2), patch.object(purge, "USER_BATCH", 1))
			# 1. Killed after its first user batch (the primary contact) was committed, while
			# committing the next one (the portal client): that one rolls back.
			self.crashes = [
				lambda: frappe.db.exists("User", p.staff) and not frappe.db.exists("User", p.client)
			]
			with small[0], small[1], patch.object(export, "fail_pending", wraps=export.fail_pending) as fail:
				log = purge.run(p.company)
			fail.assert_called_once_with(p.company)  # no export is built or retried from now on
			self.assertEqual(frappe.db.get_value("Clinic Purge Log", log, "status"), "Failed")
			self.assertEqual(frappe.db.get_value("User", p.admin, "enabled"), 0)  # batch 1 kept
			self.assertTrue(frappe.db.exists("User", p.client))  # batch 2 rolled back
			# 2. Killed while committing its second record batch: that batch rolls back.
			self.record_commits = 0
			self.crashes = [lambda: self.record_commits == 2]
			with small[0], small[1]:
				self.assertEqual(purge.run(p.company), log)
			self.assertEqual(frappe.db.get_value("Clinic Purge Log", log, "status"), "Failed")
			self.assertFalse(frappe.db.get_value("Clinic Account", p.company, "purged_on"))
			self.assertTrue(frappe.db.get_value("Clinic Account", p.company, "wrapped_data_key"))
			self.assertFalse(frappe.db.exists("User", p.client))
			remaining = sum(len(frappe.get_all(dt, filters={"company": p.company})) for dt in p_names)
			self.assertLess(remaining, sum(len(n) for n in p_names.values()))  # batch 1 stayed deleted
			self.assertTrue(remaining)  # batch 2 was rolled back
			# 3. The next run carries on and finishes.
			with small[0], small[1]:
				self.assertEqual(purge.run(p.company), log)

		# nothing of P remains
		for dt, names in p_names.items():
			with self.subTest(doctype=dt):
				self.assertFalse(frappe.get_all(dt, filters={"company": p.company}, pluck="name"))
				for fieldname, child in data.child_tables(dt):
					self.assertFalse(data.child_rows(dt, fieldname, child, names), (dt, fieldname))
				self.assertFalse(
					frappe.get_all(
						"Version",
						filters={"ref_doctype": dt, "docname": ["in", names], "name": ["!=", older.name]},
					)
				)
				self.assertFalse(
					frappe.get_all("DocShare", filters={"share_doctype": dt, "share_name": ["in", names]})
				)
				for table in FRAMEWORK_TABLES:
					self.assertFalse(table_rows(table, dt, names), (dt, table))
		self.assertTrue(os.path.exists(canary))
		self.assertTrue(os.path.exists(q_own))
		self.assertFalse(frappe.db.exists("Custom Sidebar", sidebar.name))
		self.assertFalse(
			frappe.db.exists(
				"Deleted Document", {"deleted_doctype": "Custom Sidebar", "deleted_name": sidebar.name}
			)
		)
		self.assertFalse(
			frappe.get_all("File", filters={"attached_to_doctype": "User", "attached_to_name": p.staff})
		)
		self.assertTrue(frappe.db.exists("Version", older.name))
		self.assertTrue(frappe.db.exists("DocShare", {"share_doctype": "Vital Signs", "share_name": gone}))
		self.assertTrue(frappe.db.exists("User Permission", {"allow": "Vital Signs", "for_value": gone}))
		for dt, field in USER_ROWS:
			self.assertFalse(frappe.get_all(dt, filters={field: p.staff}), dt)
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
		# the audit log is kept, sealed and verifiable (D5)
		self.assertEqual(data.rows("Clinic Audit Log", {"company": p.company}), audit_before[p.company])
		self.assertTrue(frappe.get_all("Clinic Audit Seal", filters={"company": p.company}))
		for c in (p, q):
			self.assertEqual(audit.verify_chain(c.company), chain_before[c.company], c.key)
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

		# the signup row stays the platform's record, without the IP the request came from (D11)
		kept = ["company", "claimed_slug", "status", "email", "first_name", "last_name", "address_line1"]
		signup = signups["P"]
		self.assertEqual(
			frappe.db.get_value(SIGNUP, signup.name, kept, as_dict=True), {f: signup.get(f) for f in kept}
		)
		self.assertIsNone(frappe.db.get_value(SIGNUP, signup.name, "request_ip"))
		# (a save would have copied the old value into a Version)
		versions = {"ref_doctype": SIGNUP, "docname": signup.name, "data": ["like", f"%{SIGNUP_IP}%"]}
		self.assertFalse(frappe.get_all("Version", filters=versions))
		self.assertEqual(frappe.db.get_value(SIGNUP, signups["Q"].name, "request_ip"), SIGNUP_IP)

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
		self.assertEqual((log.status, log.attempts), ("Done", 3))
		counts = json.loads(log.deleted)
		expected = {dt: len(n) for dt, n in p_names.items()}
		expected["Contact"] += own_contacts
		expected["File"] += 1  # the file attached to a P user (not stamped with a clinic)
		self.assertEqual({dt: counts.get(dt) for dt in p_names}, expected)
		self.assertEqual(log.users_deleted, 2)
		self.assertNotIn("Clinic Audit Log", counts)
		self.assertEqual(log.audit_rows_kept, len(audit_before[p.company]))
		self.assertGreaterEqual(log.files_deleted, 1)
		for name in (p.patient, "Patient P", p.admin):
			self.assertNotIn(name, log.as_json())

		# every other clinic is untouched
		for company, snap in before.items():
			with self.subTest(company=company):
				self.assertEqual(snapshot(company), snap)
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


class TestPurgeRemovesAddresses(PurgeCase):
	"""After the purge no host resolves to the clinic (review N4-S3 of PR 19; contract, Purge step 7).
	Before, its Clinic Domains stayed: a host still pointed at the platform kept resolving to the
	purged clinic, and a domain a Platform Admin had created by hand for the Archived clinic had no
	claim, so the daily check never saw it either."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		provisioning.ensure_setup()
		cls.d = throwaway_clinic("D", "Purge Clinic D (Test)", "PCDT")
		tenancy.clear_membership_cache()

	def setUp(self):
		super().setUp()
		configure()  # the platform domain

	def address(self, company: str, domain: str, **values) -> str:
		"""A verified Clinic Domain inserted directly, as provisioning or a Platform Admin does."""
		doc = {"doctype": "Clinic Domain", "domain": domain, "company": company, "dns_verified": 1}
		frappe.get_doc({**doc, "is_primary": 0, "tls_status": domains.TLS_ACTIVE, **values}).insert()
		return domain

	def claim(self, company: str, domain: str, status: str, published: bool = False) -> str:
		frappe.get_doc({"doctype": CLAIM, "company": company, "domain": domain, "status": status}).insert()
		if published:
			self.records[domains.txt_name(domain)] = [domains.verification_token(company, domain)]
		return domain

	def claimed(self, company: str, domain: str, published: bool = False) -> str:
		"""A domain of the clinic's own that it claimed and verified (the claim first, as when a
		claim verifies: the domain then isn't taken for one created by hand)."""
		self.claim(company, domain, domains.CLAIM_VERIFIED, published)
		return self.address(company, domain)

	def hold(self, company: str, domain: str) -> str:
		"""The mail hold a withdrawal leaves (domains._hold_set_password_links)."""
		hold = {"doctype": HOLD, "domain": domain, "company": company, "withdrawn_on": now_datetime()}
		frappe.get_doc(hold).insert(ignore_permissions=True)
		return domain

	def test_a_purged_clinics_hosts_resolve_to_nothing_and_other_clinics_keep_theirs(self):
		d, neighbour = self.d.company, self.f.A.company
		tag = frappe.generate_hash(length=6).lower()
		# another clinic with the same kinds of rows: all of them must stay
		theirs = [
			self.address(neighbour, f"neighbour-{tag}.{PLATFORM_DOMAIN}"),
			self.claimed(neighbour, f"neighbour-{tag}.example"),
		]
		self.claim(neighbour, f"neighbour-pending-{tag}.example", domains.CLAIM_PENDING)
		self.hold(neighbour, f"neighbour-withdrawn-{tag}.example")

		subdomain = self.address(d, f"purged-{tag}.{PLATFORM_DOMAIN}", is_primary=1)
		kept_up = self.claimed(d, f"kept-up-{tag}.example", published=True)  # its record is still there
		lapsed = self.claimed(d, f"lapsed-{tag}.example")  # its record went after the last daily check
		pending = self.claim(d, f"pending-{tag}.example", domains.CLAIM_PENDING)
		withdrawn = self.hold(d, f"withdrawn-{tag}.example")  # withdrawn earlier, while it was failing
		by_hand = self.address(d, f"by-hand-{tag}.example", dns_verified=0)
		with patch("frappe.enqueue"):
			purge_due = archive(d)
		# Verified by hand for the Archived clinic, before Clinic Domain refused that
		# (domains.validate_clinic_domain): it has no claim (domains.ensure_claim gives an Archived
		# clinic none), so the daily check never looks at it and never withdraws it.
		frappe.db.set_value("Clinic Domain", by_hand, "dns_verified", 1)
		tenancy.clear_domain_cache()
		self.assertFalse(frappe.db.exists(CLAIM, {"domain": by_hand}))
		hosts = (subdomain, kept_up, lapsed, by_hand)
		for host in hosts:
			self.assertEqual(tenancy.clinic_for_host(host), d, host)

		def others():
			"""Every other clinic's addresses, claims and holds."""
			return {dt: data.rows(dt, {"company": ["!=", d]}) for dt in ("Clinic Domain", CLAIM, HOLD)}

		def status(log):
			return frappe.db.get_value("Clinic Purge Log", log, "status")

		before = others()
		with freeze_time(purge_due):
			# Killed while committing the address step: the step is undone and the next run does it.
			self.crashes = [lambda: not frappe.db.exists("Clinic Domain", by_hand)]
			log = purge.run(d)
			self.assertEqual(status(log), "Failed", "the purge never removed the clinic's addresses")
			tenancy.clear_domain_cache()  # as the real rollback does (after_rollback)
			self.assertEqual(tenancy.clinic_for_host(by_hand), d)
			self.assertTrue(frappe.db.exists(CLAIM, {"company": d, "domain": lapsed}))
			self.assertFalse(frappe.db.exists(HOLD, lapsed))
			self.assertFalse(frappe.db.get_value("Clinic Account", d, "purged_on"))
			self.assertTrue(frappe.db.get_value("Clinic Account", d, "wrapped_data_key"))  # addresses first
			self.assertEqual(purge.run(d), log)
		self.assertEqual(status(log), "Done")

		for host in hosts:
			self.assertIsNone(tenancy.clinic_for_host(host), host)
		self.assertFalse(frappe.get_all(CLAIM, filters={"company": d}))  # the pending one too
		# its own domains are gone: free for whoever proves control of them next
		self.assertEqual(frappe.get_all("Clinic Domain", filters={"company": d}, pluck="name"), [subdomain])
		# as at a withdrawal, the Platform Admins are told once: nginx entries and certificates
		[told] = frappe.get_all(
			"Notification Log",
			filters={"for_user": self.f.platform, "subject": ["like", "%nginx%"], "document_name": d},
			pluck="subject",
		)
		for host in (kept_up, lapsed, by_hand):
			self.assertIn(host, told)
		self.assertNotIn(subdomain, told)  # covered by the wildcard record and certificate
		# its platform address stays the purged clinic's, unverified: it resolves to nothing, and no
		# new clinic can take the address the old one's clients knew
		self.assertEqual(
			frappe.db.get_value("Clinic Domain", subdomain, ["company", "dns_verified", "is_primary"]),
			(d, 0, 0),
		)
		self.assertIsNone(domains.platform_subdomain(d))
		self.assertFalse(provisioning.slug_available(f"purged-{tag}"))
		self.assertTrue(provisioning.slug_available(f"unused-{tag}"))
		# Mail to a domain that no longer verifies stays on hold, for users of any clinic: a hold is
		# never lifted by the purge, and a claim that goes leaves one unless its record is published.
		self.assertTrue(frappe.db.exists(HOLD, withdrawn))
		self.assertTrue(frappe.db.exists(HOLD, lapsed))
		self.assertTrue(frappe.db.exists(HOLD, by_hand))  # never verified by anyone
		self.assertFalse(frappe.db.exists(HOLD, kept_up))
		self.assertFalse(frappe.db.exists(HOLD, pending))
		self.assertLessEqual({withdrawn, lapsed, by_hand}, domains.suspect_domains())

		# every other clinic keeps its addresses, claims and holds, and its hosts still resolve
		self.assertEqual(others(), before)
		for host in (*theirs, self.f.A.domain, self.f.B.domain):
			self.assertTrue(tenancy.clinic_for_host(host), host)
		for host in theirs:
			self.assertEqual(tenancy.clinic_for_host(host), neighbour, host)

		counts = json.loads(frappe.db.get_value("Clinic Purge Log", log, "deleted"))
		self.assertEqual((counts.get("Clinic Domain"), counts.get(CLAIM)), (3, 3))


class TestPurgeUserStepTransaction(IntegrationTestCase):
	"""The users step commits only at its own checkpoints. Signing the primary contact out with
	frappe.sessions.clear_sessions would commit once per session (delete_session), so a purge could
	stop with part of a batch committed: it uses clinic_network.sessions.end_sessions, which ends
	sessions inside the transaction."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.u = throwaway_clinic("U", "Purge Clinic U (Test)", "PCUT")
		frappe.db.set_value("Clinic Account", cls.u.company, "primary_contact", cls.u.admin)
		frappe.clear_document_cache("Clinic Account", cls.u.company)
		sessions = frappe.qb.DocType("Sessions")
		frappe.qb.into(sessions).columns(
			sessions.user, sessions.sid, sessions.sessiondata, sessions.status, sessions.lastupdate
		).insert(cls.u.admin, frappe.generate_hash(length=32), "{}", "Active", now_datetime()).run()
		tenancy.clear_membership_cache()

	def test_signing_out_the_primary_contact_doesnt_commit(self):
		commits = []
		with (
			patch.object(purge, "_commit"),  # the step's own checkpoints
			patch.object(frappe.db, "commit", side_effect=lambda *a, **k: commits.append(k)),
			api.cross_clinic("synthetic: purge users step test"),
		):
			log = purge._open_log(self.u.company)
			purge._Purge(self.u.company, log)._users()
		self.assertFalse(frappe.db.get_value("User", self.u.admin, "enabled"))  # the step ran
		self.assertEqual(commits, [])
		table = frappe.qb.DocType("Sessions")
		signed_in = frappe.qb.from_(table).select(table.sid).where(table.user == self.u.admin).run()
		self.assertEqual(signed_in, ())  # signed out all the same
