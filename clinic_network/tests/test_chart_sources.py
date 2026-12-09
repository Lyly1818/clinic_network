"""Dashboard chart sources stay inside each clinic (wave 2 isolation review H1 and M7;
specs/026-chart-source-isolation).

A chart of type Custom calls its Dashboard Chart Source's whitelisted `get` directly. Marley's
`department_wise_patient_appointments` counted with `frappe.db.count` (no permissions): a clinic
member got every clinic's counts, and a `patient_name` filter confirmed another clinic's patient.
`insurance_claim_status` and `service_unit_type_wise_admission_status` queried filtered only by a
caller-supplied `company`. Every source read a site-wide cache key named after the chart.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import dashboards, tenancy
from clinic_network.tests.fixtures import STAFF_ROLES, make_two_clinics, whitelisted_for_test

MARLEY = "healthcare.healthcare.dashboard_chart_source.{0}.{0}.get"
DEPARTMENT = "CN Chart Source Dept (Test)"
UNIT_TYPE = "CN Chart Source Ward Type (Test)"
PAYOR = "CN Chart Source Payor (Test)"


def source(path: str):
	"""The function a request for a chart source runs (after override_whitelisted_methods)."""
	return frappe.get_attr(frappe.override_whitelisted_method(path))


def marley(name: str):
	return source(MARLEY.format(name))


SOURCES = {
	"department_wise_patient_appointments": "Department wise Patient Appointments",
	"insurance_claim_status": "Insurance Claim Status",
	"service_unit_type_wise_admission_status": "Service Unit Type wise Admission Status",
}


def chart_name(name: str) -> str:
	return f"CN Chart Source {name} (Test)"


def saved_chart(name: str) -> str:
	"""A public Custom chart on Marley's source, as the desk calls it (by name, refresh=1)."""
	chart = chart_name(name)
	if not frappe.db.exists("Dashboard Chart", chart):
		frappe.get_doc(
			{
				"doctype": "Dashboard Chart",
				"chart_name": chart,
				"chart_type": "Custom",
				"source": SOURCES[name],
				"type": "Bar",
				"is_public": 1,
				"filters_json": "{}",
				"roles": [{"role": role} for role in STAFF_ROLES],  # how a chart is shown to staff
			}
		).insert()
	return chart


def count(name: str, filters: dict) -> dict:
	return marley(name)(chart_name=chart_name(name), filters=frappe.as_json(filters), refresh=1)


def _insert(doctype: str, name: str, values: dict):
	# written directly: these rows only need to exist for the counts (no controller logic needed)
	if not frappe.db.exists(doctype, name):
		frappe.get_doc({"doctype": doctype, "name": name, **values}).db_insert()


