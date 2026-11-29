"""Realtime list updates without crossing clinics (spec 3.4: every access path).

Upstream sends each `list_update` (doctype, record name, author) to one site-wide room per DocType,
and lets anyone with DocType-level read join it. Record names are often people's names (Patient,
Contact), so on a shared site that room tells every clinic about every other clinic's records.

- `has_permission` (override of the realtime server's room check) keeps users whose list of a
  DocType is filtered by clinic out of that DocType's room. Record rooms (`doc:...`) are unchanged:
  upstream checks those row by row, and `tenancy.check_arguments` refuses other clinics' records.
- `queue_list_update` (doc_events "*" on_change, the same paths that call notify_update) sends the
  update instead to the personal room of each clinic member who may read the record, once per record
  per transaction, after commit.
"""

import frappe
import frappe.realtime
from frappe.realtime import get_user_room
from frappe.realtime import has_permission as upstream_has_permission

from clinic_network import scope, tenancy

PENDING = "clinic_list_updates"


# Guests must reach this, as upstream's check: the realtime server asks for every socket, signed in or
# not, and refusal is the answer for a guest on a clinic site (query_conditions closes clinic lists).
@frappe.whitelist(allow_guest=True)  # nosemgrep
def has_permission(doctype: str, name: str, ptype: str = "read") -> bool:
	if not name and scope.query_conditions(frappe.session.user, doctype):
		return False
	return upstream_has_permission(doctype, name, ptype)


def _is_clinic_record(doc) -> bool:
	return doc.doctype == "User" or (
		scope.scope_of(doc.doctype) == scope.DIRECT and scope.has_company_field(doc.doctype)
	)


def _clinics_of(doc) -> frozenset[str]:
	if doc.doctype == "User":
		return tenancy.user_clinics(doc.name)
	return frozenset({doc.get("company")}) if doc.get("company") else frozenset()


def _readers(doc) -> list[str]:
	"""Members of the record's clinics who may read it; site-wide users get upstream's room."""
	readers = []
	for clinic in _clinics_of(doc):
		staff = frappe.get_all(
			"User Permission", filters={"allow": "Company", "for_value": clinic}, pluck="user"
		)
		for user in sorted(set(staff)):
			if tenancy.access(user) == (tenancy.CLINIC, clinic) and frappe.has_permission(
				doc.doctype, "read", doc=doc, user=user
			):
				readers.append(user)
	return readers


def queue_list_update(doc, method=None):
	"""doc_events["*"]["on_change"]: mirrors Document.notify_update's conditions."""
	flags = frappe.flags
	if flags.in_import or flags.in_patch or flags.in_migrate or flags.in_install:
		return
	if not doc.flags.get("notify_update", True) or not _is_clinic_record(doc):
		return
	meta = frappe.get_meta(doc.doctype)
	if meta.read_only or meta.issingle or meta.istable:
		return
	pending = getattr(frappe.local, PENDING, None)
	if pending is None:
		pending = {}
		setattr(frappe.local, PENDING, pending)
		frappe.db.after_commit.add(_send)
		frappe.db.after_rollback.add(_drop)
	pending[(doc.doctype, doc.name)] = (_readers(doc), frappe.session.user)


def _send():
	pending = getattr(frappe.local, PENDING, None) or {}
	_drop()
	for (doctype, name), (readers, author) in pending.items():
		message = {"doctype": doctype, "name": name, "user": author}
		for reader in readers:
			frappe.realtime.emit_via_redis("list_update", message, get_user_room(reader))


def _drop():
	setattr(frappe.local, PENDING, None)
