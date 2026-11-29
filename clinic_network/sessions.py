"""Ending users' sign-in sessions inside the caller's transaction (spec 7: session security).

Not `frappe.sessions.clear_sessions`: its `delete_session` commits after each session it deletes,
which would make half of the caller's change permanent (an approval with an older session alive, a
revocation whose API key survives, half a domain withdrawal).

`end_sessions(users)`:
- deletes the users' `Sessions` rows in the transaction (a rollback leaves them, and the change that
  ended them, undone together) and writes the "logged out" Activity Log row, as Frappe does;
- drops their cached sessions now, again after the commit, and by user as well as by row: a session
  can be in the cache with no row (Frappe's after-response `Session.update` re-caches a session whose
  row is gone; see the next point), and the cache is what Frappe trusts first;
- when the current request's own user is among them, stops this request from writing its session
  back after the response (`frappe.local.session_obj`) and clears its cookies.
"""

import frappe
from frappe.core.doctype.activity_log.feed import logout_feed

REASON = "Force Logged out by the user"


def end_sessions(users: list[str] | tuple[str, ...], reason: str = REASON) -> None:
	users = [user for user in dict.fromkeys(users or ()) if user and user != "Guest"]
	if not users:
		return
	table = frappe.qb.DocType("Sessions")
	stored = frappe.qb.from_(table).select(table.sid).where(table.user.isin(users)).run(pluck=True)
	if stored:
		frappe.qb.from_(table).delete().where(table.user.isin(users)).run()
		for user in users:
			logout_feed(user, reason)
	if frappe.session.user in users:
		_end_this_requests_session()

	def drop_cached() -> None:
		for sid_hash in stored:
			frappe.cache.hdel("session", sid_hash)
		for sid_hash, data in (frappe.cache.hgetall("session") or {}).items():
			if isinstance(data, dict) and data.get("user") in users:
				# Redis returns the hash's keys as bytes; Frappe's in-process copy is keyed by str
				frappe.cache.hdel("session", sid_hash.decode() if isinstance(sid_hash, bytes) else sid_hash)

	drop_cached()
	frappe.db.after_commit.add(drop_cached)


def _end_this_requests_session() -> None:
	"""The request's own session is among those ended: Frappe would write it back to the cache after
	the response (`Session.update`), and the browser would keep its cookie."""
	frappe.local.session_obj = None
	if getattr(frappe.local, "cookie_manager", None):
		from frappe.auth import clear_cookies

		clear_cookies()