class TestChartSources(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		for name in SOURCES:
			saved_chart(name)
		if not frappe.db.exists("Medical Department", DEPARTMENT):
			frappe.get_doc({"doctype": "Medical Department", "department": DEPARTMENT}).insert()
		b = cls.f.B
		cls.b_patient_name = frappe.db.get_value("Patient", b.patient, "patient_name")
		_insert(
			"Patient Appointment",
			"CN-CHART-APT-B",
			{
				"patient": b.patient,
				"patient_name": cls.b_patient_name,
				"practitioner": b.practitioner,
				"department": DEPARTMENT,
				"company": b.company,
				"status": "Scheduled",
				"appointment_date": "2026-11-30",
			},
		)
		_insert(
			"Insurance Claim",
			"CN-CHART-CLAIM-B",
			{"company": b.company, "insurance_payor": PAYOR, "docstatus": 1, "approved_amount": 123},
		)
		_insert(
			"Inpatient Record",
			"CN-CHART-IP-B",
			{
				"company": b.company,
				"patient": b.patient,
				"admission_service_unit_type": UNIT_TYPE,
				"status": "Admitted",
			},
		)

	def _department(self, data: dict) -> dict:
		if DEPARTMENT not in data["labels"]:
			return {}
		i = data["labels"].index(DEPARTMENT)
		return {d["name"]: d["values"][i] for d in data["datasets"]}

	def test_department_counts_only_the_callers_clinic(self):
		with set_user(self.f.A.staff):
			mine = self._department(count("department_wise_patient_appointments", {}))
		self.assertFalse(any(mine.values()), mine)
		with set_user(self.f.B.staff):
			theirs = self._department(count("department_wise_patient_appointments", {}))
		self.assertEqual(theirs.get("Scheduled"), 1)

	def test_department_patient_name_probe_finds_nothing(self):
		"""The review's probe: another clinic's patient name as a filter, a fresh result each time."""
		for filters in ({"patient_name": self.b_patient_name}, {"company": self.f.B.company}):
			with self.subTest(filters=filters), set_user(self.f.A.staff):
				data = count("department_wise_patient_appointments", filters)
				for dataset in data["datasets"]:
					self.assertFalse(any(dataset["values"]), data)

	def test_raw_query_sources_count_only_the_callers_clinic(self):
		b = self.f.B.company
		for name, label in (
			("insurance_claim_status", PAYOR),
			("service_unit_type_wise_admission_status", UNIT_TYPE),
		):
			for company in (b, b.lower(), f"{b} ", b.upper()):
				with self.subTest(source=name, company=company), set_user(self.f.A.staff):
					try:
						data = count(name, {"company": company})
					except frappe.PermissionError:
						continue  # no read on the DocType: nothing counted either
					self.assertNotIn(label, data["labels"])
			with self.subTest(source=name, own=True), set_user("Administrator"):
				self.assertIn(label, count(name, {"company": b})["labels"])

	def test_no_source_serves_the_shared_cache(self):
		"""`cache_source` reads one key per chart name for the whole site (written by nothing today)."""
		chart = "CN Chart Source Cached (Test)"
		marker = {"labels": ["planted by another clinic"], "datasets": []}
		for path, target in self._sources():
			with self.subTest(source=path):
				frappe.cache.set_value(f"chart-data:{chart}", frappe.as_json(marker))
				self.assertNotEqual(target, path)
				fn = frappe.get_attr(target)
				self.assertIn(fn, frappe.whitelisted)
				with set_user(self.f.A.staff):
					try:
						data = fn(chart=frappe.as_json({"name": chart}), filters={})
					except Exception:  # a source may refuse or need more arguments: not the cache
						continue
				self.assertNotEqual(data, marker)
		frappe.cache.delete_value(f"chart-data:{chart}")

	def _sources(self):
		for path in frappe.get_hooks("override_whitelisted_methods", {}):
			if ".dashboard_chart_source." in path:
				yield path, frappe.override_whitelisted_method(path)


class TestCheckArgumentsCompanyNames(IntegrationTestCase):
	"""Review M7: the database matches Company names without case or trailing spaces."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_another_clinic_in_any_case_or_spacing_is_refused(self):
		b = self.f.B.company
		for name in (b.lower(), b.upper(), f"{b} ", f" {b}", f"{b.lower()}  "):
			for args in ({"company": name}, {"filters": frappe.as_json({"company": name})}):
				with self.subTest(args=args), self.assertRaises(frappe.PermissionError):
					tenancy.check_arguments(self.f.A.company, frappe._dict(args))

	def test_own_clinic_in_any_case_passes(self):
		a = self.f.A.company
		for name in (a, a.lower(), f"{a} "):
			with self.subTest(name=name):
				tenancy.check_arguments(a, frappe._dict({"company": name}))


ADMISSIONS = MARLEY.format("admissions_vs_discharges")


def _marleys_admissions_vs_discharges():
	"""Marley v16.10.0's `admissions_vs_discharges` source (dashboard rebuild 5e895c21), for a
	pinned Marley without it: whitelisted, `cache_source`, counting Inpatient Records by admission
	and discharge time through `get_chart_config`, with only an optional `company` filter."""
	import types

	from frappe.desk.doctype.dashboard_chart.dashboard_chart import get_chart_config
	from frappe.utils import get_datetime
	from frappe.utils.dashboard import cache_source

	module = types.ModuleType(ADMISSIONS.rsplit(".", 1)[0])
	series_names = {"admitted_datetime": "Admissions", "discharge_datetime": "Discharges"}

	def conditions(filters):
		if filters.get("company"):
			return [["Inpatient Record", "company", "=", filters.get("company")]]
		return []

	def series_config(date_field, filters, period):
		series = frappe._dict(
			name=series_names[date_field],
			document_type="Inpatient Record",
			based_on=date_field,
			chart_type="Count",
		)
		config = get_chart_config(
			series,
			conditions(filters),
			period.timespan,
			period.time_interval,
			period.from_date,
			period.to_date,
		)
		config["datasets"][0]["name"] = series.name
		return config

	def get(
		chart_name=None,
		chart=None,
		no_cache=None,
		filters=None,
		from_date=None,
		to_date=None,
		timespan=None,
		time_interval=None,
		heatmap_year=None,
	):
		frappe.has_permission("Inpatient Record", "read", throw=True)
		settings = frappe.get_doc("Dashboard Chart", chart_name) if chart_name else frappe._dict()
		period = frappe._dict(
			timespan=timespan or settings.timespan or "Last Quarter",
			time_interval=time_interval or settings.time_interval or "Weekly",
		)
		if period.timespan == "Select Date Range":
			period.from_date = get_datetime(from_date or settings.from_date)
			period.to_date = get_datetime(to_date or settings.to_date)
		configs = [series_config(field, frappe.parse_json(filters) or {}, period) for field in series_names]
		return {
			"labels": configs[0]["labels"],
			"datasets": [config["datasets"][0] for config in configs],
		}

	get.__module__ = module.__name__
	module.get = cache_source(get)  # whitelisted only while the tests run (setUpClass)
	return module


class TestAdmissionsVsDischarges(IntegrationTestCase):
	"""Marley v16.10.0's `admissions_vs_discharges` (nightly upstream-heads CI red since 2026-12-04):
	`cache_source` shares one result per chart name across clinics, and `company` is the caller's to
	set. It counts through `get_chart_config` (frappe.get_list), so it runs unwrapped with the
	caller's clinic as `company`, like the other pass-through sources."""

	CHART = "CN Chart Source Admissions (Test)"

	@classmethod
	def setUpClass(cls):
		import importlib
		import sys

		super().setUpClass()
		cls.f = make_two_clinics()
		try:
			importlib.import_module(ADMISSIONS.rsplit(".", 1)[0])
		except ImportError:  # the pinned Marley: put v16.10.0's source in place
			module = _marleys_admissions_vs_discharges()
			cls.enterClassContext(patch.dict(sys.modules, {module.__name__: module}))
			cls.enterClassContext(whitelisted_for_test(module.get))
		if not frappe.db.exists("Dashboard Chart", cls.CHART):
			frappe.get_doc(
				{
					"doctype": "Dashboard Chart",
					"chart_name": cls.CHART,
					"chart_type": "Custom",
					"source": "Department wise Patient Appointments",  # any saved Custom chart
					"type": "Line",
					"is_public": 1,
					"filters_json": "{}",
					"timespan": "Last Quarter",
					"time_interval": "Weekly",
					"roles": [{"role": role} for role in STAFF_ROLES],
				}
			).insert()
		when = frappe.utils.add_days(frappe.utils.now_datetime(), -2)  # inside "Last Quarter"
		for clinic, name in ((cls.f.A, "CN-CHART-ADM-A"), (cls.f.B, "CN-CHART-ADM-B")):
			_insert(
				"Inpatient Record",
				name,
				{
					"company": clinic.company,
					"patient": clinic.patient,
					"status": "Discharged",
					"admitted_datetime": when,
					"discharge_datetime": when,
				},
			)

	def call(self, **kwargs) -> dict:
		return source(ADMISSIONS)(chart_name=self.CHART, **kwargs)

	@staticmethod
	def totals(data: dict) -> dict:
		return {d["name"]: sum(d["values"]) for d in data["datasets"]}

	def test_the_source_is_wrapped(self):
		# What a request runs is the last override listed. An app installed after clinic_network may
		# override the source too; it must call through to ours (specs/052-override-chain-rest).
		ours = "clinic_network.dashboards.admissions_vs_discharges"
		self.assertIn(ours, frappe.get_hooks("override_whitelisted_methods")[ADMISSIONS])
		self.assertIn(dashboards.admissions_vs_discharges, frappe.whitelisted)
		with patch(ours, wraps=dashboards.admissions_vs_discharges) as clinic_safe:
			self.clinic_totals(self.f.A)  # through the endpoint a request runs (`source`)
		clinic_safe.assert_called_once()

	def clinic_totals(self, clinic) -> dict:
		with set_user("Administrator"):
			totals = self.totals(self.call(filters=frappe.as_json({"company": clinic.company}), refresh=1))
		self.assertTrue(all(totals.values()), totals)  # each clinic has a record in the period
		return totals

	def test_counts_only_the_callers_clinic(self):
		own, b = self.clinic_totals(self.f.A), self.f.B.company
		self.clinic_totals(self.f.B)
		for filters in ({}, {"company": b}, {"company": b.upper()}, {"company": f"{b} "}):
			with self.subTest(filters=filters), set_user(self.f.A.staff):
				totals = self.totals(self.call(filters=frappe.as_json(filters), refresh=1))
				self.assertEqual(totals, own)

	def test_never_serves_the_shared_cache(self):
		"""Another clinic's result kept under the chart's name is never returned."""
		marker = {"labels": ["kept by another clinic"], "datasets": []}
		frappe.cache.set_value(f"chart-data:{self.CHART}", frappe.as_json(marker))
		try:
			with set_user(self.f.A.staff):
				data = self.call(filters="{}")
		finally:
			frappe.cache.delete_value(f"chart-data:{self.CHART}")
		self.assertNotEqual(data, marker)
		self.assertEqual(self.totals(data), self.clinic_totals(self.f.A))
