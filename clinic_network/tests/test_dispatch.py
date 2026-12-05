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
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import patch_hooks, set_user
from frappe.tests.test_api import FrappeAPITestCase
from werkzeug.test import EnvironBuilder

from clinic_network import dispatch, support_access, suspension, tenancy
from clinic_network.tests.test_suspension import SuspensionCase, _db_insert

FLOW_RUN = "frappe.flow.api.api.run"
DOCTYPE = "Patient Appointment"  # any DocType with a module of its own


def resolve(path, args, http_method):
	return dispatch.requested_method(path, args, http_method)


@contextmanager
def endpoint_swapped(rule: str):
	"""An upgrade that keeps `rule` but gives it another endpoint function (a wrapper without
	functools.wraps, say): the resolver no longer recognises the route."""
	from frappe.api import API_URL_MAP

	(target,) = [r for r in API_URL_MAP.iter_rules() if r.rule == rule]
	original = target.endpoint

	def monitored(**kwargs):  # what a wrapper looks like to the resolver
		return original(**kwargs)

	# the map indexes rules by endpoint (for redirects); a real upgrade builds that index itself
	with (
		patch.object(target, "endpoint", monitored),
		patch.dict(API_URL_MAP._rules_by_endpoint, {monitored: [target]}),
	):
		yield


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


