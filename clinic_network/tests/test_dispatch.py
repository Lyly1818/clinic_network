"""What a request runs, as Frappe dispatches it (spec 3.4, 3.6): one resolver, `clinic_network.dispatch`,
for the lifecycle gate (suspension), the agent-interface closure and the Flow callback check (tenancy) and
support access's read-only rule.

The checks must look at the function Frappe will call, not at a path segment or a name: on
`/api/v2/method/<doctype>/<method>` Frappe runs `load_doctype_module(doctype).<method>`, and any module
(a DocType's module, an override in `override_whitelisted_methods`, a controller class) may re-export a
Frappe Flow or realtime function under another name. The re-exports below are made by the tests only.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.model.document import get_controller
from frappe.modules.utils import load_doctype_module
from frappe.tests.classes.context_managers import patch_hooks, set_user
from werkzeug.test import EnvironBuilder

from clinic_network import support_access, tenancy
from clinic_network.tests.test_suspension import SuspensionCase, _db_insert

FLOW_RUN = "frappe.flow.api.api.run"
DOCTYPE = "Patient Appointment"  # any DocType with a module of its own


def resolve(path, args, http_method):
	from clinic_network import dispatch  # imported here: this module also runs on code without it

	return dispatch.requested_method(path, args, http_method)


@contextmanager
def reexported(name: str, target: str):
	"""`target` re-exported as `name` from DOCTYPE's module, as an app's `from x import y` would."""
	with patch.object(load_doctype_module(DOCTYPE), name, frappe.get_attr(target), create=True):
		yield f"{load_doctype_module(DOCTYPE).__name__}.{name}"


@contextmanager
def on_controller(name: str, target: str):
	"""`target` as a whitelisted method of DOCTYPE's controller class."""
	with patch.object(get_controller(DOCTYPE), name, staticmethod(frappe.get_attr(target)), create=True):
		yield


@contextmanager
def request(path: str, http: str = "POST", **form):
	"""A stand-in request; `http` is its HTTP method (`method` is a form argument of run_doc_method)."""
	saved = getattr(frappe.local, "request", None), frappe.local.form_dict
	environ = EnvironBuilder(path=path, method=http).get_environ()
	frappe.local.request = frappe._dict(path=path, method=http, host="platform.test", environ=environ)
	frappe.local.form_dict = frappe._dict(form)
	try:
		yield
	finally:
		frappe.local.request, frappe.local.form_dict = saved


class TestResolver(SuspensionCase):
	"""dispatch.requested_method mirrors frappe.app (cmd first) and frappe.api.handle (API_URL_MAP)."""

	def test_v2_doctype_route_names_the_doctype_modules_function(self):
		module = load_doctype_module(DOCTYPE).__name__
		self.assertEqual(
			resolve(f"/api/v2/method/{DOCTYPE}/update_status", {}, "POST"),
			(f"{module}.update_status", None),
		)
		# no such DocType: Frappe can't load a module, so nothing runs
		self.assertEqual(resolve("/api/v2/method/logout/x", {}, "POST"), (None, None))

	def test_cmd_wins_over_the_path(self):
		"""frappe.app runs form_dict.cmd through frappe.handler before it looks at the path
		(pinned by test_suspension.TestDispatchRoutes.test_app_dispatch_is_pinned)."""
		for path in ("/api/method/frappe.realtime.has_permission", f"/api/v2/method/{DOCTYPE}/x", "/app"):
			with self.subTest(path=path):
				self.assertEqual(resolve(path, {"cmd": "frappe.ping"}, "GET"), ("frappe.ping", None))
		# a cmd that isn't text still wins: Frappe fails on it, it never falls back to the path
		self.assertEqual(resolve("/api/method/logout", {"cmd": ["logout"]}, "POST"), (None, None))

	def test_v1_method_route(self):
		for prefix in ("/api", "/api/v1"):
			with self.subTest(prefix=prefix):
				self.assertEqual(resolve(f"{prefix}/method/{FLOW_RUN}/x", {}, "GET"), (FLOW_RUN, None))
		# merge_slashes is off in API_URL_MAP: Frappe answers 404 and runs nothing
		self.assertEqual(resolve("/api//method/logout", {}, "POST"), (None, None))
		self.assertEqual(resolve("/app/logout", {}, "POST"), (None, None))

	def test_document_methods(self):
		for path, args, http in (
			("/api/method/run_doc_method", {"dt": DOCTYPE, "dn": "x", "method": "complete"}, "POST"),
			("/api/method/runserverobj", {"docs": {"doctype": DOCTYPE}, "method": "complete"}, "POST"),
			(
				"/api/v2/method/run_doc_method",
				{"document": {"doctype": DOCTYPE}, "method": "complete"},
				"GET",
			),
			(f"/api/resource/{DOCTYPE}/a/b", {"run_method": "complete"}, "GET"),
			(f"/api/v1/resource/{DOCTYPE}/a/b", {"run_method": "complete"}, "POST"),
			(f"/api/v2/document/{DOCTYPE}/a/b/method/complete/", {}, "POST"),
		):
			with self.subTest(path=path):
				self.assertEqual(resolve(path, args, http)[1], f"{DOCTYPE}.complete")
		# a PUT to a name ending in /method/<x> updates the record: it runs no document method
		self.assertEqual(
			resolve(f"/api/v2/document/{DOCTYPE}/a/method/complete", {}, "PUT"),
			(None, None),
		)

	def test_called_function_follows_overrides(self):
		from clinic_network import dispatch

		with patch_hooks({"override_whitelisted_methods": {"frappe.auth.get_logged_user": [FLOW_RUN]}}):
			self.assertIs(dispatch.called_function("frappe.auth.get_logged_user"), frappe.get_attr(FLOW_RUN))
		self.assertIsNone(dispatch.called_function("no.such.module.fn"))


