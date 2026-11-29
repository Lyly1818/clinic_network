"""Link-to-User fields can't probe other clinics' accounts (specs/012 US2).

Frappe validates links before any document event, and "Could not find User x" differs from a
successful save. A clinic member may name only users of their own clinic; anyone else, existing
or not, gets one answer.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import user_links
from clinic_network.tests.fixtures import PLATFORM_USER, make_two_clinics
from clinic_network.tests.test_tenancy import EndToEndCase

NOBODY = "nobody-at-all@nowhere.test"
# Marley DocTypes the PR #5 review named; the metadata enumeration must include them.
NAMED_IN_REVIEW = {
	"Clinical Note",
	"Intake Output Entry",
	"Medication Administration",
	"Nursing Care Plan",
	"Shift Handover",
}


def refusal(fn):
	"""(exception type, message) of what `fn` raised, or None if it succeeded."""
	try:
		fn()
	except Exception as e:
		return type(e), str(e)
	finally:
		frappe.clear_messages()
	return None


class UserLinkCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def note(self, user: str, patient: str | None = None):
		return frappe.get_doc(
			{"doctype": "Clinical Note", "patient": patient or self.f.A.patient, "user": user, "note": "x"}
		)

	def insert_as(self, actor: str, doc):
		with set_user(actor):
			return refusal(lambda: doc.insert())


class TestProbe(UserLinkCase):
	def test_other_clinics_user_and_nonexistent_user_get_the_same_answer(self):
		other = self.insert_as(self.f.A.staff, self.note(self.f.B.staff))
		missing = self.insert_as(self.f.A.staff, self.note(NOBODY))
		self.assertIsNotNone(other, "a user of another clinic was linked")
		self.assertEqual(other, missing)
		self.assertTrue(issubclass(other[0], frappe.PermissionError))

	def test_platform_user_is_refused_the_same_way(self):
		self.assertEqual(
			self.insert_as(self.f.A.staff, self.note(PLATFORM_USER)),
			self.insert_as(self.f.A.staff, self.note(NOBODY)),
		)

	def test_own_clinics_staff_and_clients_are_allowed(self):
		self.assertIsNone(self.insert_as(self.f.A.staff, self.note(self.f.A.staff)))
		self.assertIsNone(self.insert_as(self.f.A.staff, self.note(self.f.A.client)))

	def test_framework_doctype_is_covered(self):
		def todo(user):
			return frappe.get_doc({"doctype": "ToDo", "description": "x", "allocated_to": user})

		self.assertEqual(
			self.insert_as(self.f.A.staff, todo(self.f.B.staff)),
			self.insert_as(self.f.A.staff, todo(NOBODY)),
		)
		self.assertIsNotNone(self.insert_as(self.f.A.staff, todo(NOBODY)))
		self.assertIsNone(self.insert_as(self.f.A.staff, todo(self.f.A.staff)))

	def test_dynamic_link_to_user_is_covered(self):
		def todo(user):
			return frappe.get_doc(
				{"doctype": "ToDo", "description": "x", "reference_type": "User", "reference_name": user}
			)

		other = self.insert_as(self.f.A.staff, todo(self.f.B.staff))
		self.assertIsNotNone(other)
		self.assertEqual(other, self.insert_as(self.f.A.staff, todo(NOBODY)))

	def test_save_is_checked_too(self):
		doc = self.note(self.f.A.staff).insert()
		doc.user = self.f.B.staff
		with set_user(self.f.A.staff):
			other = refusal(doc.save)
		doc.reload()
		doc.user = NOBODY
		with set_user(self.f.A.staff):
			missing = refusal(doc.save)
		self.assertIsNotNone(other)
		self.assertEqual(other, missing)

	def test_unchanged_foreign_value_saves(self):
		doc = self.note("Administrator").insert()  # stored before the rule, by a system context
		doc.note = "edited"
		with set_user(self.f.A.staff):
			self.assertIsNone(refusal(doc.save))

	def test_platform_and_administrator_keep_upstream_behaviour(self):
		self.assertIsNone(refusal(lambda: self.note(self.f.B.staff).insert()))  # Administrator

	def test_has_permission_for_another_user_does_not_raise(self):
		with set_user(self.f.A.staff):
			self.assertTrue(user_links.has_permission(self.note(NOBODY), "create", user=self.f.B.staff))


class TestOtherClinicsRecords(UserLinkCase):
	"""A payload that names another clinic, or a save of its record, must not reveal its members or
	what its fields hold (review of #11, R1): the check is against the member's own clinic only."""

	def test_explicit_foreign_company_reveals_nothing(self):
		def note(user):
			doc = self.note(user)
			doc.company = self.f.B.company
			return doc

		def todo(user):
			return frappe.get_doc(
				{"doctype": "ToDo", "description": "x", "allocated_to": user, "company": self.f.B.company}
			)

		for make in (note, todo):
			answers = {
				self.insert_as(self.f.A.staff, make(u)) for u in (self.f.B.staff, self.f.B.client, NOBODY)
			}
			self.assertEqual(len(answers), 1, (make.__name__, answers))
			self.assertIsNotNone(next(iter(answers)))

	def test_saving_another_clinics_record_reveals_nothing_it_holds(self):
		stored = self.note(self.f.B.staff, patient=self.f.B.patient).insert()  # Clinic B's own note

		def save_as_a(user):
			doc = frappe.get_doc("Clinical Note", stored.name)
			doc.update({"user": user, "note": "edited"})
			with set_user(self.f.A.staff):
				return refusal(doc.save)

		answers = {save_as_a(u) for u in (self.f.B.staff, self.f.B.client, NOBODY)}  # unchanged first
		self.assertEqual(len(answers), 1, answers)
		self.assertIsNotNone(next(iter(answers)))


class TestShareArguments(UserLinkCase):
	def test_share_never_passes_request_flags_upstream(self):
		"""Upstream share.add hands **kwargs to add_docshare(flags=...): ignore_share_permission."""
		import frappe.share

		with (
			patch.object(frappe.share, "add_docshare") as add_docshare,
			set_user(self.f.A.staff),
		):
			user_links.share_add(
				"Patient", self.f.A.patient, user=self.f.A.staff, flags={"ignore_share_permission": 1}
			)
		self.assertIsNone(add_docshare.call_args.kwargs.get("flags"))

	def test_removing_a_share_needs_no_user_check(self):
		with set_user(self.f.A.staff):
			self.assertIsNone(
				refusal(
					lambda: user_links.share_set_permission(
						"Patient", self.f.A.patient, NOBODY, "read", value=0
					)
				)
			)


class TestEveryAffectedDocType(UserLinkCase):
	"""Every DocType with a Link-to-User field (child tables included) that clinic staff can create,
	read from metadata so a new DocType or Custom Field is covered without updating a list."""

	def test_metadata_lists_the_reviewed_doctypes(self):
		self.assertLessEqual(NAMED_IN_REVIEW, set(user_links.affected_doctypes()))

	def test_each_affected_doctype_refuses_the_probe(self):
		missed = []
		with set_user(self.f.A.staff):
			creatable = [dt for dt in user_links.affected_doctypes() if frappe.has_permission(dt, "create")]
		self.assertLessEqual(NAMED_IN_REVIEW, set(creatable))
		for doctype in creatable:
			for table, fieldname in user_links.user_link_fields(doctype):
				for value in (self.f.B.staff, NOBODY):
					doc = frappe.new_doc(doctype)
					if doc.meta.has_field("company"):
						doc.company = self.f.A.company
					if table:
						doc.append(table, {fieldname: value})
					else:
						doc.set(fieldname, value)
					with set_user(self.f.A.staff):
						answer = refusal(lambda doc=doc: frappe.has_permission(doctype, "create", doc=doc))
					if answer is None or not issubclass(answer[0], frappe.PermissionError):
						missed.append((doctype, table, fieldname, value, answer))
		self.assertEqual(missed, [])


class TestAssignAndShareEndpoints(EndToEndCase):
	"""Assign To and Share save with ignore_permissions, so the permission hook doesn't see the user
	they name; each endpoint checks it first (one answer for another clinic's user and nobody)."""

	def call(self, method, **params):
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}
		response = self.request("post", f"/api/method/{method}", self.f.A.domain, headers=auth, json=params)
		messages = frappe.parse_json((response.json or {}).get("_server_messages") or "[]")
		texts = [frappe.parse_json(m).get("message") for m in messages]
		return response.status_code, response.json.get("exc_type"), texts

	def assert_one_answer(self, method, own, params):
		other = self.call(method, **params(self.f.B.staff))
		self.assertEqual(other[0], 403, other)
		self.assertEqual(other, self.call(method, **params(NOBODY)))
		self.assertEqual(other, self.call(method, **params(PLATFORM_USER)))
		self.assertEqual(self.call(method, **params(own))[0], 200)

	def test_assign_to(self):
		self.assert_one_answer(
			"frappe.desk.form.assign_to.add",
			self.f.A.staff,
			params=lambda user: {"doctype": "Patient", "name": self.f.A.patient, "assign_to": [user]},
		)

	def test_assign_to_many(self):
		names = frappe.as_json([self.f.A.patient])
		self.assert_one_answer(
			"frappe.desk.form.assign_to.add_multiple",
			self.f.A.staff,
			params=lambda user: {"doctype": "Patient", "name": names, "assign_to": [user]},
		)

	def test_share(self):
		self.assert_one_answer(
			"frappe.share.add",
			self.f.A.staff,
			params=lambda user: {"doctype": "Patient", "name": self.f.A.patient, "user": user},
		)

	def test_share_permission(self):
		self.assert_one_answer(
			"frappe.share.set_permission",
			self.f.A.staff,
			params=lambda user: {
				"doctype": "Patient",
				"name": self.f.A.patient,
				"user": user,
				"permission_to": "read",
			},
		)
