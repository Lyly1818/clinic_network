"""The desk's form load on records shared between clinics (spec 3.4; specs/021).

Frappe's `getdoc` and `get_docinfo` (also sent back by `savedocs`, `cancel` and `discard`) and the
activity timeline return, with a record, its comments, attachments, assignments, communications,
shares, view logs, versions, milestones and tags, all read with `frappe.get_all` or raw SQL, which
nothing filters by company. On a clinic's own record those rows are the clinic's (their reference is). On a
record shared between clinics (`global` reference data, framework records) they can be any
clinic's. For a clinic user on such a record each list keeps only rows stamped with the user's
clinic; anything with no company to check (shares, view logs, versions, milestones, tags,
hook-supplied timeline content) is left out; the users shown are rebuilt from what is left. Comments come from the clinic's own rows: Frappe's comment probe
refuses shared records (`scope._probe_allowed`), since its rows aren't filtered by company.
"""

import frappe
from frappe.desk.form import activity, load, save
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
# left out on shared records: their rows carry no company to check (Version and Milestone have
# none; tags are read from Tag Link with get_all)
LEFT_OUT = {
	"shared": [],
	"views": [],
	"versions": [],
	"milestones": [],
	"additional_timeline_content": [],
	"tags": "",
}
# activity timeline items kept on shared records: the record's own creation and last edit, and
# carrier rows of the caller's clinic (key "<prefix>:<name>")
OWN_ACTIVITY_KEYS = ("creation", "edited")
# a record's own fields that name users and tags of whoever touched it, cleared on shared records
# in getdoc (frappe.client.get and list views still return them: a follow-up)
USER_FIELDS = ("_assign", "_liked_by", "_seen", "_user_tags", "_comments")
ACTIVITY_CARRIERS = {"email": "Communication", "comment": "Comment", "log": "Comment"}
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
	"""The clinic's own comments on the shared record, sorted into docinfo as add_comments does.
	Read with get_all, so any per-type `has_permission` hook on Comment is not asked here (as
	`get_document_comments` would): today Frappe's own defers to the record, suspension refuses at
	the request, and support access is read-only. A new such hook must be applied here too."""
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
	for key, empty in LEFT_OUT.items():
		if key in docinfo:
			docinfo[key] = type(empty)()
	docinfo.user_info = {}
	load.update_user_info(docinfo, doc)


@frappe.whitelist()
def getdoc(doctype: str, name: str | int):
	load.getdoc(doctype, name)
	docs = frappe.response.get("docs") or []
	doc = next((d for d in reversed(docs) if d.doctype == doctype and str(d.name) == str(name)), None)
	filter_docinfo(frappe.response.get("docinfo"), doc)
	if doc is not None and _shared_for(doctype):
		for fieldname in USER_FIELDS:
			doc.set(fieldname, None)


@frappe.whitelist()
def get_docinfo(
	doc: Document | dict | str | None = None, doctype: str | None = None, name: str | int | None = None
):
	load.get_docinfo(doc, doctype, name)
	docinfo = frappe.response.get("docinfo")
	if docinfo:
		filter_docinfo(docinfo, frappe.get_lazy_doc(docinfo.doctype, docinfo.name))


def _filter_saved() -> None:
	"""After savedocs, cancel or discard: the docinfo `send_updated_docs` put in the response."""
	docinfo = frappe.response.get("docinfo")
	if not docinfo:
		return
	docs = frappe.response.get("docs") or []
	doc = next((d for d in reversed(docs) if d.get("doctype") == docinfo.get("doctype")), None)
	filter_docinfo(docinfo, doc)


@frappe.whitelist(methods=["POST", "PUT"])
def savedocs(doc: str, action: str):
	save.savedocs(doc, action)
	_filter_saved()


@frappe.whitelist(methods=["POST", "PUT"])
def cancel(
	doctype: str | None = None,
	name: str | int | None = None,
	workflow_state_fieldname: str | None = None,
	workflow_state: str | None = None,
):
	save.cancel(doctype, name, workflow_state_fieldname, workflow_state)
	_filter_saved()


@frappe.whitelist(methods=["POST", "PUT"])
def discard(doctype: str, name: str | int):
	save.discard(doctype, name)
	_filter_saved()


def _own_activities(activities, clinic: str) -> list:
	own, by_carrier = [], {}
	for item in activities or []:
		key = str(item.get("key") or "")
		if key in OWN_ACTIVITY_KEYS:
			own.append(item)
			continue
		prefix, _sep, name = key.partition(":")
		if prefix in ACTIVITY_CARRIERS and name:
			by_carrier.setdefault(ACTIVITY_CARRIERS[prefix], []).append((name, item))
	for doctype, pairs in by_carrier.items():
		kept = {row["name"] for row in _own_rows([{"name": n} for n, _ in pairs], doctype, clinic)}
		own.extend(item for name, item in pairs if name in kept)
	return sorted(own, key=lambda a: (a.get("timestamp") or "", a["key"]))


@frappe.whitelist()
def get_activity_timeline(
	doctype: str,
	name: str | int,
	visible_types: list[str | dict[str, list[str]]] | str | None = None,
) -> dict:
	result = activity.get_activity_timeline(doctype, name, visible_types)
	if clinic := _shared_for(doctype):
		result["activities"] = _own_activities(result.get("activities"), clinic)
		result["has_more_milestones"] = False
	return result


@frappe.whitelist()
def get_more_email_activities(doctype: str, name: str | int, start: int) -> dict:
	result = activity.get_more_email_activities(doctype, name, start)
	if clinic := _shared_for(doctype):
		result["activities"] = _own_activities(result.get("activities"), clinic)
	return result


@frappe.whitelist()
def get_more_milestone_activities(doctype: str, name: str | int, start: int) -> dict:
	result = activity.get_more_milestone_activities(doctype, name, start)
	if _shared_for(doctype):  # milestones carry no company
		result.update(activities=[], has_more_milestones=False)
	return result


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