class TestResolver(IntegrationTestCase):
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

	def test_v2_has_no_shorthand_names(self):
		"""v2 looks a name up with frappe.get_attr only: GET /api/v2/method/logout (the static logout
		route takes POST only) falls to /method/<method> and runs nothing."""
		self.assertEqual(resolve("/api/v2/method/logout", {}, "GET"), (None, None))
		self.assertEqual(resolve("/api/v2/method/logout", {}, "POST"), ("logout", None))
		self.assertEqual(resolve("/api/method/logout", {}, "GET"), ("logout", None))  # v1: frappe.handler

	def test_v2_run_doc_method_reads_only_document(self):
		"""frappe.api.v2.run_doc_method takes the record from `document`; get_newargs drops dt and docs.
		frappe.handler.run_doc_method (v1, cmd) takes `dt`, else `docs`, and ignores `document`."""
		spoof = {"dt": "ToDo", "docs": {"doctype": "ToDo"}, "document": {"doctype": DOCTYPE}, "method": "m"}
		self.assertEqual(resolve("/api/v2/method/run_doc_method", spoof, "GET")[1], f"{DOCTYPE}.m")
		self.assertEqual(resolve("/api/method/run_doc_method", spoof, "GET")[1], "ToDo.m")
		self.assertEqual(resolve("/app", {**spoof, "cmd": "run_doc_method"}, "GET")[1], "ToDo.m")
		v1_document_only = {"document": {"doctype": DOCTYPE}, "method": "m"}
		self.assertEqual(
			resolve("/api/method/run_doc_method", v1_document_only, "GET"), ("run_doc_method", None)
		)

	def test_every_api_route_is_classified(self):
		"""dispatch.ENDPOINTS knows every route of Frappe's URL map by rule and endpoint, and nothing
		else: a new route, or a known route with another endpoint, resolves to UNRESOLVED."""
		from frappe.api import API_URL_MAP

		routes = {(r.rule, dispatch.qualified_name(r.endpoint)) for r in API_URL_MAP.iter_rules()}
		self.assertEqual(routes, set(dispatch.ENDPOINTS))

	def test_a_swapped_endpoint_is_unresolved(self):
		with endpoint_swapped("/api/v2/method/<method>"):
			self.assertEqual(resolve(f"/api/v2/method/{FLOW_RUN}", {}, "POST"), (dispatch.UNRESOLVED, None))
		self.assertEqual(resolve(f"/api/v2/method/{FLOW_RUN}", {}, "POST"), (FLOW_RUN, None))

	def test_failed_lookups_leave_no_message(self):
		"""frappe.throw logs before it raises: a failed lookup must not reach the response."""
		frappe.local.message_log = []
		self.assertEqual(resolve("/api/v2/method/No Such DocType/x", {}, "POST"), (None, None))
		self.assertIsNone(dispatch.called_function("acme.stats"))  # no app "acme"
		self.assertIsNone(dispatch.called_function("frappe.no_such_module.fn"))
		self.assertIsNone(dispatch.doc_method_function("No Such DocType.m"))
		self.assertEqual(frappe.local.message_log, [])

	def test_an_api_server_script_has_no_function(self):
		"""Frappe runs an API Server Script before it looks a name up: there is no function to see."""
		scripts = {"_api": {"frappe.client.get": "Synthetic Script"}}
		target = "frappe.core.doctype.server_script.server_script_utils.get_server_script_map"
		with patch(target, return_value=scripts):
			self.assertIsNone(dispatch.called_function("frappe.client.get"))
		self.assertIsNotNone(dispatch.called_function("frappe.client.get"))

	def test_resolved_once_per_request(self):
		with patch.object(dispatch, "resolve", wraps=dispatch.resolve) as resolved:
			with request(f"/api/method/{FLOW_RUN}"):
				first = dispatch.resolve_request()
				self.assertEqual(dispatch.resolve_request(), first)
				self.assertEqual(resolved.call_count, 1)
				frappe.local.form_dict.cmd = "frappe.ping"  # a hook changed an argument it reads
				self.assertEqual(dispatch.resolve_request()[0], "frappe.ping")
				self.assertEqual(resolved.call_count, 2)

	def test_called_function_follows_overrides(self):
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
				(  # v2 ignores dt: a spoofed dt must not hide the record Frappe runs the method on
					"/api/v2/method/run_doc_method",
					{"dt": "Patient", "document": {"doctype": DOCTYPE}, "method": "synthetic_run"},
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

	def test_an_unresolved_route_checks_the_session(self):
		with endpoint_swapped("/api/method/<path:method>"):
			self.assertEqual(self.callback("/api/method/frappe.ping"), "refused")
		self.assertEqual(self.callback("/api/method/frappe.ping"), "ok")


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

	def test_a_logout_frappe_cannot_run_is_read_only(self):
		self.assertTrue(self.read_only("/api/v2/method/logout", "GET"))  # v2 has no shorthand names

	def test_an_unresolved_route_is_refused(self):
		with endpoint_swapped("/api/v2/method/<method>"):
			with self.assertRaisesRegex(frappe.PermissionError, "isn't available under support access"):
				self.read_only("/api/v2/method/frappe.utils.print_format.download_pdf", "GET")

	def test_an_overridden_logout_is_read_only(self):
		hooks = {"override_whitelisted_methods": {"frappe.handler.logout": ["frappe.client.set_value"]}}
		with patch_hooks(hooks):
			self.assertTrue(self.read_only("/api/method/frappe.handler.logout"))

	def test_realtime_is_refused_whatever_name_reaches_it(self):
		with reexported("synthetic_realtime", "frappe.realtime.has_permission"):
			with self.assertRaisesRegex(frappe.PermissionError, "Realtime updates"):
				self.read_only(f"/api/v2/method/{DOCTYPE}/synthetic_realtime")


class TestAnUnresolvedRouteFailsClosed(SuspensionCase):
	"""A Frappe upgrade that keeps a route but changes its endpoint: the checks refuse the route."""

	def test_agent_closure(self):
		with endpoint_swapped("/api/v2/method/<method>"):
			with request(f"/api/v2/method/{FLOW_RUN}"):
				self.assertTrue(tenancy.is_agent_interface_request())
			with request("/api/v2/method/frappe.auth.get_logged_user"):
				self.assertTrue(tenancy.is_agent_interface_request())

	def test_suspension_gate(self):
		writer = "healthcare.healthcare.doctype.lab_test.lab_test.update_status"
		self.assertIn("write", suspension.request_needs(f"/api/v2/method/{writer}", http_method="POST"))
		with endpoint_swapped("/api/v2/method/<method>"):
			needs = suspension.request_needs("/api/v2/method/frappe.auth.get_logged_user", http_method="POST")
		self.assertEqual(set(needs), {"sign_in", "read", "write", "export"})


class TestRoutesThatRunNothing(FrappeAPITestCase):
	"""Routes the old path parser refused that the checks now let through: Frappe runs nothing on
	them (it answers with an error), so there is nothing to refuse. Asked as Administrator, whom no
	clinic check restricts, so the status is Frappe's own."""

	ROUTES = (
		("post", "/api/v2/method/frappe.flow.api.api.run/x"),  # v2 doctype route: no such DocType
		("post", "/api/v2/method/frappe.flow.daemon.callback.callback/x"),
		("post", "/api/method/Flow Session/x"),  # v1 runs the first segment: no function "Flow Session"
		("get", "/api/v2/method/logout"),  # /method/<method>: frappe.get_attr("logout") fails
	)

	def test_frappe_runs_nothing_and_the_checks_see_nothing(self):
		for http, path in self.ROUTES:
			with self.subTest(path=path):
				method, doc_method, functions = dispatch.resolve(path, {}, http.upper())
				self.assertEqual((doc_method, functions), (None, []))
				self.assertNotEqual(method, dispatch.UNRESOLVED)
				with request(path, http.upper()):
					self.assertFalse(tenancy.is_agent_interface_request())
				send = self.get if http == "get" else self.post
				response = send(path, {"sid": self.sid}, headers={"Accept": "application/json"})
				self.assertGreaterEqual(response.status_code, 400, (path, response.data))


class TestIndirectDispatchers(IntegrationTestCase):
	"""A3b review H1: upload_file and the mapper call the whitelisted function named in `method`; the
	link search, the one in `query`. The checks see that function too, so the Flow closure holds."""

	def test_the_named_function_is_resolved(self):
		for path, form in (
			("/api/method/upload_file", {"method": FLOW_RUN}),
			("/api/v2/method/upload_file", {"method": FLOW_RUN}),
			("/api/method/frappe.model.mapper.make_mapped_doc", {"method": FLOW_RUN}),
			("/api/method/frappe.model.mapper.map_docs", {"method": FLOW_RUN}),
			("/api/method/frappe.desk.search.search_link", {"query": FLOW_RUN}),
		):
			with self.subTest(path=path), request(path, **form):
				_method, _doc_method, functions = dispatch.resolve_request()
				self.assertIn(FLOW_RUN, [dispatch.qualified_name(fn) for fn in functions])
				self.assertTrue(tenancy.is_agent_interface_request())

	def test_other_arguments_are_left_alone(self):
		with request("/api/method/frappe.client.get_list", method=FLOW_RUN):
			self.assertEqual(
				[dispatch.qualified_name(fn) for fn in dispatch.resolve_request()[2]],
				["frappe.client.get_list"],
			)
