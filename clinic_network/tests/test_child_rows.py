"""A save can't rewrite or take over another record's child rows (spec 3.4, 11; specs/025).

Frappe v16.61.0 treats a child row that arrives with a `name` as an existing row and updates it
with `UPDATE tab<child> ... WHERE name=%s`, parent columns included, without checking that the row
belongs to the document being saved. These tests send such rows as clinic staff, through the
document API, the `frappe.client` endpoints and `run_doc_method`, on each event the guard hooks
(save, submit, update after submit, cancel), and check that the other record's row is unchanged.
Every refusal test fails without the guard, and each event's test fails without its own hook entry.
"""

import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.client import insert as client_insert
from frappe.client import save as client_save
from frappe.handler import run_doc_method
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import nowdate, nowtime

from clinic_network.tests.fixtures import make_two_clinics

PARENT_COLUMNS = ("parent", "parenttype", "parentfield")
DIAGNOSIS_ROW = "Patient Encounter Diagnosis"
REFUSAL = "is not part of this document"


def refusal(fn):
	"""(exception type, message) of what `fn` raised, or None if it succeeded."""
	try:
		fn()
	except Exception as e:
		return type(e), str(e)
	finally:
		frappe.clear_messages()
	return None


def stored(doctype: str, name: str, *fields: str) -> dict | None:
	"""The row as the database holds it (read without permissions: this is the test's view)."""
	return frappe.db.get_value(doctype, name, [*PARENT_COLUMNS, *fields], as_dict=True)


@contextmanager
def posted():
	"""A stand-in POST request: `frappe.handler.run_doc_method` checks the HTTP method."""
	saved = getattr(frappe.local, "request", None), getattr(frappe.local, "response", None)
	frappe.local.request = frappe._dict(path="/api/method/run_doc_method", method="POST")
	frappe.local.response = frappe._dict(docs=[])
	try:
		yield
	finally:
		frappe.local.request, frappe.local.response = saved


def run(doc, method: str, via: str):
	"""`doc.<method>()`, or the same action as a form posts it: `run_doc_method` with the document,
	rows included, as JSON from the request."""
	if via == "document":
		return getattr(doc, method)()
	with posted():
		return run_doc_method(method, docs=json.dumps(doc.as_dict(convert_dates_to_str=True), default=str))


def ensure(doctype: str, name: str, values: dict) -> str:
	if not frappe.db.exists(doctype, name):
		frappe.get_doc({"doctype": doctype, **values}).insert(ignore_permissions=True)
	return name


class ChildRowCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.diagnoses = [
			ensure("Diagnosis", f"Synthetic diagnosis {i}", {"diagnosis": f"Synthetic diagnosis {i}"})
			for i in (1, 2)
		]
		cls.appointment_type = ensure(
			"Appointment Type", "Synthetic visit", {"appointment_type": "Synthetic visit"}
		)

	def setUp(self):
		# Fresh records per test (the class rolls back only at its end), written by each clinic's
		# staff, so `company` is stamped from their clinic.
		self.a_plan = self.care_plan(self.f.A, self.f.A.patient, ["A goal"])
		self.a_other_plan = self.care_plan(self.f.A, self.f.A.portal_patient, ["A other goal"])
		self.b_plan = self.care_plan(self.f.B, self.f.B.patient, ["B goal"])

	@staticmethod
	def care_plan(clinic, patient: str, goals: list[str]) -> str:
		with set_user(clinic.staff):
			return (
				frappe.get_doc(
					{
						"doctype": "Nursing Care Plan",
						"patient": patient,
						"status": "Active",
						"goals": [{"goal": g, "status": "In Progress"} for g in goals],
					}
				)
				.insert()
				.name
			)

	def encounter(self, clinic, diagnosis: str, submit: bool = False):
		doc = frappe.get_doc(
			{
				"doctype": "Patient Encounter",
				"patient": clinic.patient,
				"practitioner": clinic.practitioner,
				"appointment_type": self.appointment_type,
				"encounter_date": nowdate(),
				"encounter_time": nowtime(),
				"diagnosis": [{"diagnosis": diagnosis}],
			}
		)
		with set_user(clinic.staff):
			doc.insert()
			if submit:
				doc.submit()
		return doc

	def goal_of(self, plan: str) -> str:
		return frappe.get_all("Care Goal", {"parent": plan, "parenttype": "Nursing Care Plan"}, pluck="name")[
			0
		]

	def save_plan_with_row(self, user: str, plan: str, row: dict):
		"""Load `plan` as `user`, add `row` (carrying a `name`), save. What a form or API save sends."""
		with set_user(user):
			doc = frappe.get_doc("Nursing Care Plan", plan)
			doc.append("goals", row)
			return refusal(doc.save)


