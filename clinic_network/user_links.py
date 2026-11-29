"""Link-to-User values written by clinic members name only their clinic's users (spec 3.4; specs/012).

Frappe validates links (`Document._validate_links`, "Could not find User x") before any document
event runs, and a successful save answers differently, so every writable Link-to-User field would
tell a clinic member whether an email has an account anywhere on the platform. The permission
check runs just before link validation, so the rule lives in a wildcard `has_permission` hook.
"""

from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from clinic_network import tenancy

CHECKED_PTYPES = frozenset({"create", "write", "submit"})


def user_link_fields(doctype: str) -> list[tuple[str | None, str]]:
	"""(table fieldname or None, fieldname) of each Link-to-User field of the DocType and of its
	child tables, custom fields included."""
	meta = frappe.get_meta(doctype)
	fields = [(None, df.fieldname) for df in meta.get_link_fields() if df.options == "User"]
	for table in meta.get_table_fields():
		child = frappe.get_meta(table.options)
		fields += [(table.fieldname, df.fieldname) for df in child.get_link_fields() if df.options == "User"]
	return fields


def affected_doctypes() -> list[str]:
	"""Non-child DocTypes with a Link-to-User field of their own or in a child table."""
	return [
		dt
		for dt in frappe.get_all("DocType", filters={"istable": 0}, pluck="name", order_by="name")
		if user_link_fields(dt)
	]


def _values(doc):
	"""(table, fieldname, value) for each user the record names: Link fields, child-table Link
	fields, and Dynamic Links (of the record or its rows) whose type is User."""
	for table, fieldname in user_link_fields(doc.doctype):
		rows = (doc.get(table) or []) if table else [doc]
		for row in rows:
			yield table, fieldname, row.get(fieldname)
	rows = [(None, doc)]
	for df in doc.meta.get_table_fields():
		rows += [(df.fieldname, row) for row in doc.get(df.fieldname) or []]
	for table, row in rows:
		for df in frappe.get_meta(row.doctype).get_dynamic_link_fields():
			if row.get(df.options) == "User":
				yield table, df.fieldname, row.get(df.fieldname)


def _readable(doc) -> bool:
	"""Whether the member may read the stored record: only then may "unchanged" count, or a save
	of a record they can't see would tell them what its fields hold."""
	if doc.is_new() or not doc.name:
		return False
	try:
		return frappe.has_permission(doc.doctype, "read", doc=doc.name)  # the stored record, by name
	except frappe.DoesNotExistError:
		return False


def _stored(doc, table: str | None, fieldname: str) -> set:
	"""Values the field holds in the database (any row of the table, for a child field)."""
	if not table:
		return {frappe.db.get_value(doc.doctype, doc.name, fieldname)}
	child = doc.meta.get_field(table).options
	filters = {"parent": doc.name, "parenttype": doc.doctype, "parentfield": table}
	return set(frappe.get_all(child, filters=filters, pluck=fieldname))


def refuse(exception=frappe.PermissionError):
	"""The one answer to a user value a clinic member may not set, whether that user exists in
	another clinic, is a platform user, doesn't exist, or (for stricter fields such as Healthcare
	Practitioner.user_id) isn't allowed there. Shared, so the guards can't be told apart."""
	frappe.throw(_("This user can't be linked here."), exception)


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission["*"]: can only deny. For a clinic member writing as themselves, each new or
	changed user value must belong to the member's own clinic. Never the record's `company`: Frappe
	runs this before `scope.has_permission`, so a payload naming another clinic would otherwise
	learn who belongs to it. A value counts as unchanged only on a stored record the member can
	read."""
	if ptype not in CHECKED_PTYPES or (user and user != frappe.session.user):
		return True
	kind, clinic = tenancy.access(user)
	if kind != tenancy.CLINIC:
		return True
	readable = None
	for table, fieldname, value in _values(doc):
		if not value or not isinstance(value, str) or tenancy.user_clinics(value) == {clinic}:
			continue
		if readable is None:
			readable = _readable(doc)
		if not readable or value not in _stored(doc, table, fieldname):
			refuse()
	return True


# --- endpoints that save with ignore_permissions -----------------------------------------------------
# Assign To and Share insert the ToDo / DocShare with ignore_permissions=True, so `has_permission`
# never sees the user they name, and Frappe's link validation (or the share's clinic check) answers
# differently for an existing and a missing user. Each endpoint checks the users first, then runs
# upstream unchanged (override_whitelisted_methods).


def check_users(users) -> None:
	"""For a clinic member: every named user must belong to their clinic (one answer otherwise)."""
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC:
		return
	for user in users:
		if user and (not isinstance(user, str) or tenancy.user_clinics(user) != {clinic}):
			refuse()


def _assignees(request_args) -> list:
	value = (request_args if request_args is not None else frappe.local.form_dict).get("assign_to")
	if isinstance(value, str):
		try:
			value = frappe.parse_json(value)
		except ValueError:
			pass  # upstream refuses it
	return value if isinstance(value, list) else [value]


# The overrides keep upstream's signature, `args` included: Frappe calls them in its place.
@frappe.whitelist()  # nosemgrep: overusing-args
def assign_to_add(args: dict[str, Any] | None = None):
	from frappe.desk.form import assign_to

	check_users(_assignees(args))
	return assign_to.add(args)


@frappe.whitelist()  # nosemgrep: overusing-args
def assign_to_add_multiple(args: dict[str, Any] | None = None):
	from frappe.desk.form import assign_to

	check_users(_assignees(args))
	return assign_to.add_multiple(args)


@frappe.whitelist()
def share_add(doctype: str, name: str | int, user: str | None = None, **kwargs):
	"""Every argument but `user` and `flags` goes to upstream as given (read, write, share, ...).
	Upstream hands `**kwargs` on to `add_docshare(flags=...)`, whose `ignore_share_permission` skips
	the share permission check. Frappe already drops `flags` from request arguments
	(`frappe.get_newargs`); dropping it here too keeps that true for any other caller."""
	from frappe import share

	check_users([user])
	kwargs.pop("flags", None)
	return share.add(doctype, name, user=user, **kwargs)


@frappe.whitelist()
def share_set_permission(
	doctype: str,
	name: str | int,
	user: str | None,
	permission_to: str,
	value: str | bool | int = 1,
	everyone: str | bool | int = 0,
):
	from frappe import share

	if cint(value):  # removing a share needs no check (and may name a user who has left)
		check_users([user])
	return share.set_permission(doctype, name, user, permission_to, value=value, everyone=everyone)
