"""GDPR records per clinic: Data Subject Request, Breach Record, Processing Record, Retention Rule
(spec 5.1, 7; specs/009-gdpr-records). Synthetic data only (constitution V)."""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time, patch_hooks, set_user
from frappe.utils import add_days, add_to_date, get_datetime, getdate, now_datetime, today

from clinic_network import audit, gdpr, scope, tenancy
from clinic_network.data import export
from clinic_network.tests.data_helpers import make_admin, on_host, throwaway_clinic
from clinic_network.tests.fixtures import ensure_master_key, make_two_clinics
from clinic_network.tests.harness import reachable_paths, visible_names

CLINIC_RECORDS = (gdpr.DSR, gdpr.BREACH, gdpr.PROCESSING, gdpr.RETENTION)


def _as_admin(clinic, admin, values: dict):
	"""Insert a record the way a clinic admin does in Desk: on the clinic's address, with their
	permissions, no company given (it is stamped from the address)."""
	with on_host(clinic.company, admin):
		return frappe.get_doc(values).insert()


class GDPRTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		cls.admin = {key: make_admin(key, cls.f[key].company) for key in ("A", "B")}
		if not frappe.db.exists("Email Account", {"default_outgoing": 1}):  # as test_export's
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
		for key in ("A", "B"):
			frappe.get_doc("User", cls.admin[key]).add_roles("Healthcare Administrator")
			gdpr.ensure_processing_record(cls.f[key].company)
		tenancy.clear_membership_cache()

	def setUp(self):
		commit = patch.object(export, "_commit")  # run_export commits; tests roll back instead
		commit.start()
		self.addCleanup(commit.stop)

	def request(self, key="A", **values):
		clinic = self.f[key]
		return _as_admin(
			clinic,
			self.admin[key],
			{
				"doctype": gdpr.DSR,
				"requester": f"Synthetic Requester {key}",
				"patient": clinic.patient,
				"right": "Access",
				"received_on": today(),
				**values,
			},
		)

	def rule(self, key="A", **values):
		return _as_admin(
			self.f[key],
			self.admin[key],
			{
				"doctype": gdpr.RETENTION,
				"document_type": "Vital Signs",
				"retention_years": 10,
				"country": "United States",
				"legal_basis": "Synthetic health records act, s. 1",
				**values,
			},
		)


class TestClassificationAndIsolation(GDPRTestCase):
	def test_the_four_records_are_direct_and_the_platform_records_platform(self):
		for doctype in CLINIC_RECORDS:
			with self.subTest(doctype=doctype):
				self.assertEqual(scope.scope_of(doctype), scope.DIRECT)
				self.assertTrue(scope.has_company_field(doctype))
		for doctype in (gdpr.INCIDENT, gdpr.SETTINGS):
			self.assertEqual(scope.scope_of(doctype), scope.PLATFORM_SCOPE)
		self.assertEqual(scope.scope_of(gdpr.INCIDENT_CLINIC), scope.VIA_PARENT)

	def records(self, key) -> dict[str, str]:
		clinic = self.f[key]
		breach = _as_admin(
			clinic,
			self.admin[key],
			{"doctype": gdpr.BREACH, "detected_on": now_datetime(), "description": f"synthetic {key}"},
		)
		return {
			gdpr.DSR: self.request(key).name,
			gdpr.BREACH: breach.name,
			gdpr.PROCESSING: frappe.db.get_value(gdpr.PROCESSING, {"company": clinic.company}),
			gdpr.RETENTION: self.rule(key, document_type="Patient Encounter").name,
		}

	def test_no_path_reaches_another_clinics_gdpr_records(self):
		mine, theirs = self.records("A"), self.records("B")
		for doctype in CLINIC_RECORDS:
			for user in (self.f.A.staff, self.admin["A"], self.f.platform):
				with self.subTest(doctype=doctype, user=user):
					self.assertEqual(reachable_paths(user, doctype, theirs[doctype]), [])
			with self.subTest(doctype=doctype, own=True):
				reached = set(reachable_paths(self.admin["A"], doctype, mine[doctype]))
				self.assertTrue({"list", "get", "api get"} <= reached, sorted(reached))
			self.assertEqual(visible_names(self.f.platform, doctype), [])

	def test_a_record_stamped_with_the_admins_clinic_never_another(self):
		dsr = self.request("A")
		self.assertEqual(dsr.company, self.f.A.company)
		with on_host(self.f.A.company, self.admin["A"]), self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{
					"doctype": gdpr.DSR,
					"company": self.f.B.company,
					"requester": "Synthetic",
					"right": "Access",
					"received_on": today(),
				}
			).insert()
		# a request can't point at another clinic's patient
		with self.assertRaises(frappe.PermissionError):
			self.request("A", patient=self.f.B.patient)

	def test_staff_without_clinic_admin_cant_create_requests(self):
		with on_host(self.f.A.company, self.f.A.staff), self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": gdpr.DSR, "requester": "Synthetic", "right": "Access", "received_on": today()}
			).insert()

	def test_records_are_never_deleted(self):
		dsr = self.request("A")
		with on_host(self.f.A.company, self.admin["A"]), self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(gdpr.DSR, dsr.name)


