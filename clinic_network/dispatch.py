"""What a request runs, resolved the way Frappe dispatches it (spec 3.4, 3.6).

frappe.app runs `form_dict.cmd` through frappe.handler before it looks at the path; otherwise an
/api/ path is matched against frappe.api.API_URL_MAP, as frappe.api.handle does. This is the one
resolver for every check that depends on the answer: the lifecycle gate (suspension), the agent
interface closure and Flow callback check (tenancy), and support access's read-only rule.
test_suspension.TestDispatchRoutes pins Frappe's routes and dispatch order: a new route fails CI.

A name is not enough for a check that refuses something: any module may re-export a function under
another name (a DocType's module that `/api/v2/method/<doctype>/<method>` loads, an override in
`override_whitelisted_methods`, a controller class). `called_function` and `doc_method_function`
return the function Frappe will call, and `defined_in` says where it was written.
"""

import frappe
from werkzeug.exceptions import HTTPException

# Whitelisted dispatchers that run a document method named in the request (frappe.handler; v2's
# /method/run_doc_method route resolves to "run_doc_method").
RUN_DOC_METHOD = frozenset(
	{"run_doc_method", "runserverobj", "frappe.handler.run_doc_method", "frappe.handler.runserverobj"}
)


def requested_method(path: str, args: dict | None = None, http_method: str | None = "GET"):
	"""(dotted method, "DocType.method") the request runs; either may be None. The dotted method is
	the name Frappe looks up before `override_whitelisted_methods` (see called_function)."""
	args = args or {}
	cmd = args.get("cmd")
	if cmd:  # frappe.app: a cmd wins over the path, on every path
		return _with_doc_method(cmd, args) if isinstance(cmd, str) else (None, None)
	if not path.startswith("/api/"):
		return None, None
	from frappe.api import API_URL_MAP, v1, v2

	try:
		rule, arguments = API_URL_MAP.bind("localhost").match(
			path, method=(http_method or "GET").upper(), return_rule=True
		)
	except HTTPException:  # frappe.api.handle answers 404 (or 405, or a redirect): nothing runs
		return None, None
	endpoint, method, doctype = rule.endpoint, arguments.get("method"), arguments.get("doctype")
	if endpoint is v1.handle_rpc_call:
		return _with_doc_method(method.split("/")[0], args)  # v1 keeps the first segment only
	if endpoint is v2.handle_rpc_call:
		if doctype:  # a function of the DocType's module
			module = _doctype_module(doctype)
			return (f"{module}.{method}" if module else None), None
		return _with_doc_method(method, args)
	if endpoint in (v1.read_doc, v1.execute_doc_method):  # v1 runs `run_method` (GET or POST)
		run = args.get("run_method")
		return None, (f"{doctype}.{run}" if isinstance(run, str) and run else None)
	if endpoint is v2.execute_doc_method:
		return None, f"{doctype}.{method}"
	if not arguments and "/method/" in rule.rule:  # v2's fixed routes: login, logout, run_doc_method, ...
		return _with_doc_method(rule.rule.rsplit("/", 1)[-1], args)
	return None, None


def resolve(path: str, args: dict | None = None, http_method: str | None = "GET"):
	"""(dotted method, "DocType.method", the functions Frappe will call) for a request."""
	method, doc_method = requested_method(path, args, http_method)
	functions = [called_function(method), doc_method_function(doc_method)]
	return method, doc_method, [fn for fn in functions if fn is not None]


def runs_from(method: str | None, functions: list, packages: tuple[str, ...]) -> bool:
	"""Whether a request runs code of `packages`: by the name it calls, or where the function Frappe
	will call was written (a check that refuses a function must not trust the name alone)."""
	return _in(method, packages) or any(defined_in(fn, packages) for fn in functions)


def _with_doc_method(method: str, args: dict) -> tuple[str, str | None]:
	if method not in RUN_DOC_METHOD:
		return method, None
	doc = _json(args.get("docs")) or _json(args.get("document"))
	doctype = args.get("dt") or doc.get("doctype")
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


def _doctype_module(doctype: str) -> str | None:
	"""The module /api/v2/method/<doctype>/<method> runs from (as frappe.api.v2.handle_rpc_call:
	load_doctype_module, which class overrides don't change)."""
	from frappe.modules.utils import load_doctype_module

	try:
		return load_doctype_module(doctype).__name__
	except Exception:
		return None


def called_function(method: str | None):
	"""The function Frappe calls for `method` (after override_whitelisted_methods), or None when there
	is none (Frappe then answers with an error)."""
	if not isinstance(method, str) or not method:
		return None
	name = frappe.override_whitelisted_method(method)
	try:
		if "." in name:
			return frappe.get_attr(name)
		from frappe import handler

		return getattr(handler, name, None)  # frappe.handler.get_attr's shorthand names
	except Exception:
		return None


def doc_method_function(doc_method: str | None):
	"""The controller method a "DocType.method" names (frappe.get_doc builds the controller class,
	class overrides included), or None."""
	if not isinstance(doc_method, str) or "." not in doc_method:
		return None
	from frappe.model.document import get_controller

	doctype, method = doc_method.rsplit(".", 1)
	try:
		return getattr(get_controller(doctype), method, None)
	except Exception:
		return None


def defined_in(fn, packages: tuple[str, ...]) -> bool:
	"""Whether `fn` was written in one of `packages` (or a module below one)."""
	return _in(getattr(fn, "__module__", None), packages)


def qualified_name(fn) -> str:
	"""Where `fn` was written, as a dotted name ("frappe.flow.daemon.callback.callback")."""
	return f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}"


def _in(name, packages: tuple[str, ...]) -> bool:
	return isinstance(name, str) and any(name == p or name.startswith(p + ".") for p in packages)