class TestTakeoverRefused(ChildRowCase):
	def test_other_clinics_row_is_refused_and_unchanged(self):
		victim = self.goal_of(self.b_plan)
		before = stored("Care Goal", victim, "goal", "status")
		err = self.save_plan_with_row(
			self.f.A.staff, self.a_plan, {"name": victim, "goal": "taken over", "status": "Met"}
		)
		self.assertIsNotNone(err, "Clinic A's save took over Clinic B's row")
		self.assertTrue(issubclass(err[0], frappe.ValidationError))
		self.assertEqual(stored("Care Goal", victim, "goal", "status"), before)
		self.assertEqual(before.parent, self.b_plan)

	def test_same_clinic_row_of_another_record_is_refused(self):
		victim = self.goal_of(self.a_other_plan)
		before = stored("Care Goal", victim, "goal", "status")
		err = self.save_plan_with_row(
			self.f.A.staff, self.a_plan, {"name": victim, "goal": "taken over", "status": "Met"}
		)
		self.assertIsNotNone(err, "a save took over a row of another record of the same clinic")
		self.assertEqual(stored("Care Goal", victim, "goal", "status"), before)

	def test_row_of_a_submitted_record_is_refused(self):
		signed = self.encounter(self.f.A, self.diagnoses[0], submit=True)
		victim = signed.diagnosis[0].name
		before = stored("Patient Encounter Diagnosis", victim, "diagnosis", "docstatus")
		draft = self.encounter(self.f.A, self.diagnoses[1])
		with set_user(self.f.A.staff):
			doc = frappe.get_doc("Patient Encounter", draft.name)
			doc.append("diagnosis", {"name": victim, "diagnosis": self.diagnoses[1]})
			err = refusal(doc.save)
		self.assertIsNotNone(err, "a draft took over a row of a submitted record")
		self.assertEqual(stored("Patient Encounter Diagnosis", victim, "diagnosis", "docstatus"), before)
		self.assertEqual(before.parent, signed.name)

	def test_row_of_another_doctype_is_refused(self):
		# Dynamic Link rows belong to Contacts, Addresses, ...: parenttype must match too.
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": "Synthetic address",
				"address_type": "Billing",
				"address_line1": "1 Synthetic Street",
				"city": "Synthetic City",
				"country": "United States",
				"links": [{"link_doctype": "Patient", "link_name": self.f.A.patient}],
			}
		).insert(ignore_permissions=True)
		victim = address.links[0].name
		before = stored("Dynamic Link", victim, "link_doctype", "link_name")
		doc = frappe.get_doc("Contact", self.f.A.contact)
		# Another patient: Contact.validate drops a row that repeats one of its links.
		doc.append("links", {"name": victim, "link_doctype": "Patient", "link_name": self.f.A.portal_patient})
		self.assertIsNotNone(refusal(doc.save), "a Contact took over an Address's link row")
		self.assertEqual(stored("Dynamic Link", victim, "link_doctype", "link_name"), before)

	def test_row_moved_between_table_fields_is_refused(self):
		# Navbar Settings has two tables of the same child DocType (Navbar Item).
		doc = frappe.get_doc("Navbar Settings")
		if not doc.settings_dropdown:
			doc.append("settings_dropdown", {"item_label": "Synthetic item", "item_type": "Separator"})
			doc.save()
			doc = frappe.get_doc("Navbar Settings")
		row = doc.settings_dropdown[-1]
		before = stored("Navbar Item", row.name, "item_label")
		doc.remove(row)
		doc.append("help_dropdown", {**row.as_dict(), "parentfield": "help_dropdown"})
		self.assertIsNotNone(refusal(doc.save), "a row moved between two table fields")
		self.assertEqual(stored("Navbar Item", row.name, "item_label"), before)

	def test_client_save_is_refused(self):
		victim = self.goal_of(self.b_plan)
		before = stored("Care Goal", victim, "goal")
		with set_user(self.f.A.staff):
			payload = frappe.get_doc("Nursing Care Plan", self.a_plan).as_dict(convert_dates_to_str=True)
			payload["goals"].append({"name": victim, "goal": "taken over", "status": "Met"})
			err = refusal(lambda: client_save(json.dumps(payload, default=str)))
		self.assertIsNotNone(err, "frappe.client.save took over Clinic B's row")
		self.assertEqual(stored("Care Goal", victim, "goal"), before)

	def test_client_insert_of_a_child_row_is_refused(self):
		victim = self.goal_of(self.b_plan)
		before = stored("Care Goal", victim, "goal")
		row = {
			"doctype": "Care Goal",
			"name": victim,
			"parenttype": "Nursing Care Plan",
			"parent": self.a_plan,
			"parentfield": "goals",
			"goal": "taken over",
			"status": "Met",
		}
		with set_user(self.f.A.staff):
			err = refusal(lambda: client_insert(json.dumps(row)))
		self.assertIsNotNone(err, "frappe.client.insert took over Clinic B's row")
		self.assertEqual(stored("Care Goal", victim, "goal"), before)

	def assert_guard_refused(self, err, victim: str, before: dict, what: str):
		self.assertIsNotNone(err, what)
		self.assertTrue(issubclass(err[0], frappe.ValidationError), err)
		self.assertIn(REFUSAL, err[1])
		self.assertEqual(stored(DIAGNOSIS_ROW, victim, "diagnosis", "docstatus"), before)

	def test_update_after_submit_is_refused(self):
		# Frappe's own check (_validate_update_after_submit) compares only the table's length and each
		# row with the stored row of the same name; the parent columns aren't fields. So a submitted
		# record that drops its row and takes another record's row, values unchanged, passes it.
		other = self.encounter(self.f.A, self.diagnoses[0], submit=True)
		own = self.encounter(self.f.A, self.diagnoses[1], submit=True)
		victim = other.diagnosis[0].name
		before = stored(DIAGNOSIS_ROW, victim, "diagnosis", "docstatus")
		with set_user(self.f.A.staff):
			doc = frappe.get_doc("Patient Encounter", own.name)
			row = frappe.get_doc("Patient Encounter", other.name).diagnosis[0].as_dict()
			doc.remove(doc.diagnosis[0])
			doc.append("diagnosis", row)
			err = refusal(doc.save)
		self.assert_guard_refused(
			err, victim, before, "an update after submit took over another record's row"
		)
		self.assertEqual(before.parent, other.name)

	def test_submit_is_refused(self):
		for via in ("document", "run_doc_method"):
			with self.subTest(via=via):
				signed = self.encounter(self.f.B, self.diagnoses[0], submit=True)
				victim = signed.diagnosis[0].name
				before = stored(DIAGNOSIS_ROW, victim, "diagnosis", "docstatus")
				draft = self.encounter(self.f.A, self.diagnoses[1])
				with set_user(self.f.A.staff):
					doc = frappe.get_doc("Patient Encounter", draft.name)
					doc.append("diagnosis", {"name": victim, "diagnosis": self.diagnoses[0]})
					err = refusal(lambda doc=doc, via=via: run(doc, "submit", via))
				self.assert_guard_refused(err, victim, before, f"a submit ({via}) took over Clinic B's row")
				self.assertEqual(before.parent, signed.name)
				self.assertEqual(frappe.db.get_value("Patient Encounter", draft.name, "docstatus"), 0)

	def test_cancel_is_refused(self):
		for via in ("document", "run_doc_method"):
			with self.subTest(via=via):
				signed = self.encounter(self.f.B, self.diagnoses[0], submit=True)
				victim = signed.diagnosis[0].name
				before = stored(DIAGNOSIS_ROW, victim, "diagnosis", "docstatus")
				own = self.encounter(self.f.A, self.diagnoses[1], submit=True)
				with set_user(self.f.A.staff):
					doc = frappe.get_doc("Patient Encounter", own.name)
					doc.remove(doc.diagnosis[0])
					doc.append("diagnosis", {"name": victim, "diagnosis": self.diagnoses[0]})
					err = refusal(lambda doc=doc, via=via: run(doc, "cancel", via))
				self.assert_guard_refused(err, victim, before, f"a cancel ({via}) took over Clinic B's row")
				self.assertEqual(before.parent, signed.name)
				self.assertEqual(frappe.db.get_value("Patient Encounter", own.name, "docstatus"), 1)


