"""US4: nothing is shared by accident (FR-006 to FR-009; SC-002)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import scope
from clinic_network.tests.fixtures import make_two_clinics

UNCLASSIFIED_PROBE = "Clinic Unclassified Probe"


class TestClassification(IntegrationTestCase):
	def installed_doctypes(self):
		return frappe.get_all("DocType", filters={"is_virtual": 0, "custom": 0}, pluck="name")

	def test_every_installed_doctype_is_classified(self):
		unclassified = sorted(dt for dt in self.installed_doctypes() if scope.scope_of(dt) is None)
		self.assertEqual(unclassified, [], "add these to a clinic_scope declaration")

	def test_no_doctype_is_declared_twice(self):
		conflicts = {dt: sorted(s) for dt, s in scope.declarations().items() if len(s) > 1}
		self.assertEqual(conflicts, {})

	def test_every_direct_doctype_has_a_company_field(self):
		missing = sorted(
			dt
			for dt in self.installed_doctypes()
			if scope.scope_of(dt) == scope.DIRECT and not scope.has_company_field(dt)
		)
		self.assertEqual(missing, [], "run bench migrate, or fix the declaration")


class TestUnclassifiedIsBlocked(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		if not frappe.db.exists("DocType", UNCLASSIFIED_PROBE):
			frappe.get_doc(
				{
					"doctype": "DocType",
					"name": UNCLASSIFIED_PROBE,
					"module": "Clinic Network",
					"custom": 1,
					"autoname": "hash",
					"fields": [{"fieldname": "note", "fieldtype": "Data", "label": "Note"}],
					"permissions": [{"role": "Healthcare Administrator", "read": 1, "write": 1, "create": 1}],
				}
			).insert()
		cls.probe = frappe.get_doc({"doctype": UNCLASSIFIED_PROBE, "note": "synthetic"}).insert()

	@classmethod
	def tearDownClass(cls):
		frappe.delete_doc("DocType", UNCLASSIFIED_PROBE, force=True)
		super().tearDownClass()

	def test_unclassified_doctype_is_unreadable_by_clinic_members(self):
		self.assertIsNone(scope.scope_of(UNCLASSIFIED_PROBE))
		with set_user(self.f.A.staff):
			self.assertEqual(frappe.get_list(UNCLASSIFIED_PROBE, pluck="name"), [])
			self.assertFalse(frappe.has_permission(UNCLASSIFIED_PROBE, doc=self.probe.name))

	def test_unclassified_doctype_is_readable_by_platform_superusers(self):
		self.assertIn(self.probe.name, frappe.get_list(UNCLASSIFIED_PROBE, pluck="name"))
