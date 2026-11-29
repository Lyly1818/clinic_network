"""The desk's form load on records shared between clinics (spec 3.4; specs/021).

Frappe's `getdoc` and `get_docinfo` return, with a record, its comments, attachments, assignments,
communications, shares and view logs, all read with `frappe.get_all` or raw SQL, which nothing
filters by company. On a clinic's own record those rows are the clinic's (their reference is). On a
record shared between clinics (`global` reference data, framework records) they can be any
clinic's. For a clinic user on such a record each list keeps only rows stamped with the user's
clinic; shares, view logs and hook-supplied timeline content are left out; the users shown are
rebuilt from what is left. Comments come from the clinic's own rows: Frappe's comment probe
refuses shared records (`scope._probe_allowed`), since its rows aren't filtered by company.
"""

import frappe
from frappe.desk.form import load
from frappe.model.document import Document

from clinic_network import scope, tenancy

# docinfo lists of carrier rows (each carrier DocType has a company), and their DocType
CARRIER_LISTS = {
	"comments": "Comment",
	"assignment_logs": "Comment",
	"attachment_logs": "Comment",
	"info_logs": "Comment",
	"like_logs": "Comment",
	"workflow_logs": "Comment",
	"attachments": "File",
	"communications": "Communication",
	"automated_messages": "Communication",
	"assignments": "ToDo",
}
# lists left out on shared records: their rows carry no company to check
LEFT_OUT = ("shared", "views", "additional_timeline_content")
# where add_comments puts each comment type (frappe.desk.form.load)
COMMENT_LISTS = {
	"Comment": "comments",
	"Assignment Completed": "assignment_logs",
	"Assigned": "assignment_logs",
	"Attachment": "attachment_logs",
	"Attachment Removed": "attachment_logs",
	"Info": "info_logs",
	"Edit": "info_logs",
	"Label": "info_logs",
	"Like": "like_logs",
	"Workflow": "workflow_logs",
}
COMMENT_FIELDS = ["name", "creation", "content", "owner", "comment_type", "published"]


def _shared_for(doctype: str | None) -> str | None:
	"""The caller's clinic, when the caller is a clinic user and `doctype` isn't a clinic record."""
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC or not isinstance(doctype, str) or scope.scope_of(doctype) == scope.DIRECT:
		return None
	return clinic


def _own_rows(rows, doctype: str, clinic: str) -> list:
	names = [row.get("name") for row in rows or [] if row.get("name")]
	if not names:
		return []
	# rows of the caller's clinic, by the company stored on each (no permission check here: the
	# caller already reads the record, and only their own clinic's rows are kept)
	own = set(frappe.get_all(doctype, filters={"name": ["in", names], "company": clinic}, pluck="name"))
	return [row for row in rows if row.get("name") in own]


def _add_own_comments(docinfo, clinic: str) -> None:
	"""The clinic's own comments on the shared record, sorted into docinfo as add_comments does."""
	rows = frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": docinfo.doctype,
			"reference_name": str(docinfo.name),
			"company": clinic,
		},
		fields=COMMENT_FIELDS,
		order_by="creation desc",
	)
	for key in set(COMMENT_LISTS.values()):
		docinfo[key] = []
	for row in rows:
		key = COMMENT_LISTS.get(row.comment_type)
		if not key:
			continue
		if row.comment_type == "Comment":
			row.content = frappe.utils.markdown(row.content)
		docinfo[key].append(row)


def filter_docinfo(docinfo, doc=None) -> None:
	if not docinfo:
		return
	clinic = _shared_for(docinfo.get("doctype") or (doc and doc.doctype))
	if not clinic:
		return
	for key, carrier in CARRIER_LISTS.items():
		if key in docinfo:
			docinfo[key] = _own_rows(docinfo[key], carrier, clinic)
	_add_own_comments(docinfo, clinic)
	for key in LEFT_OUT:
		if key in docinfo:
			docinfo[key] = []
	docinfo.user_info = {}
	load.update_user_info(docinfo, doc)


@frappe.whitelist()
def getdoc(doctype: str, name: str | int):
	load.getdoc(doctype, name)
	docs = frappe.response.get("docs") or []
	doc = next((d for d in reversed(docs) if d.doctype == doctype and str(d.name) == str(name)), None)
	filter_docinfo(frappe.response.get("docinfo"), doc)


@frappe.whitelist()
def get_docinfo(
	doc: Document | dict | str | None = None, doctype: str | None = None, name: str | int | None = None
):
	load.get_docinfo(doc, doctype, name)
	docinfo = frappe.response.get("docinfo")
	if docinfo:
		filter_docinfo(docinfo, frappe.get_lazy_doc(docinfo.doctype, docinfo.name))


@frappe.whitelist()
def get_communications(doctype: str, name: str | int, start: str | int = 0, limit: str | int = 20):
	rows = load.get_communications(doctype, name, start, limit)
	clinic = _shared_for(doctype)
	return _own_rows(rows, "Communication", clinic) if clinic else rows


@frappe.whitelist()
def get_filtered_attachments(dt: str, dn: str | int, filters: str):
	rows = load.get_filtered_attachments(dt, dn, filters)
	clinic = _shared_for(dt)
	return _own_rows(rows, "File", clinic) if clinic else rows
