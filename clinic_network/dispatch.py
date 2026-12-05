"""What a request runs, resolved the way Frappe dispatches it (spec 3.4, 3.6).

frappe.app runs `form_dict.cmd` through frappe.handler before it looks at the path; otherwise an
/api/ path is matched against frappe.api.API_URL_MAP, as frappe.api.handle does. This is the one
resolver for every check that depends on the answer: the lifecycle gate (suspension), the agent
interface closure and Flow callback check (tenancy), and support access's read-only rule.

Every API route is classified in ENDPOINTS by its rule and the endpoint function's qualified name.
A matched route that isn't there (a new upstream route, or a known route whose endpoint changed)
resolves to UNRESOLVED, which every check treats as "may run anything": refuse. The routes and
their endpoints are pinned by test_suspension.TestDispatchRoutes, so such a change also fails CI.

A name is not enough for a check that refuses something: any module may re-export a function under
another name (a DocType's module that `/api/v2/method/<doctype>/<method>` loads, an override in
`override_whitelisted_methods`, a controller class). `called_function` and `doc_method_function`
return the function Frappe will call, and `defined_in` says where it was written. That check is
defence in depth: the name check stays primary. It can't see a wrapper that drops `functools.wraps`,
a `functools.partial`, or a forwarding function written in another module.
"""

import frappe
from werkzeug.exceptions import HTTPException

# A matched API route the resolver doesn't know: it may run anything, so every check refuses it.
UNRESOLVED = "<unresolved API endpoint>"

# Whitelisted dispatchers that run a document method named in the request (frappe.handler; v2's
# /method/run_doc_method route resolves to "run_doc_method").
RUN_DOC_METHOD = frozenset(
	{"run_doc_method", "runserverobj", "frappe.handler.run_doc_method", "frappe.handler.runserverobj"}
)

# Whitelisted functions that call another whitelisted function named in one of their arguments
# (A3b review H1): frappe.handler.upload_file (`method`, looked up without
# override_whitelisted_methods), the mapper (`method`, with it) and the link search (`query`). The
# checks must see the function they go on to call, not only the dispatcher.
INDIRECT = {
	"frappe.handler.upload_file": "method",
	"frappe.model.mapper.make_mapped_doc": "method",
	"frappe.model.mapper.map_docs": "method",
	"frappe.desk.search.search_link": "query",
	"frappe.desk.search.search_widget": "query",
}

# How each API route chooses what it runs.
RPC_V1 = "v1 /method/<path:method>"  # frappe.handler with the first path segment
RPC_V2 = "v2 /method/[<doctype>/]<method>"  # frappe.get_attr, or the DocType module's function
DOC_V1 = "v1 /resource/<doctype>/<name> with run_method"
DOC_V2 = "v2 /document/<doctype>/<name>/method/<method>"
RUN_DOC_V2 = "v2 /method/run_doc_method"  # frappe.api.v2.run_doc_method: reads only `document`
NAMED = "a fixed route: its last segment names it"  # login, logout, ping, upload_file
NOTHING = "runs no method named in the request"  # CRUD, discovery, meta, count; MCP (see below)