class TestLegitimateSavesWork(ChildRowCase):
	def test_edit_add_delete_and_reorder_rows(self):
		plan = self.care_plan(self.f.A, self.f.A.patient, ["one", "two", "three"])
		with set_user(self.f.A.staff):
			doc = frappe.get_doc("Nursing Care Plan", plan)
			first, second, third = doc.goals
			first.goal = "one, edited"
			doc.remove(second)
			doc.goals = [third, first]
			doc.append("goals", {"goal": "four", "status": "In Progress"})
			for idx, row in enumerate(doc.goals, start=1):
				row.idx = idx
			doc.save()
		goals = frappe.get_all(
			"Care Goal", {"parent": plan, "parenttype": "Nursing Care Plan"}, pluck="goal", order_by="idx"
		)
		self.assertEqual(goals, ["three", "one, edited", "four"])

	def test_row_stored_nowhere_is_left_to_frappe(self):
		# Frappe's UPDATE matches nothing for it, as before the guard; nothing else is touched.
		err = self.save_plan_with_row(
			self.f.A.staff, self.a_plan, {"name": "no-such-row", "goal": "x", "status": "Met"}
		)
		self.assertIsNone(err)
		self.assertFalse(frappe.db.exists("Care Goal", "no-such-row"))

	def test_own_row_deleted_underneath_still_saves(self):
		# Marley's manage_fee_validity deletes one of the record's own rows with frappe.db.delete,
		# then saves the document it loaded before: the stale row is stored nowhere.
		plan = self.care_plan(self.f.A, self.f.A.patient, ["kept", "deleted underneath"])
		with set_user(self.f.A.staff):
			doc = frappe.get_doc("Nursing Care Plan", plan)
			frappe.db.delete("Care Goal", {"name": doc.goals[1].name})
			doc.goals[0].goal = "kept, edited"
			doc.save()
		goals = frappe.get_all("Care Goal", {"parent": plan, "parenttype": "Nursing Care Plan"}, pluck="goal")
		self.assertEqual(goals, ["kept, edited"])

	def test_client_save_of_own_rows(self):
		with set_user(self.f.A.staff):
			payload = frappe.get_doc("Nursing Care Plan", self.a_plan).as_dict(convert_dates_to_str=True)
			payload["goals"][0]["goal"] = "edited through the API"
			client_save(json.dumps(payload, default=str))
		self.assertEqual(
			stored("Care Goal", self.goal_of(self.a_plan), "goal").goal, "edited through the API"
		)

	def test_submit_cancel_and_amend(self):
		# Marley's on_submit saves again ("Update"): the update-after-submit path with the same rows.
		original = self.encounter(self.f.A, self.diagnoses[0], submit=True)
		row = original.diagnosis[0].name
		with set_user(self.f.A.staff):
			frappe.get_doc("Patient Encounter", original.name).cancel()
			amended = frappe.copy_doc(frappe.get_doc("Patient Encounter", original.name))
			amended.docstatus = 0
			amended.amended_from = original.name
			amended.insert()
			amended.submit()
		self.assertNotEqual(amended.diagnosis[0].name, row)
		self.assertEqual(stored("Patient Encounter Diagnosis", row).parent, original.name)
		self.assertEqual(frappe.db.get_value("Patient Encounter", amended.name, "docstatus"), 1)

	def test_duplicate(self):
		with set_user(self.f.A.staff):
			copy = frappe.copy_doc(frappe.get_doc("Nursing Care Plan", self.a_plan)).insert()
		self.assertNotEqual(copy.goals[0].name, self.goal_of(self.a_plan))
		self.assertEqual(stored("Care Goal", self.goal_of(self.a_plan)).parent, self.a_plan)

	def test_import_update_of_own_rows(self):
		# Data Import updating an existing record sends its child rows with their IDs.
		doc = frappe.get_doc("Nursing Care Plan", self.a_plan)
		data = doc.as_dict()
		data["goals"][0]["goal"] = "edited by import"
		frappe.flags.in_import = True
		try:
			frappe.get_doc(data).save()
		finally:
			frappe.flags.in_import = False
		self.assertEqual(stored("Care Goal", self.goal_of(self.a_plan), "goal").goal, "edited by import")


