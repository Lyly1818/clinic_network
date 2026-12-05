"""US7: clinical modules plug in through one interface (contracts/api.md; FR-024, FR-025)."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import api, tenancy
from clinic_network.tests.fixtures import make_two_clinics

MODULE_HOOK = [
	{"name": "probe", "label": "Probe Module", "is_active": "clinic_network.tests.test_api.probe_active"}
]


def probe_active(company: str) -> bool:
	return company.startswith("Clinic A")


class TestPublicInterface(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_contract_surface(self):
		self.assertEqual(
			sorted(api.__all__),
			sorted(
				[
					"ClinicDecryptionError",
					"assert_same_clinic",
					"cross_clinic",
					"current_clinic",
					"decrypt",
					"encrypt",
					"has_feature",  # v1.1, ADR-005
					"log_access",
					"registered_modules",
					"same_clinic_has_permission",
					"same_clinic_query",
					"send",  # v1.2, ADR-005
				]
			),
		)

	def test_current_clinic_outside_a_request_is_the_members_clinic(self):
		with set_user(self.f.B.staff):
			self.assertEqual(api.current_clinic(), self.f.B.company)
		self.assertIsNone(api.current_clinic())  # Administrator: no clinic

	def test_assert_same_clinic(self):
		with set_user(self.f.A.staff):
			api.assert_same_clinic(frappe.get_doc("Patient", self.f.A.patient))
			with self.assertRaises(frappe.PermissionError):
				api.assert_same_clinic(frappe.get_doc("Patient", self.f.B.patient))

	def test_registered_modules(self):
		real_get_hooks = frappe.get_hooks

		def get_hooks(hook=None, *args, **kwargs):
			return MODULE_HOOK if hook == "clinic_modules" else real_get_hooks(hook, *args, **kwargs)

		with patch.object(frappe, "get_hooks", get_hooks):
			modules = {k: api.registered_modules(self.f[k].company) for k in "AB"}
		self.assertEqual([m["active"] for m in modules["A"]], [True])
		self.assertEqual([m["active"] for m in modules["B"]], [False])
		self.assertEqual(modules["A"][0]["label"], "Probe Module")

	def test_cross_clinic_lifts_filtering_and_restores_it(self):
		with set_user(self.f.A.staff):
			self.assertEqual(tenancy.access()[0], tenancy.CLINIC)
			with api.cross_clinic("synthetic"):
				self.assertEqual(tenancy.access()[0], tenancy.ALL)
				with api.cross_clinic("nested"):
					pass
				self.assertEqual(tenancy.access()[0], tenancy.ALL)
			self.assertEqual(tenancy.access()[0], tenancy.CLINIC)
			with self.assertRaises(RuntimeError), api.cross_clinic("raises"):
				raise RuntimeError
			self.assertEqual(tenancy.access()[0], tenancy.CLINIC)

	def test_cross_clinic_needs_a_reason(self):
		with self.assertRaises(frappe.ValidationError), api.cross_clinic("  "):
			pass