_V1 = ("/api", "/api/v1")
_V1_RESOURCE = "/resource/<doctype>/<path:name>/"
ENDPOINTS = {
	**{(f"{p}/method/<path:method>", "frappe.api.v1.handle_rpc_call"): RPC_V1 for p in _V1},
	**{(f"{p}{_V1_RESOURCE}", "frappe.api.v1.read_doc"): DOC_V1 for p in _V1},
	**{(f"{p}{_V1_RESOURCE}", "frappe.api.v1.execute_doc_method"): DOC_V1 for p in _V1},
	**{
		(f"{p}/resource/<doctype>", f"frappe.api.v1.{f}"): NOTHING
		for p in _V1
		for f in ("document_list", "create_doc")
	},
	**{
		(f"{p}{_V1_RESOURCE}", f"frappe.api.v1.{f}"): NOTHING
		for p in _V1
		for f in ("update_doc", "delete_doc")
	},
	# MCP dispatches the tools named in its body; tenancy.AGENT_PATHS closes the route by its path
	("/api/v2/mcp", "frappe.mcp.handle"): NOTHING,
	("/api/v2/discovery", "frappe.api.discovery.root"): NOTHING,
	("/api/v2/discovery/search", "frappe.api.v2.<lambda>"): NOTHING,
	("/api/v2/discovery/method", "frappe.api.discovery.methods"): NOTHING,
	("/api/v2/discovery/method/<method>", "frappe.api.discovery.method"): NOTHING,
	("/api/v2/discovery/doctype/<doctype>", "frappe.api.discovery.doctype_methods"): NOTHING,
	("/api/v2/discovery/doctype/<doctype>/method/<method>", "frappe.api.discovery.doctype_method"): NOTHING,
	("/api/v2/method/login", "frappe.api.v2.login"): NAMED,
	("/api/v2/method/logout", "frappe.api.v2.logout"): NAMED,
	("/api/v2/method/ping", "frappe.ping"): NAMED,
	("/api/v2/method/upload_file", "frappe.handler.upload_file"): NAMED,
	("/api/v2/method/<doctype>/<method>", "frappe.api.v2.handle_rpc_call"): RPC_V2,
	("/api/v2/method/<method>", "frappe.api.v2.handle_rpc_call"): RPC_V2,
	("/api/v2/method/run_doc_method", "frappe.api.v2.<lambda>"): RUN_DOC_V2,
	("/api/v2/document/<doctype>", "frappe.api.v2.document_list"): NOTHING,
	("/api/v2/document/<doctype>", "frappe.api.v2.create_doc"): NOTHING,
	("/api/v2/document/<doctype>/<path:name>/", "frappe.api.v2.read_doc"): NOTHING,
	("/api/v2/document/<doctype>/<path:name>/copy", "frappe.api.v2.copy_doc"): NOTHING,
	("/api/v2/document/<doctype>/<path:name>/", "frappe.api.v2.update_doc"): NOTHING,
	("/api/v2/document/<doctype>/<path:name>/", "frappe.api.v2.delete_doc"): NOTHING,
	("/api/v2/document/<doctype>/<path:name>/method/<method>/", "frappe.api.v2.execute_doc_method"): DOC_V2,
	("/api/v2/doctype/<doctype>/meta", "frappe.api.v2.get_meta"): NOTHING,
	("/api/v2/doctype/<doctype>/count", "frappe.api.v2.count"): NOTHING,
}
# The request arguments the resolver reads (with the path and HTTP method): resolve_request's key.
_INPUTS = ("cmd", "dt", "docs", "document", "method", "run_method", "query")


def requested_method(path: str, args: dict | None = None, http_method: str | None = "GET"):
	"""(dotted method, "DocType.method") the request runs; either may be None, and the method is
	UNRESOLVED for a route ENDPOINTS doesn't know. The dotted method is the name Frappe looks up
	before `override_whitelisted_methods` (see called_function)."""
	args = args or {}
	cmd = args.get("cmd")
	if cmd:  # frappe.app: a cmd wins over the path, on every path (frappe.handler, as v1)
		return _with_doc_method(cmd, args) if isinstance(cmd, str) else (None, None)
	if not path.startswith("/api/"):
		return None, None
	from frappe.api import API_URL_MAP

	try:
		rule, arguments = API_URL_MAP.bind("localhost").match(
			path, method=(http_method or "GET").upper(), return_rule=True
		)
	except HTTPException:  # frappe.api.handle answers 404 (or 405, or a redirect): nothing runs
		return None, None
	kind = ENDPOINTS.get((rule.rule, qualified_name(rule.endpoint)))
	method, doctype = arguments.get("method"), arguments.get("doctype")
	if kind == RPC_V1:
		return _with_doc_method(method.split("/")[0], args)  # v1 keeps the first segment only
	if kind == RPC_V2:
		if doctype:  # a function of the DocType's module
			module = _doctype_module(doctype)
			return (f"{module}.{method}" if module else None), None
		# v2 looks the name up with frappe.get_attr only: a shorthand ("logout") runs nothing
		target = frappe.override_whitelisted_method(method)
		return (method, None) if "." in target or _server_script(target) else (None, None)
	if kind == DOC_V1:  # v1 runs `run_method` (GET or POST)
		run = args.get("run_method")
		return None, (f"{doctype}.{run}" if isinstance(run, str) and run else None)
	if kind == DOC_V2:
		return None, f"{doctype}.{method}"
	if kind == RUN_DOC_V2:
		return _with_doc_method("run_doc_method", args, v2=True)
	if kind == NAMED:
		return rule.rule.rsplit("/", 1)[-1], None
	if kind == NOTHING:
		return None, None
	return UNRESOLVED, None


def resolve(path: str, args: dict | None = None, http_method: str | None = "GET"):
	"""(dotted method, "DocType.method", the functions Frappe will call) for a request. A dispatcher
	that calls a whitelisted function named in its arguments (INDIRECT) adds that function."""
	method, doc_method = requested_method(path, args, http_method)
	functions = [called_function(method), doc_method_function(doc_method)]
	functions = [fn for fn in functions if fn is not None]
	return method, doc_method, functions + indirect_functions(method, functions, args or {})


def indirect_functions(method: str | None, functions: list, args: dict) -> list:
	"""The functions an INDIRECT dispatcher goes on to call, the dispatcher known by the name the
	request calls or by the function Frappe will call (clinic_network wraps the link search): the
	one its argument names, with and without override_whitelisted_methods (upload_file looks it up
	without, the mapper with), so a check sees both."""
	found = []
	dispatchers = {method, *(qualified_name(fn) for fn in functions)}
	for argument in {INDIRECT[d] for d in dispatchers if d in INDIRECT}:
		name = args.get(argument)
		if isinstance(name, str) and name:
			found += [f for f in (called_function(name, override=False), called_function(name)) if f]
	return found