class TestDataSubjectRequest(GDPRTestCase):
	def test_due_thirty_days_after_receipt_whatever_is_sent(self):
		dsr = self.request("A", received_on=add_days(today(), -3), due_on=add_days(today(), 300))
		self.assertEqual(getdate(dsr.due_on), getdate(add_days(today(), 27)))
		with on_host(self.f.A.company, self.admin["A"]):
			dsr.response = "Synthetic"
			dsr.due_on = add_days(today(), 300)
			dsr.save()
		self.assertEqual(getdate(dsr.due_on), getdate(add_days(today(), 27)))

	def test_receipt_date_cant_change_after_recording(self):
		"""Review M2: an overdue request can't be made current again."""
		dsr = self.request("A", received_on=add_days(today(), -40))
		with on_host(self.f.A.company, self.admin["A"]):
			dsr.received_on = today()
			with self.assertRaises(frappe.ValidationError):
				dsr.save()

	def test_received_in_the_future_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.request("A", received_on=add_days(today(), 1))

	def test_closing_needs_a_response_and_records_the_date(self):
		dsr = self.request("A", right="Rectification")
		with on_host(self.f.A.company, self.admin["A"]):
			dsr.status = "Completed"
			with self.assertRaises(frappe.ValidationError):
				dsr.save()
			dsr.reload()  # a failed save leaves the new timestamp in memory
			dsr.status = "Completed"
			dsr.response = "Synthetic: address corrected."
			dsr.save()
		self.assertEqual(getdate(dsr.completed_on), getdate(today()))

	def test_handler_must_be_a_member_of_the_clinic(self):
		with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
			self.request("A", handled_by=self.admin["B"])
		self.assertEqual(self.request("A", handled_by=self.f.A.staff).handled_by, self.f.A.staff)

	def test_access_runs_the_patient_export_and_logs_the_disclosure(self):
		dsr = self.request("A", right="Access")
		with on_host(self.f.A.company, self.admin["A"]):
			name = gdpr.request_export(dsr.name)
		doc = frappe.get_doc("Clinic Data Export", name)
		self.assertEqual(
			(doc.kind, doc.patient, doc.company), ("Patient", self.f.A.patient, self.f.A.company)
		)
		dsr.reload()
		self.assertEqual((dsr.export, dsr.status), (name, "In Progress"))
		# asking again returns the same export
		with on_host(self.f.A.company, self.admin["A"]):
			self.assertEqual(gdpr.request_export(dsr.name), name)
		export.run_export(name)
		with on_host(self.f.A.company, self.admin["A"]):
			dsr.reload()
			dsr.response = "Synthetic: export handed to the data subject."
			dsr.status = "Completed"
			dsr.save()
		self.assertTrue(dsr.disclosed_on)
		reasons = frappe.get_all(
			"Clinic Audit Log",
			filters={"reference_doctype": gdpr.DSR, "reference_name": dsr.name, "action": "export"},
			fields=["reason", "patient"],
		)
		self.assertEqual({r.patient for r in reasons}, {self.f.A.patient})
		self.assertEqual(len(reasons), 2, reasons)  # export requested, then disclosed
		self.assertTrue(any("disclosed" in r.reason for r in reasons))

	def test_completing_access_before_the_export_is_ready_is_refused(self):
		dsr = self.request("A", right="Portability")
		with on_host(self.f.A.company, self.admin["A"]):
			gdpr.request_export(dsr.name)
			dsr.reload()
			dsr.response = "Synthetic"
			dsr.status = "Completed"
			with self.assertRaises(frappe.ValidationError):
				dsr.save()

	def test_only_the_clinics_admin_on_its_address_can_export(self):
		dsr = self.request("A")
		for company, user in (
			(self.f.A.company, self.f.A.staff),
			(self.f.A.company, self.admin["B"]),
			(self.f.B.company, self.admin["B"]),  # B's admin, B's address, A's request
			(None, self.f.platform),
		):
			with self.subTest(user=user), on_host(company, user), self.assertRaises(frappe.PermissionError):
				gdpr.request_export(dsr.name)

	def test_export_needs_access_or_portability_and_a_patient(self):
		for values in ({"right": "Erasure"}, {"patient": None}):
			dsr = self.request("A", **values)
			with self.subTest(values=values), on_host(self.f.A.company, self.admin["A"]):
				with self.assertRaises(frappe.ValidationError):
					gdpr.request_export(dsr.name)

	def test_overdue_and_due_soon_reminders_go_once_to_the_clinic(self):
		dsr = self.request("A", received_on=add_days(today(), -25), handled_by=self.f.A.staff)
		closed = self.request("A", received_on=add_days(today(), -40), status="Refused", response="Synthetic")
		other = self.request("B", received_on=add_days(today(), -40))

		def alerts(user):
			return frappe.get_all(
				"Notification Log",
				filters={"for_user": user, "document_type": gdpr.DSR},
				pluck="document_name",
			)

		gdpr.daily()
		gdpr.daily()
		self.assertEqual(alerts(self.f.A.staff).count(dsr.name), 1)  # due within 7 days
		self.assertEqual(alerts(self.admin["A"]).count(dsr.name), 1)
		self.assertNotIn(closed.name, alerts(self.admin["A"]))
		self.assertNotIn(other.name, alerts(self.admin["A"]))  # B's request goes to B only
		self.assertEqual(alerts(self.admin["B"]).count(other.name), 1)  # overdue
		with freeze_time(add_days(today(), 6)):
			gdpr.daily()  # overdue now: one more
		self.assertEqual(alerts(self.admin["A"]).count(dsr.name), 2)
		with freeze_time(add_days(today(), 8)):
			gdpr.daily()  # overdue reminders repeat weekly, not daily
		self.assertEqual(alerts(self.admin["A"]).count(dsr.name), 2)