class TestQueryCount(ChildRowCase):
	def care_goal_selects(self, fn) -> int:
		real = frappe.db.sql
		seen = []

		def counting(query, *args, **kwargs):
			text = str(query)
			if text.lstrip().upper().startswith("SELECT") and "tabCare Goal" in text:
				seen.append(text)
			return real(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=counting):
			fn()
		return len(seen)

	def save_with_five_rows(self, guarded: bool) -> int:
		plan = self.care_plan(self.f.A, self.f.A.patient, ["1", "2", "3", "4", "5"])
		doc = frappe.get_doc("Nursing Care Plan", plan)
		doc.goals[0].goal = "1, edited"
		if guarded:
			return self.care_goal_selects(doc.save)
		from clinic_network import child_rows

		with patch.object(child_rows, "check_rows", lambda *a, **k: None):
			return self.care_goal_selects(doc.save)

	def test_one_query_per_table_field_whatever_the_row_count(self):
		self.assertEqual(self.save_with_five_rows(True) - self.save_with_five_rows(False), 1)

	def test_no_query_on_insert(self):
		doc = frappe.get_doc(
			{
				"doctype": "Nursing Care Plan",
				"patient": self.f.A.patient,
				"status": "Closed",
				"company": self.f.A.company,
				"goals": [{"goal": "x", "status": "Met"}],
			}
		)
		self.assertEqual(self.care_goal_selects(doc.insert), 0)