class TestAgentClosureSeesTheCalledFunction(SuspensionCase):
	"""tenancy.is_agent_interface_request: a Flow function is closed whatever name reaches it."""

	def closed(self, path, http="POST", **form) -> bool:
		with request(path, http, **form):
			return tenancy.is_agent_interface_request()

	def test_v2_doctype_route_to_a_reexported_flow_function(self):
		with reexported("synthetic_run", FLOW_RUN):
			self.assertTrue(self.closed(f"/api/v2/method/{DOCTYPE}/synthetic_run"))
		self.assertFalse(self.closed(f"/api/v2/method/{DOCTYPE}/update_status"))

	def test_v1_route_and_cmd_to_a_reexported_flow_function(self):
		with reexported("synthetic_run", FLOW_RUN) as name:
			self.assertTrue(self.closed(f"/api/method/{name}"))
			self.assertTrue(self.closed("/api/method/frappe.auth.get_logged_user", cmd=name))

	def test_an_override_to_a_flow_function(self):
		with patch_hooks({"override_whitelisted_methods": {"frappe.auth.get_logged_user": [FLOW_RUN]}}):
			self.assertTrue(self.closed("/api/method/frappe.auth.get_logged_user"))

	def test_run_doc_method_to_a_flow_function_on_a_controller(self):
		with on_controller("synthetic_run", FLOW_RUN):
			for path, form in (
				("/api/method/run_doc_method", {"dt": DOCTYPE, "dn": "x", "method": "synthetic_run"}),
				(
					"/api/v2/method/run_doc_method",
					{"document": {"doctype": DOCTYPE}, "method": "synthetic_run"},
				),
				(f"/api/v2/document/{DOCTYPE}/x/method/synthetic_run", {}),
				(f"/api/resource/{DOCTYPE}/x", {"run_method": "synthetic_run"}),
			):
				with self.subTest(path=path):
					self.assertTrue(self.closed(path, **form))
		self.assertFalse(
			self.closed("/api/method/run_doc_method", dt=DOCTYPE, dn="x", method="synthetic_run")
		)


class TestFlowCallbackSeesTheCalledFunction(SuspensionCase):
	"""tenancy.check_agent_callback: the Guest callback is checked on every route that reaches it."""

	def setUp(self):
		super().setUp()
		self.member_session = _db_insert(
			{
				"doctype": "Flow Session",
				"name": f"synthetic-s-{frappe.generate_hash(length=6)}",
				"owner": self.s.staff,
			}
		)

	def callback(self, path, **form) -> str:
		try:
			with set_user("Guest"):  # set_user clears form_dict: the request is set after it
				with request(path, "POST", callback_type="tool", session_id=self.member_session, **form):
					tenancy.check_request()
			return "ok"
		except frappe.PermissionError:
			return "refused"

	def test_callback_reexported_from_a_doctype_module(self):
		with reexported("synthetic_callback", tenancy.FLOW_CALLBACK) as name:
			self.assertEqual(self.callback(f"/api/v2/method/{DOCTYPE}/synthetic_callback"), "refused")
			self.assertEqual(self.callback(f"/api/method/{name}"), "refused")
			self.assertEqual(self.callback("/api/method/frappe.ping", cmd=name), "refused")

	def test_callback_by_cmd(self):
		self.assertEqual(self.callback("/api/method/frappe.ping", cmd=tenancy.FLOW_CALLBACK), "refused")


class TestSupportAccessWritesOnlyWhatFrappeRuns(SuspensionCase):
	"""support_access.log_request: MAY_WRITE and the realtime refusal use the same resolver."""

	def read_only(self, path, http="POST", **form) -> bool:
		begin = MagicMock()
		with (
			patch.object(support_access, "active_grant", return_value="synthetic-grant"),
			patch.object(support_access, "_queue_audit"),
			patch.object(support_access, "_records", return_value=([], None)),
			patch.object(support_access, "_begin_read_only", begin),
			patch.object(tenancy, "request_clinic", return_value=self.f.A.company),
			set_user(self.f.platform),
			request(path, http, **form),
		):
			support_access.log_request()
		return begin.called

	def test_may_write_only_what_frappe_runs(self):
		for path, http, form in (
			("/api/method/logout", "POST", {}),
			("/api/v2/method/logout", "POST", {}),
			("/api/method/frappe.auth.get_logged_user", "POST", {"cmd": "logout"}),
			(f"/api/method/{support_access.__name__}.revoke", "POST", {}),
		):
			with self.subTest(path=path, form=form):
				self.assertFalse(self.read_only(path, http, **form))
		for path, http, form in (
			("/api/v2/method/logout/anything", "POST", {}),  # a DocType's module function, not logout
			("/api/method/logout", "POST", {"cmd": "frappe.client.set_value"}),  # cmd wins
			("/api/method/frappe.client.set_value", "POST", {}),
		):
			with self.subTest(path=path, form=form):
				self.assertTrue(self.read_only(path, http, **form))

	def test_an_overridden_logout_is_read_only(self):
		hooks = {"override_whitelisted_methods": {"frappe.handler.logout": ["frappe.client.set_value"]}}
		with patch_hooks(hooks):
			self.assertTrue(self.read_only("/api/method/frappe.handler.logout"))

	def test_realtime_is_refused_whatever_name_reaches_it(self):
		with reexported("synthetic_realtime", "frappe.realtime.has_permission"):
			with self.assertRaisesRegex(frappe.PermissionError, "Realtime updates"):
				self.read_only(f"/api/v2/method/{DOCTYPE}/synthetic_realtime")