class TestErasure(GDPRTestCase):
	def setUp(self):
		super().setUp()
		self.c = throwaway_clinic("E", "Clinic E (GDPR Test)", "CEG")
		for doctype in (gdpr.RETENTION, gdpr.DSR):  # committed by an earlier run of this class
			frappe.db.delete(doctype, {"company": self.c.company})
		# Erasure deletes with the admin's own rights: Vital Signs needs Physician or Nursing User.
		frappe.get_doc("User", self.c.admin).add_roles("Healthcare Administrator", "Physician")
		gdpr.ensure_processing_record(self.c.company)

	def erasure(self):
		return _as_admin(
			self.c,
			self.c.admin,
			{
				"doctype": gdpr.DSR,
				"requester": "Synthetic Requester E",
				"patient": self.c.patient,
				"right": "Erasure",
				"received_on": today(),
			},
		)

	def rule_e(self, doctype, years, **values):
		return _as_admin(
			self.c,
			self.c.admin,
			{
				"doctype": gdpr.RETENTION,
				"document_type": doctype,
				"retention_years": years,
				"country": "United States",
				"legal_basis": f"Synthetic retention law for {doctype}",
				**values,
			},
		)

	def review(self, dsr) -> dict[str, dict]:
		with on_host(self.c.company, self.c.admin):
			result = gdpr.review_erasure(dsr.name)
		return {row["doctype"]: row for row in result}

	def test_kept_records_name_their_retention_rule(self):
		rule = self.rule_e("Vital Signs", 10)
		dsr = self.erasure()
		review = self.review(dsr)
		vitals = review["Vital Signs"]
		self.assertEqual((vitals["kept"], vitals["erasable"]), (1, 0))
		self.assertIn(rule.name, vitals["reason"])
		self.assertIn("Synthetic retention law for Vital Signs", vitals["reason"])
		self.assertEqual(review["Patient"]["kept"], 1)  # other records of the patient are kept
		dsr.reload()
		self.assertEqual({r["doctype"] for r in json.loads(dsr.erasure_review)}, set(review))
		self.assertTrue(dsr.erasure_reviewed_on)

	def test_without_a_rule_nothing_is_erased(self):
		review = self.review(self.erasure())
		self.assertEqual(review["Vital Signs"]["erasable"], 0)
		self.assertIn("no Retention Rule", review["Vital Signs"]["reason"])

	def test_a_rule_whose_period_is_over_lets_records_go(self):
		self.rule_e("Vital Signs", 1)
		self.rule_e("Patient", 1)
		self.rule_e("Contact", 1)
		dsr = self.erasure()
		with freeze_time(add_to_date(now_datetime(), years=2)):
			review = self.review(dsr)
			self.assertEqual(review["Vital Signs"]["erasable"], 1)
			self.assertEqual(review[gdpr.DSR]["kept"], 1)  # the request itself is kept
			with on_host(self.c.company, self.c.admin):
				gdpr.erase(dsr.name)
		self.assertFalse(
			frappe.db.exists("Vital Signs", self.c.vitals),
			frappe.db.get_value(gdpr.DSR, dsr.name, "erasure_review"),
		)
		self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_name": self.c.vitals}))
		self.assertTrue(frappe.db.exists(gdpr.DSR, dsr.name))
		dsr.reload()
		self.assertTrue(dsr.erased_on)
		outcome = {r["doctype"]: r for r in json.loads(dsr.erasure_review)}
		self.assertEqual(outcome["Vital Signs"]["erased"], 1)

	def test_records_a_clinical_app_withholds_are_kept_and_keep_the_patient(self):
		self.rule_e("Vital Signs", 1)
		self.rule_e("Patient", 1)
		dsr = self.erasure()
		with patch_hooks({"clinic_export_exclude": ["Vital Signs"]}):
			with freeze_time(add_to_date(now_datetime(), years=2)):
				review = self.review(dsr)
		self.assertEqual((review["Vital Signs"]["kept"], review["Vital Signs"]["erasable"]), (1, 0))
		self.assertIn("withheld", review["Vital Signs"]["reason"])
		self.assertEqual(review["Patient"]["erasable"], 0)

	def test_the_patient_goes_last_even_when_read_and_exported(self):
		"""Review H1/H2/L1: the request itself, audit rows and an earlier export never keep the
		Patient; the export's file goes with the erasure."""
		self.rule_e("Vital Signs", 1)
		self.rule_e("Patient", 1)
		frappe.delete_doc("Contact", self.c.contact)  # a carrier would keep the Patient
		with on_host(self.c.company, self.c.admin):
			old_export = export.export_patient(self.c.company, self.c.patient)
		export.run_export(old_export)
		zip_path = export.export_path(frappe.get_doc("Clinic Data Export", old_export))
		audit.enqueue(frappe.get_doc("Patient", self.c.patient), "read", "synthetic read")
		audit.enqueue(frappe.get_doc("Vital Signs", self.c.vitals), "read", "synthetic read")
		dsr = self.erasure()
		with freeze_time(add_to_date(now_datetime(), years=2)):
			with on_host(self.c.company, self.c.admin):
				result = {r["doctype"]: r for r in gdpr.erase(dsr.name)}
		self.assertEqual(result["Patient"]["erased"], 1, result)
		self.assertFalse(frappe.db.exists("Patient", self.c.patient))
		self.assertFalse(frappe.db.exists("Vital Signs", self.c.vitals))
		self.assertTrue(frappe.db.count("Clinic Audit Log", {"patient": self.c.patient}))  # kept
		self.assertTrue(frappe.db.exists(gdpr.DSR, dsr.name))
		self.assertFalse(
			frappe.db.exists("Version", {"ref_doctype": "Vital Signs", "docname": self.c.vitals})
		)
		self.assertEqual(frappe.db.get_value("Clinic Data Export", old_export, "status"), "Expired")
		import os

		self.assertFalse(os.path.exists(zip_path))

	def test_erasure_waits_for_a_pending_export_of_the_patient(self):
		dsr = self.erasure()
		with on_host(self.c.company, self.c.admin):
			export.export_patient(self.c.company, self.c.patient)
			with self.assertRaises(frappe.ValidationError):
				gdpr.erase(dsr.name)

	def test_last_record_anchor_ignores_the_request_itself(self):
		"""Review M3: a new erasure request doesn't restart the clock."""
		old = add_to_date(now_datetime(), years=-3)
		for doctype, name in (("Vital Signs", self.c.vitals), ("Patient", self.c.patient)):
			frappe.db.set_value(doctype, name, "creation", old, update_modified=False)
		frappe.delete_doc("Contact", self.c.contact)
		self.rule_e("Vital Signs", 1, counted_from="Patient's last record")
		review = self.review(self.erasure())
		self.assertEqual(review["Vital Signs"]["erasable"], 1, review)

	def test_last_record_rule_keeps_everything_while_any_record_is_recent(self):
		self.rule_e("Vital Signs", 1, counted_from="Patient's last record")
		dsr = self.erasure()
		with freeze_time(add_to_date(now_datetime(), years=2)):
			frappe.get_doc(
				{"doctype": "Vital Signs", "patient": self.c.patient, "company": self.c.company}
			).insert()
			review = self.review(dsr)
		self.assertEqual(review["Vital Signs"]["erasable"], 0)

	def test_erasure_touches_no_other_clinic(self):
		self.rule_e("Vital Signs", 1)
		before = frappe.get_all("Vital Signs", filters={"company": self.f.A.company}, pluck="name")
		dsr = self.erasure()
		with freeze_time(add_to_date(now_datetime(), years=2)), on_host(self.c.company, self.c.admin):
			gdpr.review_erasure(dsr.name)
			gdpr.erase(dsr.name)
		self.assertEqual(
			frappe.get_all("Vital Signs", filters={"company": self.f.A.company}, pluck="name"), before
		)

	def test_erasure_runs_with_the_admins_own_permissions(self):
		self.rule_e("Vital Signs", 1)
		dsr = self.erasure()
		with freeze_time(add_to_date(now_datetime(), years=2)):
			with on_host(self.c.company, self.c.admin):
				gdpr.review_erasure(dsr.name)
			with patch.object(frappe, "delete_doc", side_effect=frappe.PermissionError):
				with on_host(self.c.company, self.c.admin):
					result = {r["doctype"]: r for r in gdpr.erase(dsr.name)}
		self.assertTrue(frappe.db.exists("Vital Signs", self.c.vitals))
		self.assertEqual(result["Vital Signs"]["erased"], 0)
		self.assertIn("PermissionError", result["Vital Signs"]["reason"])

	def test_only_erasure_requests_and_only_the_clinics_admin(self):
		dsr = self.erasure()
		with on_host(self.c.company, self.c.staff), self.assertRaises(frappe.PermissionError):
			gdpr.review_erasure(dsr.name)
		access = _as_admin(
			self.c,
			self.c.admin,
			{"doctype": gdpr.DSR, "requester": "S", "patient": self.c.patient, "right": "Access"},
		)
		with on_host(self.c.company, self.c.admin), self.assertRaises(frappe.ValidationError):
			gdpr.review_erasure(access.name)


