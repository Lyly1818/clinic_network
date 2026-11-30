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
- scans the session cache once per call: pass all the users at once (a clinic's members in one call);
- when the current request's own user is among them, stops this request from writing its session
  back after the response (`frappe.local.session_obj`) and clears its cookies.
"""

import pickle

import frappe
import redis
from frappe.core.doctype.activity_log.feed import logout_feed

REASON = "Force Logged out by the user"
SCAN_COUNT = 1000  # keys per round trip; Redis's default (10) means a round trip per 10 sessions


def end_sessions(users: list[str] | tuple[str, ...], reason: str = REASON) -> None:
	users = {user for user in users or () if user and user != "Guest"}
	if not users:
		return
	table = frappe.qb.DocType("Sessions")
	rows = frappe.qb.from_(table).select(table.sid, table.user).where(table.user.isin(users)).run()
	stored = [sid for sid, _user in rows]
	if stored:
		frappe.qb.from_(table).delete().where(table.user.isin(users)).run()
		for user in sorted({user for _sid, user in rows}):  # only users who had a session
			logout_feed(user, reason)
	if frappe.session.user in users:
		_end_this_requests_session()

	def drop_cached() -> None:
		# The rows are gone, which is what ends the sessions (a missing row is never read back into
		# the cache); dropping cached copies only makes it immediate. A cache outage must not undo
		# the end, nor stop the other after-commit callbacks. The sessions known by their rows are
		# dropped first, on their own: a scan that fails (an outage, or a timeout on a large hash)
		# must not leave them in the cache, which Frappe trusts first.
		_drop(stored)
		try:
			found = set(_cached_sessions_of(users)) - set(stored)
		except redis.exceptions.RedisError:
			frappe.logger("clinic_network").warning("Session cache not scanned", exc_info=True)
			return
		_drop(found)

	drop_cached()
	frappe.db.after_commit.add(drop_cached)


def _drop(keys) -> None:
	if not keys:
		return
	try:
		frappe.cache.hdel("session", list(keys))
	except redis.exceptions.RedisError:
		frappe.logger("clinic_network").warning("Session cache not cleared", exc_info=True)


def _cached_sessions_of(users: set[str]) -> list[str]:
	"""Session cache keys of `users`, found by scanning the cache (a session can be cached with no
	row). Keys as str: Frappe's in-process copy of the hash is keyed by str."""
	keys = []
	for key, raw in frappe.cache.hscan_iter(frappe.cache.make_key("session"), count=SCAN_COUNT):
		try:
			data = pickle.loads(raw)
		except Exception:
			continue
		if isinstance(data, dict) and data.get("user") in users:
			keys.append(key.decode() if isinstance(key, bytes) else key)
	return keys


def _end_this_requests_session() -> None:
	"""The request's own session is among those ended: Frappe would write it back to the cache after
	the response (`Session.update`), and the browser would keep its cookie."""
	frappe.local.session_obj = None
	if getattr(frappe.local, "cookie_manager", None):
		from frappe.auth import clear_cookies

		clear_cookies()
