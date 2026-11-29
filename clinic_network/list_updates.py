"""Realtime list updates without crossing clinics (spec 3.4: every access path).

Upstream sends each `list_update` (doctype, record name, author) to one site-wide room per DocType,
and lets anyone with DocType-level read join it. Record names are often people's names (Patient,
Contact), so on a shared site that room tells every clinic about every other clinic's records.

- `has_permission` (override of the realtime server's room check) keeps everyone who isn't site-wide
  out of a DocType room whenever their list of that DocType is filtered in any way: by clinic, owner,
  user permission or any app's query hook. Record rooms (`doc:...`) are checked row by row upstream,
  and `tenancy.check_arguments` refuses other clinics' records. A clinic user never joins the room of
  a shared record (not `direct`): Frappe publishes each new comment and email on a record to its room
  in full (`docinfo_update`), whichever clinic wrote it, so clinic users get no live updates there.
- `queue_list_update` (doc_events "*" on_change) notes clinic records changed in the transaction.
  After commit, `_send` delivers each update to the personal room of every enabled member of the
  record's clinic who may read it; above BULK_THRESHOLD records of one DocType in one clinic, it sends
  one `name: None` update instead, which makes the list refresh in full. A failure there is logged,
  never raised: the change is already committed.

Clinic members get no live list refresh from upstream paths that skip on_change: a queued rename,
the end of a data import (`name: None`), `attachment_queue_update`, and delete with
`ignore_on_trash`. `db_set` always runs on_change, so it sends an update even without `notify`.
Rolling back to a savepoint doesn't withdraw updates noted before it (upstream behaves the same).
"""

from collections import defaultdict
from contextlib import suppress

import frappe
import redis
from frappe.model.db_query import DatabaseQuery
from frappe.realtime import get_user_room
from frappe.realtime import has_permission as upstream_has_permission

from clinic_network import scope, tenancy

PENDING = "clinic_list_updates"
BULK_THRESHOLD = 10  # records of one DocType in one clinic per transaction


# Guests must reach this, as upstream's check: the realtime server asks for every socket, signed in or
# not, and refusal is the answer for a guest on a clinic site.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def has_permission(doctype: str, name: str, ptype: str = "read") -> bool:
	allowed = upstream_has_permission(doctype, name, ptype)  # throws without read
	kind = tenancy.access()[0]
	if name:
		return allowed and not (kind == tenancy.CLINIC and scope.scope_of(doctype) != scope.DIRECT)
	if kind == tenancy.ALL:
		return allowed
	query = DatabaseQuery(doctype, user=frappe.session.user)
	match = query.build_match_conditions()
	# A user with no role read but one shared record passes upstream's DocType-level check; their
	# list is limited to shared records by a condition that lands in query.conditions, not in match.
	return not (match or query.conditions)


def _clinics_of(doc) -> frozenset[str]:
	if doc.doctype == "User":
		return tenancy.user_clinics(doc.name)
	if scope.scope_of(doc.doctype) == scope.DIRECT and doc.get("company"):
		return frozenset({doc.company})
	return frozenset()


def queue_list_update(doc, method=None):
	"""doc_events["*"]["on_change"]: note the record; all reader work waits for the commit."""
	flags = frappe.flags
	if flags.in_import or flags.in_patch or flags.in_migrate or flags.in_install:
		return
	if not doc.flags.get("notify_update", True):
		return
	meta = frappe.get_meta(doc.doctype)
	if meta.read_only or meta.issingle or meta.istable:
		return
	clinics = _clinics_of(doc)
	if not clinics:
		return
	pending = getattr(frappe.local, PENDING, None)
	if pending is None:
		pending = {}
		setattr(frappe.local, PENDING, pending)
		frappe.db.after_commit.add(_send)
		frappe.db.after_rollback.add(_drop)
	pending[(doc.doctype, doc.name)] = (doc, clinics, frappe.session.user)


def _staff(clinic: str) -> list[str]:
	"""Enabled members of exactly this clinic."""
	users = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": clinic}, pluck="user", distinct=True
	)
	if not users:
		return []
	enabled = frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="name")
	return sorted(u for u in enabled if tenancy.access(u) == (tenancy.CLINIC, clinic))


def _messages(pending: dict) -> list[tuple[str, dict]]:
	"""(room, message) pairs for the noted records, grouped by clinic and DocType."""
	groups = defaultdict(list)
	for (doctype, _name), (doc, clinics, author) in pending.items():
		for clinic in clinics:
			groups[(clinic, doctype)].append((doc, author))
	staff, out = {}, []
	for (clinic, doctype), entries in groups.items():
		if clinic not in staff:
			staff[clinic] = _staff(clinic)
		readers = [u for u in staff[clinic] if frappe.has_permission(doctype, "read", user=u)]
		if len(entries) > BULK_THRESHOLD:
			message = {"doctype": doctype, "name": None, "user": entries[-1][1]}
			out += [(get_user_room(u), message) for u in readers]
			continue
		for doc, author in entries:
			message = {"doctype": doctype, "name": doc.name, "user": author}
			out += [
				(get_user_room(u), message)
				for u in readers
				if frappe.has_permission(doctype, "read", doc=doc, user=u)
			]
	return out


def _publish(messages: list[tuple[str, dict]]) -> None:
	"""One Redis round trip; the payload is frappe.realtime.emit_via_redis's (a test pins it)."""
	if not messages:
		return
	from frappe.utils.background_jobs import get_redis_connection_without_auth

	with suppress(redis.exceptions.ConnectionError):
		pipe = get_redis_connection_without_auth().pipeline(transaction=False)
		for room, message in messages:
			pipe.publish("events", _payload(message, room))
		pipe.execute()


def _payload(message: dict, room: str) -> str:
	return frappe.as_json(
		{"event": "list_update", "message": message, "room": room, "namespace": frappe.local.site}
	)


def _send():
	pending = getattr(frappe.local, PENDING, None) or {}
	_drop()
	if not pending:
		return
	depth = frappe.flags.get("cross_clinic")
	frappe.flags.cross_clinic = 0  # readers are judged as themselves, even after a cross-clinic block
	try:
		_publish(_messages(pending))
	except Exception:
		frappe.log_error("Clinic list updates were not sent", defer_insert=True)  # we run after commit
	finally:
		frappe.flags.cross_clinic = depth


def _drop():
	setattr(frappe.local, PENDING, None)