def resolve_request():
	"""resolve() for the current request, worked out once per request. The arguments it reads are
	part of the key, as a hook may change form_dict between two checks."""
	request, args = frappe.local.request, frappe.local.form_dict
	key = repr([request.path, request.method, *(args.get(k) for k in _INPUTS)])
	cached = getattr(request, "_clinic_dispatch", None)
	if cached and cached[0] == key:
		return cached[1]
	result = resolve(request.path, args, request.method)
	request._clinic_dispatch = (key, result)
	return result


def runs_from(method: str | None, functions: list, packages: tuple[str, ...]) -> bool:
	"""Whether a request runs code of `packages`: by the name it calls, or where the function Frappe
	will call was written (a check that refuses a function must not trust the name alone). An
	UNRESOLVED request may run anything."""
	if method == UNRESOLVED:
		return True
	return _in(method, packages) or any(defined_in(fn, packages) for fn in functions)


def _with_doc_method(method: str, args: dict, v2: bool = False) -> tuple[str, str | None]:
	"""The document method a dispatcher runs: frappe.handler.run_doc_method (v1, cmd) takes the record
	from `dt` (and `dn`), else `docs`; v2's run_doc_method only from `document`."""
	if method not in RUN_DOC_METHOD:
		return method, None
	if v2:
		doctype = _json(args.get("document")).get("doctype")
	else:
		doctype = args.get("dt") or _json(args.get("docs")).get("doctype")
	doc_method = args.get("method")
	if isinstance(doctype, str) and doctype and isinstance(doc_method, str) and doc_method:
		return method, f"{doctype}.{doc_method}"
	return method, None


def _json(value) -> dict:
	if isinstance(value, str):
		try:
			value = frappe.parse_json(value)
		except ValueError:
			return {}
	return value if isinstance(value, dict) else {}


def _quietly(lookup, *args):
	"""lookup(*args), or None when it fails. frappe.throw logs its message before it raises, so a
	failed lookup would otherwise leave that message in the response."""
	log = getattr(frappe.local, "message_log", None)
	size = len(log) if isinstance(log, list) else None
	try:
		return lookup(*args)
	except Exception:
		if size is not None:
			del frappe.local.message_log[size:]
		return None


def _server_script(name: str) -> bool:
	"""Whether `name` is an API Server Script, which Frappe runs before it looks for a function."""
	from frappe.core.doctype.server_script.server_script_utils import get_server_script_map

	return name in (_quietly(get_server_script_map) or {}).get("_api", {})


def _doctype_module(doctype: str) -> str | None:
	"""The module /api/v2/method/<doctype>/<method> runs from (as frappe.api.v2.handle_rpc_call:
	load_doctype_module, which class overrides don't change)."""
	from frappe.modules.utils import load_doctype_module

	module = _quietly(load_doctype_module, doctype)
	return module.__name__ if module else None


def called_function(method: str | None, override: bool = True):
	"""The function Frappe calls for `method` (after override_whitelisted_methods, unless `override`
	is false), or None when there is none: an API Server Script runs instead, or Frappe answers with
	an error."""
	if not isinstance(method, str) or not method or method == UNRESOLVED:
		return None
	name = frappe.override_whitelisted_method(method) if override else method
	if not isinstance(name, str) or _server_script(name):
		return None
	if "." not in name:
		from frappe import handler

		return getattr(handler, name, None)  # frappe.handler.get_attr's shorthand names (v1, cmd)
	if name.split(".", 1)[0] not in frappe.get_installed_apps():
		return None  # frappe.get_attr refuses it
	return _quietly(frappe.get_attr, name)


def doc_method_function(doc_method: str | None):
	"""The controller method a "DocType.method" names (frappe.get_doc builds the controller class,
	class overrides included), or None."""
	if not isinstance(doc_method, str) or "." not in doc_method:
		return None
	from frappe.model.document import get_controller

	doctype, method = doc_method.rsplit(".", 1)
	controller = _quietly(get_controller, doctype)
	return getattr(controller, method, None) if controller else None


def defined_in(fn, packages: tuple[str, ...]) -> bool:
	"""Whether `fn` was written in one of `packages` (or a module below one)."""
	return _in(getattr(fn, "__module__", None), packages)


def qualified_name(fn) -> str:
	"""Where `fn` was written, as a dotted name ("frappe.flow.daemon.callback.callback")."""
	return f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}"


def _in(name, packages: tuple[str, ...]) -> bool:
	return isinstance(name, str) and any(name == p or name.startswith(p + ".") for p in packages)