class TestBreach(GDPRTestCase):
	def incident(self, keys=("A", "B"), **values):
		with set_user(self.f.platform):
			return frappe.get_doc(
				{
					"doctype": gdpr.INCIDENT,
					"title": "Synthetic incident",
					"detected_on": add_to_date(now_datetime(), hours=-5),
					"description": "Synthetic: a misdirected backup was readable for an hour.",
					"clinics": [{"company": self.f[k].company, "people_affected": 3} for k in keys],
					**values,
				}
			).insert()

	def test_platform_notifies_each_clinic_with_its_own_record(self):
		incident = self.incident()
		with set_user(self.f.platform):
			gdpr.notify_breach(incident.name)
		incident.reload()
		self.assertEqual(incident.status, "Notified")
		records = {}
		for row in incident.clinics:
			self.assertTrue(row.notified_on and row.breach_record)
			records[row.company] = frappe.get_doc(gdpr.BREACH, row.breach_record)
		a, b = records[self.f.A.company], records[self.f.B.company]
		self.assertEqual((a.company, b.company), (self.f.A.company, self.f.B.company))
		self.assertEqual((a.source, a.incident, a.people_affected), ("Platform", incident.name, 3))
		# 72 hours from when the clinic was told
		self.assertEqual(
			get_datetime(a.authority_deadline), add_to_date(get_datetime(a.clinic_notified_on), hours=72)
		)
		self.assertEqual(visible_names(self.admin["A"], gdpr.BREACH).count(b.name), 0)
		self.assertIn(a.name, visible_names(self.admin["A"], gdpr.BREACH))
		alert = frappe.get_all(
			"Notification Log",
			filters={"for_user": self.admin["A"], "document_type": gdpr.BREACH, "document_name": a.name},
			fields=["subject", "email_content"],
		)
		self.assertEqual(len(alert), 1)
		self.assertNotIn(self.f.B.company, alert[0].subject + (alert[0].email_content or ""))
		# again: nobody is notified twice
		with set_user(self.f.platform):
			gdpr.notify_breach(incident.name)
		self.assertEqual(frappe.db.count(gdpr.BREACH, {"incident": incident.name}), 2)

	def test_a_clinic_added_later_is_notified_alone(self):
		incident = self.incident(("A",))
		with set_user(self.f.platform):
			gdpr.notify_breach(incident.name)
			incident.reload()
			incident.append("clinics", {"company": self.f.B.company})
			incident.save()
			gdpr.notify_breach(incident.name)
		self.assertEqual(frappe.db.count(gdpr.BREACH, {"incident": incident.name}), 2)

	def test_a_description_naming_another_listed_clinic_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.incident(description=f"Synthetic: {self.f.B.company} lost a laptop.")
		clinic_name = frappe.db.get_value("Clinic Account", self.f.B.company, "clinic_name")
		with self.assertRaises(frappe.ValidationError):
			self.incident(description=f"Synthetic: {clinic_name} lost a laptop.")

	def test_only_the_platform_notifies(self):
		incident = self.incident()
		for user in (self.admin["A"], self.f.A.staff, "Guest"):
			with self.subTest(user=user), set_user(user), self.assertRaises(frappe.PermissionError):
				gdpr.notify_breach(incident.name)
		self.assertEqual(visible_names(self.admin["A"], gdpr.INCIDENT), [])

	def test_the_clinic_cant_rewrite_what_the_platform_reported(self):
		incident = self.incident(("A",))
		with set_user(self.f.platform):
			gdpr.notify_breach(incident.name)
		record = frappe.get_doc(gdpr.BREACH, {"incident": incident.name})
		with on_host(self.f.A.company, self.admin["A"]):
			record.description = "Synthetic: nothing happened."
			with self.assertRaises(frappe.ValidationError):
				record.save()
			record.reload()
			record.authority_notification = "Required"
			record.authority_notified_on = now_datetime()
			record.save()

	def test_clearing_the_source_doesnt_unlock_a_platform_record(self):
		"""Review M1."""
		incident = self.incident(("A",))
		with set_user(self.f.platform):
			gdpr.notify_breach(incident.name)
		record = frappe.get_doc(gdpr.BREACH, {"incident": incident.name})
		for values in (
			{"source": "", "incident": "", "description": "Synthetic: nothing happened."},
			{"source": "Clinic"},
			{"aware_on": add_to_date(now_datetime(), days=10)},
		):
			with self.subTest(values=values), on_host(self.f.A.company, self.admin["A"]):
				doc = frappe.get_doc(gdpr.BREACH, record.name)
				doc.update(values)
				with self.assertRaises(frappe.ValidationError):
					doc.save()

	def test_a_clinics_own_breach_runs_72_hours_from_awareness(self):
		detected = add_to_date(now_datetime(), hours=-2)
		record = _as_admin(
			self.f.A,
			self.admin["A"],
			{"doctype": gdpr.BREACH, "detected_on": detected, "description": "Synthetic: lost laptop"},
		)
		self.assertEqual(record.source, "Clinic")
		self.assertEqual(
			get_datetime(record.authority_deadline), add_to_date(get_datetime(detected), hours=72)
		)
		with on_host(self.f.A.company, self.admin["A"]):
			record.authority_notification = "Not required"
			with self.assertRaises(frappe.ValidationError):
				record.save()  # needs the reason
			record.reload()
			record.authority_notification = "Not required"
			record.not_required_reason = "Synthetic: encrypted device, key not lost."
			record.save()

	def test_a_clinic_cant_pose_as_the_platform(self):
		with self.assertRaises(frappe.ValidationError):
			_as_admin(
				self.f.A,
				self.admin["A"],
				{
					"doctype": gdpr.BREACH,
					"detected_on": now_datetime(),
					"description": "Synthetic",
					"source": "Platform",
					"incident": "forged",
				},
			)


