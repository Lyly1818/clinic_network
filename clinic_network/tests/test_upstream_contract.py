"""Upstream contract (spec section 11): fails when a Marley/ERPNext DocType or field that
clinic_network relies on is renamed, removed or changes type.

Facts checked against Marley v16.9.0 and Frappe v16.61.0 (the dock mount). When one of these fails
after an upstream update, read the upstream change before editing the expectation here.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

# DocType -> {fieldname: (fieldtype, options)}
STANDARD_FIELDS = {
	"Patient Appointment": {
		"company": ("Link", "Company"),
		"patient": ("Link", "Patient"),
		"practitioner": ("Link", "Healthcare Practitioner"),
	},
	"Patient Encounter": {
		"company": ("Link", "Company"),
		"patient": ("Link", "Patient"),
		"practitioner": ("Link", "Healthcare Practitioner"),
	},
	"Healthcare Service Unit": {
		"company": ("Link", "Company"),
		"is_group": ("Check", None),
	},
	"Vital Signs": {"company": ("Link", "Company")},
	"Lab Test": {"company": ("Link", "Company")},
	"Clinical Procedure": {"company": ("Link", "Company")},
	# The portal login of a Patient is user_id (spec 10.4 calls it portal_user; it isn't).
	"Patient": {"user_id": ("Read Only", "User"), "customer": ("Link", "Customer")},
	"Healthcare Practitioner": {"user_id": ("Link", "User")},
}

# Marley DocTypes with no company of their own; clinic_network adds one as a Custom Field
# (spec 3.3). If Marley adds a standard company field, a patch must move the data (spec 11).
NO_STANDARD_COMPANY = ["Patient", "Healthcare Practitioner"]

GLOBAL_REFERENCE = ["Medical Department", "Healthcare Service Unit Type"]


class TestUpstreamContract(IntegrationTestCase):
	def test_doctypes_exist(self):
		for doctype in [*STANDARD_FIELDS, *GLOBAL_REFERENCE, "Company"]:
			with self.subTest(doctype=doctype):
				self.assertTrue(frappe.db.exists("DocType", doctype), f"{doctype} is missing upstream")

	def test_standard_fields(self):
		for doctype, fields in STANDARD_FIELDS.items():
			meta = frappe.get_meta(doctype)
			for fieldname, (fieldtype, options) in fields.items():
				with self.subTest(doctype=doctype, field=fieldname):
					df = meta.get_field(fieldname)
					self.assertIsNotNone(df, f"{doctype}.{fieldname} is missing")
					self.assertFalse(
						df.get("is_custom_field"), f"{doctype}.{fieldname} is no longer standard"
					)
					self.assertEqual(df.fieldtype, fieldtype)
					self.assertEqual(df.options or None, options)

	def test_no_standard_company_field(self):
		for doctype in NO_STANDARD_COMPANY:
			with self.subTest(doctype=doctype):
				df = frappe.get_meta(doctype).get_field("company")
				self.assertTrue(
					df is None or df.get("is_custom_field"),
					f"Marley now ships {doctype}.company; replace the custom field with a patch (spec 11)",
				)


class TestWave1UpstreamBehaviour(IntegrationTestCase):
	"""Framework behaviour the isolation layer relies on (research R1, R4, R5)."""

	def test_every_report_entry_point_checks_report_is_permitted(self):
		import inspect

		from frappe.desk import query_report

		self.assertIn("is_permitted()", inspect.getsource(query_report.get_report_doc))

	def test_doctype_class_extensions_are_applied(self):
		from clinic_network.reports import ClinicReportMixin
		from clinic_network.scope import ClinicFileMixin

		self.assertIsInstance(frappe.new_doc("Report"), ClinicReportMixin)
		self.assertIsInstance(frappe.new_doc("File"), ClinicFileMixin)

	def test_wildcard_permission_hooks_are_merged(self):
		import inspect

		from frappe.model.db_query import DatabaseQuery
		from frappe.permissions import has_controller_permissions

		self.assertIn('hooks.get("*"', inspect.getsource(DatabaseQuery.get_permission_query_conditions))
		self.assertIn('hooks.get("*"', inspect.getsource(has_controller_permissions))

	def test_on_login_runs_before_the_session_is_created(self):
		import inspect

		from frappe.auth import LoginManager

		source = inspect.getsource(LoginManager.post_login)
		self.assertLess(source.index('run_trigger("on_login")'), source.index("make_session"))

	def test_upstream_search_queries_on_clinic_doctypes_are_wrapped(self):
		from clinic_network import scope
		from clinic_network.search import WRAPPED

		for doctype, queries in (frappe.get_hooks("standard_queries") or {}).items():
			if scope.scope_of(doctype) != scope.DIRECT:
				continue
			with self.subTest(doctype=doctype):
				self.assertIn(doctype, WRAPPED)
				self.assertEqual(queries[-1], "clinic_network.search.same_clinic_search")

	def test_every_upstream_chart_source_is_wrapped(self):
		"""Each whitelisted Dashboard Chart Source of frappe, erpnext and healthcare runs through
		clinic_network (wave 2 isolation review H1; specs/026-chart-source-isolation): upstream's
		`cache_source` shares one result per chart name across clinics, and some count without
		permissions."""
		import importlib
		import inspect
		import os

		found = []
		for app in ("frappe", "erpnext", "healthcare"):
			for module in frappe.get_module_list(app):
				package = f"{app}.{frappe.scrub(module)}.dashboard_chart_source"
				folder = os.path.join(
					frappe.get_app_path(app, frappe.scrub(module)), "dashboard_chart_source"
				)
				if not os.path.isdir(folder):
					continue
				for source in sorted(os.listdir(folder)):
					if not os.path.isfile(os.path.join(folder, source, f"{source}.py")):
						continue
					mod = importlib.import_module(f"{package}.{source}.{source}")
					for name, fn in inspect.getmembers(mod, inspect.isfunction):
						if fn in frappe.whitelisted and fn.__module__ == mod.__name__:
							found.append(f"{mod.__name__}.{name}")
		self.assertTrue(found, "no upstream chart sources found: has the layout changed?")
		# What a request runs is the last override listed. An app installed after clinic_network may
		# override a source too; it must call through to ours (specs/052-override-chain-rest).
		overrides = frappe.get_hooks("override_whitelisted_methods")
		for path in found:
			with self.subTest(source=path):
				ours = [o for o in overrides.get(path, []) if o.startswith("clinic_network.")]
				self.assertEqual(len(ours), 1, f"{path} is whitelisted and not wrapped")
				# No arguments on purpose: ours is a mock here, and a later app's override passes what
				# it gets on. One that skips ours runs upstream's source, which fails without them.
				with patch(ours[0]) as clinic_safe:
					frappe.get_attr(frappe.override_whitelisted_method(path))()
				clinic_safe.assert_called_once()

	def test_marley_ships_the_dock_clinic_network_mounts_on(self):
		"""A Marley bump that drops its dock leaves clinic_network with no desk entry point: a mount
		takes effect only on a host that ships a dock (`frappe.desk.doctype.dock.dock.mounted_apps`),
		and this app has no apps-screen tile of its own."""
		from frappe.desk.doctype.dock.dock import get_app_dock

		self.assertTrue(
			frappe.db.exists("Dock", {"app": "healthcare", "standard": 1, "user": ""}),
			"Marley (healthcare) no longer ships a dock",
		)
		self.assertTrue(get_app_dock("healthcare"), "Marley's dock has no entries")

	def test_clinic_network_is_mounted_on_marleys_dock(self):
		from frappe.desk.doctype.dock.dock import docked_apps, drop_dock_caches, mounted_apps

		drop_dock_caches(None)
		self.assertEqual(mounted_apps().get("clinic_network"), "healthcare")
		self.assertNotIn("clinic_network", docked_apps(), "mounted apps get no rail of their own")
