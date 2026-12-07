"""Dashboard Chart data stays inside each clinic (spec 3.4; specs/024-heatmap-isolation).

Frappe's `frappe.desk.doctype.dashboard_chart.dashboard_chart.get` is whitelisted and takes the
chart as caller-supplied JSON. Its Heatmap branch queried with `frappe.qb.get_query`, which skips
permissions.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import dashboards
from clinic_network.tests.fixtures import make_two_clinics
from clinic_network.tests.harness import CHART_GET, chart_endpoint

TEST_CHART = "Clinic Network Test Chart (Patients by Company)"


def heatmap(doctype: str, filters: list, year: int, **chart):
	chart = {
		"chart_type": "Count",
		"type": "Heatmap",
		"document_type": doctype,
		"based_on": "creation",
	} | chart
	return chart_endpoint()(
		chart=frappe.as_json(chart), no_cache=1, filters=frappe.as_json(filters), heatmap_year=year
	)


class TestDashboardChartIsolation(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def _year(self, doctype: str, name: str) -> int:
		return frappe.db.get_value(doctype, name, "creation").year

	def test_requests_run_the_clinic_safe_chart(self):
		# What a request runs is the last override listed. An app installed after clinic_network may
		# override the endpoint too; it must call through to ours (specs/051-override-chain-tests).
		overrides = frappe.get_hooks("override_whitelisted_methods")[CHART_GET]
		self.assertIn("clinic_network.dashboards.get", overrides)
		mine = self.f.A.patient
		with patch("clinic_network.dashboards.get", wraps=dashboards.get) as clinic_safe:
			with set_user(self.f.A.staff):
				data = heatmap("Patient", [["Patient", "name", "=", mine]], self._year("Patient", mine))
		clinic_safe.assert_called_once()
		self.assertEqual(sum(data["dataPoints"].values()), 1)

	def test_heatmap_counts_nothing_of_another_clinic(self):
		for me, other in (("A", "B"), ("B", "A")):
			for doctype, attr in (("Patient", "patient"), ("Vital Signs", "vitals")):
				with self.subTest(user=me, doctype=doctype):
					theirs = self.f[other][attr]
					with set_user(self.f[me].staff):
						data = heatmap(doctype, [[doctype, "name", "=", theirs]], self._year(doctype, theirs))
					self.assertEqual(data["dataPoints"], {})

	def test_heatmap_value_probe_of_another_clinic_finds_nothing(self):
		"""A `like` filter on a field is how the heatmap tested values; it must see only own rows."""
		theirs = self.f.B.patient
		with set_user(self.f.A.staff):
			data = heatmap(
				"Patient", [["Patient", "first_name", "like", "Patient B%"]], self._year("Patient", theirs)
			)
		self.assertEqual(data["dataPoints"], {})

	def test_heatmap_counts_own_clinic_records(self):
		mine = self.f.A.patient
		with set_user(self.f.A.staff):
			data = heatmap("Patient", [["Patient", "name", "=", mine]], self._year("Patient", mine))
		self.assertEqual(sum(data["dataPoints"].values()), 1)

	def test_heatmap_needs_read_on_its_doctype(self):
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			heatmap("Clinic Account", [], 2026)

	def test_unsaved_chart_needs_read_on_its_doctype(self):
		chart = {
			"chart_type": "Group By",
			"document_type": "Clinic Account",
			"group_by_based_on": "status",
			"group_by_type": "Count",
		}
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			chart_endpoint()(chart=frappe.as_json(chart), no_cache=1)

	def test_heatmap_refuses_a_parent_doctype_it_cannot_read(self):
		"""A child DocType is read through its parent: the caller-chosen parent needs read too."""
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			heatmap("Has Role", [], 2026, parent_document_type="Clinic Account")

	def test_group_by_chart_counts_only_own_clinic(self):
		chart = {
			"chart_type": "Group By",
			"document_type": "Patient",
			"group_by_based_on": "company",
			"group_by_type": "Count",
		}
		filters = [["Patient", "name", "in", [self.f.A.patient, self.f.B.patient]]]
		with set_user(self.f.A.staff):
			data = chart_endpoint()(chart=frappe.as_json(chart), no_cache=1, filters=frappe.as_json(filters))
		self.assertEqual(sum(data["datasets"][0]["values"]), 1)

	def test_a_saved_chart_counts_for_each_caller_and_uses_no_shared_cache(self):
		"""A chart is site-wide, its result per caller. A result kept under the chart's name alone
		(`chart-data:<name>`, which upstream's cache_source reads) would be shared by every clinic."""
		doc = self._saved_chart([["Patient", "name", "=", self.f.A.patient]])
		frappe.cache.set_value(f"chart-data:{TEST_CHART}", frappe.as_json({"planted": 1}))
		with set_user(self.f.A.staff):
			mine = chart_endpoint()(chart_name=TEST_CHART)
		with set_user(self.f.B.staff):
			theirs = chart_endpoint()(chart_name=TEST_CHART)
			# the same chart sent as JSON without no_cache: upstream reads the cache by the chart's name
			unsaved_by_name = chart_endpoint()(chart=frappe.as_json(doc.as_dict()))
		self.assertEqual(sum(mine["datasets"][0]["values"]), 1)
		self.assertIsNone(theirs)
		self.assertIsNone(unsaved_by_name)

	def test_a_saved_chart_of_an_unreadable_doctype_is_refused(self):
		self._saved_chart([], document_type="Clinic Account", group_by_based_on="status")
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			chart_endpoint()(chart_name=TEST_CHART)

	def test_a_time_series_chart_takes_the_desks_blank_arguments(self):
		"""The desk sends unset arguments as empty strings. Upstream's cache_source turned them into
		None before calling `get`; without it, `to_date=""` reached `add_to_date` and raised a
		TypeError on every Count/Sum/Average chart (Healthcare workspace, "Daily New Patients")."""
		self._saved_chart(
			[["Patient", "name", "in", [self.f.A.patient, self.f.B.patient]]],
			chart_type="Count",
			type="Line",
			based_on="creation",
			timespan="Last Year",
			time_interval="Monthly",
		)
		blank = dict.fromkeys(("from_date", "to_date", "timespan", "time_interval", "heatmap_year"), "")
		with set_user(self.f.A.staff):
			data = chart_endpoint()(chart_name=TEST_CHART, refresh=1, **blank)
		self.assertEqual(sum(data["datasets"][0]["values"]), 1)

	def _saved_chart(self, filters: list, **values):
		frappe.cache.delete_value(f"chart-data:{TEST_CHART}")
		self.addCleanup(frappe.cache.delete_value, f"chart-data:{TEST_CHART}")
		if frappe.db.exists("Dashboard Chart", TEST_CHART):
			frappe.delete_doc("Dashboard Chart", TEST_CHART, force=True)
		doc = frappe.get_doc(
			{
				"doctype": "Dashboard Chart",
				"chart_name": TEST_CHART,
				"chart_type": "Group By",
				"document_type": "Patient",
				"group_by_based_on": "company",
				"group_by_type": "Count",
				"type": "Bar",
				"filters_json": frappe.as_json(filters),
				"is_public": 1,
				**values,
			}
		)
		doc.insert()
		self.addCleanup(frappe.delete_doc, "Dashboard Chart", doc.name, force=True)
		return doc