class TestProcessingRecord(GDPRTestCase):
	def test_signup_prefills_the_record_from_the_platform_template(self):
		settings = frappe.get_single(gdpr.SETTINGS)
		settings.purposes = "Synthetic: health care provided by {clinic_name}."
		settings.template_version = "7"
		settings.save()
		c = throwaway_clinic("P", "Clinic P (GDPR Test)", "CPG")
		record = frappe.get_doc(gdpr.PROCESSING, {"company": c.company})
		self.assertEqual(record.purposes, "Synthetic: health care provided by Clinic P (GDPR Test).")
		self.assertEqual(record.template_version, "7")

	def test_one_record_per_clinic_and_daily_repairs_a_missing_one(self):
		company = self.f.A.company
		self.assertEqual(frappe.db.count(gdpr.PROCESSING, {"company": company}), 1)
		gdpr.ensure_processing_record(company)
		self.assertEqual(frappe.db.count(gdpr.PROCESSING, {"company": company}), 1)
		with on_host(company, self.admin["A"]), self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": gdpr.PROCESSING}).insert()
		frappe.db.delete(gdpr.PROCESSING, {"company": company})
		gdpr.daily()
		self.assertEqual(frappe.db.count(gdpr.PROCESSING, {"company": company}), 1)

	def test_admin_edits_their_record(self):
		name = frappe.db.get_value(gdpr.PROCESSING, {"company": self.f.A.company})
		with on_host(self.f.A.company, self.admin["A"]):
			doc = frappe.get_doc(gdpr.PROCESSING, name)
			doc.dpo_contact = "Synthetic DPO"
			doc.save()


