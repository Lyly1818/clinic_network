"""Isolation harness: every access path a user could take to one record (spec US1, SC-001).

Each probe returns True when `user` reaches the record through that path. A path that raises a
PermissionError or returns nothing counts as refused.
"""

import frappe
from frappe.tests.classes.context_managers import set_user


def _refused(fn) -> bool:
	try:
		return not fn()
	except frappe.PermissionError:
		return True
	finally:
		frappe.clear_messages()


def via_list(doctype, name):
	return name in frappe.get_list(doctype, filters={"name": name}, pluck="name")


def via_get(doctype, name):
	return frappe.get_doc(doctype, name).check_permission("read") is None


def via_api_get(doctype, name):
	import frappe.client

	return bool(frappe.client.get(doctype, name))


def via_api_value(doctype, name):
	import frappe.client

	return bool(frappe.client.get_value(doctype, "name", {"name": name}))


def via_count(doctype, name):
	import frappe.client

	return frappe.client.get_count(doctype, filters={"name": name}) > 0


def via_link_search(doctype, name):
	from frappe.desk.search import search_link

	return any(r.get("value") == name for r in search_link(doctype, name, page_length=50) or [])


def via_report_view(doctype, name):
	from frappe.desk.reportview import execute

	return bool(execute(doctype, fields=["name"], filters=[[doctype, "name", "=", name]]))


def via_print(doctype, name):
	from frappe.www.printview import validate_print_permission

	validate_print_permission(frappe.get_doc(doctype, name))
	return True


def visible_names(user: str, doctype: str) -> list[str]:
	"""Names `user` can list; a refused list counts as none."""
	with set_user(user):
		try:
			return frappe.get_list(doctype, pluck="name")
		except frappe.PermissionError:
			return []
		finally:
			frappe.clear_messages()


PATHS = {
	"list": via_list,
	"get": via_get,
	"api get": via_api_get,
	"api get_value": via_api_value,
	"count": via_count,
	"link search": via_link_search,
	"report view": via_report_view,
	"print": via_print,
}


def reachable_paths(user: str, doctype: str, name: str) -> list[str]:
	"""Names of the paths through which `user` reaches the record."""
	reached = []
	with set_user(user):
		for label, probe in PATHS.items():
			if not _refused(lambda probe=probe: probe(doctype, name)):
				reached.append(label)
	return reached


def role_can_read(user: str, doctype: str) -> bool:
	return frappe.has_permission(doctype, "read", user=user)
