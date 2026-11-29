"""Savepoints that also undo what was queued to run after the commit.

Frappe's `db.rollback(save_point=...)` runs `ROLLBACK TO SAVEPOINT` and nothing else: the
callbacks queued inside the savepoint in `db.before_commit` / `db.after_commit` (for example
`frappe.enqueue(..., enqueue_after_commit=True)` jobs) and the realtime messages queued with
`publish_realtime(..., after_commit=True)` stay queued, and run at the next commit for work that
was undone. Only a full rollback clears them. Use `atomic()` wherever a savepoint is rolled back
and the transaction may still commit.
"""

from contextlib import contextmanager

import frappe


@contextmanager
def atomic(prefix: str = "clinic"):
	"""Run the block in a savepoint (uniquely named, so blocks may nest). If it raises, its writes
	and everything it queued for after the commit are undone, and the error propagates. If the
	savepoint itself is gone (after a deadlock or lock timeout the server has already rolled the
	whole transaction back), the transaction is rolled back in full."""
	name = f"{prefix}_{frappe.generate_hash(length=12)}"
	mark = _mark()
	frappe.db.savepoint(name)
	try:
		yield
	except BaseException:
		try:
			frappe.db.rollback(save_point=name)
		except Exception:
			frappe.db.rollback()  # clears every queue itself
		else:
			_restore(mark)
		raise
	else:
		frappe.db.release_savepoint(name)


def _mark() -> tuple:
	db = frappe.db
	realtime = getattr(frappe.local, "_realtime_log", None)
	return (
		len(db.before_commit._functions),
		len(db.after_commit._functions),
		None if realtime is None else len(realtime),
	)


def _restore(mark: tuple) -> None:
	before_commit, after_commit, realtime = mark
	for queue, length in ((frappe.db.before_commit, before_commit), (frappe.db.after_commit, after_commit)):
		functions = queue._functions
		while len(functions) > length:
			functions.pop()
	if realtime is None:
		# The log was started inside the block, and its flush queued with it (now dropped): remove
		# it, so the next after-commit message starts a new one and queues its flush again.
		if hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	else:
		del frappe.local._realtime_log[realtime:]
