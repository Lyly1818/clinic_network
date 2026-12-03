"""Dashboard chart sources stay inside each clinic (wave 2 isolation review H1 and M7;
specs/026-chart-source-isolation).

A chart of type Custom calls its Dashboard Chart Source's whitelisted `get` directly. Marley's
`department_wise_patient_appointments` counted with `frappe.db.count` (no permissions): a clinic
member got every clinic's counts, and a `patient_name` filter confirmed another clinic's patient.
`insurance_claim_status` and `service_unit_type_wise_admission_status` queried filtered only by a
caller-supplied `company`. Every source read a site-wide cache key named after the chart.
"""

import inspect

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user

from clinic_network import dashboards, tenancy
from clinic_network.tests.fixtures import STAFF_ROLES, make_two_clinics, make_user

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


class TestReviewFindings(IntegrationTestCase):
	"""PR #46 review M1, L1, L2."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		for name in SOURCES:
			saved_chart(name)
		cls.manager = make_user(
			f"cn-chart-sm-{frappe.generate_hash(length=6)}@example.test", ["System Manager"]
		)

	def test_m1_an_unrestricted_user_gets_upstreams_answer(self):
		"""A System Manager without a healthcare role gets exactly upstream's answer: the admissions
		chart (upstream counts without permissions), and upstream's refusal for the department
		chart (upstream lists Medical Departments with permissions)."""
		for name in ("department_wise_patient_appointments", "service_unit_type_wise_admission_status"):
			with self.subTest(source=name), set_user(self.manager):
				self.assertEqual(tenancy.access()[0], tenancy.ALL)
				self.assertEqual(self._result_of(count, name), self._result_of(self._upstream, name))
		with set_user(self.manager):
			self.assertIsInstance(
				self._result_of(count, "service_unit_type_wise_admission_status"), dict
			)  # not refused, as it was before the fix

	@staticmethod
	def _upstream(name: str, filters: dict):
		fn = inspect.unwrap(frappe.get_attr(MARLEY.format(name)))
		return fn(chart_name=chart_name(name), filters=frappe.as_json(filters))

	@staticmethod
	def _result_of(fn, name: str):
		try:
			return fn(name, {})
		except frappe.PermissionError as e:
			return type(e)

	def test_l1_list_filters_count_the_members_clinic(self):
		with set_user(self.f.A.staff):
			for filters in ('[["docstatus", "=", 1]]', [["company", "=", self.f.B.company]], {}, None):
				with self.subTest(filters=filters):
					self.assertEqual(dashboards.source_company(filters), self.f.A.company)

	def test_l2_empty_filters_fall_back_to_the_charts_saved_filters(self):
		chart = f"CN Chart Saved Filters {frappe.generate_hash(length=6)} (Test)"
		frappe.get_doc(
			{
				"doctype": "Dashboard Chart",
				"chart_name": chart,
				"chart_type": "Custom",
				"source": "Account Balance Timeline",
				"type": "Line",
				"is_public": 1,
				"filters_json": frappe.as_json({"account": "Cash - X", "company": self.f.B.company}),
			}
		).insert()
		for sent in (None, "", "{}", {}):
			with self.subTest(sent=sent), set_user(self.f.A.staff):
				self.assertEqual(
					dashboards.caller_filters(sent, chart),
					{"account": "Cash - X", "company": self.f.A.company},
				)
		with set_user(self.f.A.staff):
			self.assertEqual(
				dashboards.caller_filters({"account": "Bank - A"}, chart),
				{"account": "Bank - A", "company": self.f.A.company},
			)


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