class TestRetentionRule(GDPRTestCase):
	def test_only_clinic_doctypes_and_one_rule_each(self):
		with self.assertRaises(frappe.ValidationError):
			self.rule("A", document_type="Medical Department")  # shared reference data
		self.rule("A", document_type="Lab Test")
		with self.assertRaises(frappe.ValidationError):
			self.rule("A", document_type="Lab Test")
		self.rule("A", document_type="Lab Test", disabled=1)  # a disabled one may sit beside it
		self.rule("B", document_type="Lab Test")  # another clinic's rule is its own

	def test_purge_notice_reminds_the_clinic_of_its_running_rules(self):
		c = throwaway_clinic("R", "Clinic R (GDPR Test)", "CRG")
		rule = _as_admin(
			c,
			c.admin,
			{
				"doctype": gdpr.RETENTION,
				"document_type": "Vital Signs",
				"retention_years": 10,
				"country": "United States",
				"legal_basis": "Synthetic health records act",
			},
		)
		event = frappe.get_doc(
			{
				"doctype": "Clinic Lifecycle Event",
				"company": c.company,
				"event": "Purge notice",
				"notice_days": 30,
				"reason": "synthetic",
				"source": "Scheduler",
			}
		)
		gdpr.on_lifecycle_event(event)
		alerts = frappe.get_all(
			"Notification Log",
			filters={"for_user": c.admin, "subject": ["like", "%retention%"]},
			pluck="email_content",
		)
		self.assertEqual(len(alerts), 1)
		self.assertIn("Vital Signs", alerts[0])
		self.assertIn("10", alerts[0])
		self.assertNotIn(rule.name, visible_names(self.admin["A"], gdpr.RETENTION))

	def test_platform_cant_read_clinic_rules(self):
		self.rule("A", document_type="Clinical Procedure")
		self.assertEqual(visible_names(self.f.platform, gdpr.RETENTION), [])
