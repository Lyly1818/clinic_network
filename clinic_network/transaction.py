"""Savepoints that also undo what their block queued for the commit (specs/002, decision D12).

Frappe's `db.rollback(save_point=...)` runs `ROLLBACK TO SAVEPOINT` and nothing else. What the
block queued for the commit stays queued and runs at the next commit for work that was undone:
callbacks in `db.before_commit` / `db.after_commit` (`frappe.enqueue(...,
enqueue_after_commit=True)` jobs), realtime messages (`publish_realtime(..., after_commit=True)`)
and webhooks. `atomic()` drops them, the way Frappe's own `discard_side_effects_since`
(frappe/desk/form/linked_with.py) does for a rolled-back attempt.

A deadlock (or a lost connection) is different: the server has already rolled the whole
transaction back and the savepoint is gone, so nothing queued since the transaction began may run. Inside a doc
event (a lifecycle listener, for example) Frappe disables transaction control and
`frappe.db.rollback()` only warns, so `atomic()` drops every queue itself and raises
`TransactionLost`. Code that catches errors to carry on (a listener's catch-all, the daily job)
must let `TransactionLost` through unless it knows it may continue (see `TransactionLost`).
"""

from contextlib import contextmanager, suppress

import frappe


class TransactionLost(Exception):
	"""The database transaction is gone (deadlock, lost connection): everything done since it began
	is undone, and nothing it queued will run. (A lock wait timeout fails only the statement, with
	MariaDB's default innodb_rollback_on_timeout=OFF; the savepoint rollback copes with it.)

	`rolled_back` is True when atomic() could roll the transaction back in full (outside a doc
	event): the connection is then in a fresh transaction, and a caller that owns the whole
	transaction (the daily job, which commits per account) may log this and carry on. Otherwise
	the transaction must not be used again: re-raise, so the request or job ends and is rolled back
	at the top."""

	def __init__(self, rolled_back: bool):
		super().__init__("The database transaction was lost; everything since it began is undone.")
		self.rolled_back = rolled_back


@contextmanager
def atomic(prefix: str = "clinic"):
	"""Run the block in a savepoint (uniquely named, so blocks nest). If it raises an Exception, its
	writes and what it queued for the commit are undone, its rollback watchers run, and the error
	propagates. If the savepoint is gone, raises TransactionLost from the original error."""
	name = f"{prefix}_{frappe.generate_hash(length=12)}"
	counts = _capture()
	frappe.db.savepoint(name)
	try:
		yield
	except TransactionLost as lost:
		if not lost.rolled_back and not frappe.db._disable_transaction_control:
			# An inner block lost the transaction inside a doc event, where it couldn't roll back.
			# Out here it can: roll back in full, so a caller that owns the transaction (the daily
			# job) may carry on with the next account.
			raise _lost() from lost
		raise  # an inner block already dropped the whole transaction's queues
	except Exception as error:
		try:
			frappe.db.rollback(save_point=name)
		except Exception:
			raise _lost() from error
		_discard_since(counts)
		raise
	else:
		try:
			frappe.db.release_savepoint(name)
		except Exception as error:
			# the block "succeeded" but its savepoint is gone: something inside lost the transaction
			# and swallowed the error, so the block's work is gone too
			raise _lost() from error


def _capture() -> dict:
	"""How long each queue is before the block (as linked_with.capture_pending_side_effects)."""
	return {
		"before_commit": len(frappe.db.before_commit),
		"after_commit": len(frappe.db.after_commit),
		"before_rollback": len(frappe.db.before_rollback),
		"after_rollback": len(frappe.db.after_rollback),
		"realtime_log": len(frappe.local._realtime_log) if hasattr(frappe.local, "_realtime_log") else None,
		"webhook_queue": len(getattr(frappe.local, "_webhook_queue", None) or []),
		"currently_saving": list(frappe.flags.currently_saving or []),
	}


def _discard_since(counts: dict) -> None:
	"""Drop what the rolled-back block queued; run its rollback watchers, since they compensate
	what the savepoint can't undo (cache entries). As linked_with.discard_side_effects_since, except
	that the message log is kept: the error propagates and its message is in it."""
	frappe.flags.currently_saving = counts["currently_saving"]
	frappe.db.before_commit.truncate(counts["before_commit"])
	frappe.db.after_commit.truncate(counts["after_commit"])
	for callback in [
		*frappe.db.before_rollback.cut(counts["before_rollback"]),
		*frappe.db.after_rollback.cut(counts["after_rollback"]),
	]:
		callback()
	if counts["realtime_log"] is None:
		# started in the block, and its flush was queued with it (dropped above): remove the log so
		# the next message starts a new one and queues its flush again
		if hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	elif hasattr(frappe.local, "_realtime_log"):
		del frappe.local._realtime_log[counts["realtime_log"] :]
	if getattr(frappe.local, "_webhook_queue", None):
		# an empty queue is started afresh (with its flush) by the next webhook
		del frappe.local._webhook_queue[counts["webhook_queue"] :]


def _lost() -> TransactionLost:
	"""The whole transaction is gone: roll back if Frappe lets us, and drop every queue either way."""
	rolled_back = False
	if not frappe.db._disable_transaction_control:
		# a failing rollback (lost connection) mustn't hide the original error
		with suppress(Exception):
			frappe.db.rollback()
			rolled_back = True
	# What rollback() does to the queues, also when it couldn't run (in a doc event it only warns),
	# plus the realtime and webhook queues it leaves behind.
	frappe.db.before_commit.reset()
	frappe.db.after_commit.reset()
	for callback in [*frappe.db.before_rollback.cut(0), *frappe.db.after_rollback.cut(0)]:
		with suppress(Exception):
			callback()
	frappe.db.value_cache.clear()
	for name in ("_realtime_log", "_webhook_queue"):
		if hasattr(frappe.local, name):
			delattr(frappe.local, name)
	frappe.flags.currently_saving = []
	return TransactionLost(rolled_back=rolled_back)
