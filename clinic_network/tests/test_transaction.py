"""clinic_network.transaction.atomic: a savepoint that also undoes what its block queued for the
commit (specs/002-clinic-account-lifecycle, decision D12).

Frappe's rollback to a savepoint keeps db.before_commit / after_commit, the realtime log and the
webhook queue; inside a doc event a full rollback only warns. These tests pin what atomic() must
do about each.
"""

from contextlib import contextmanager
from functools import partial
from unittest.mock import patch

import frappe
from frappe.integrations.doctype.webhook import _add_webhook_to_queue, flush_webhook_execution_queue
from frappe.realtime import flush_realtime_log
from frappe.tests import IntegrationTestCase

from clinic_network import transaction

RAN: list[str] = []


def mark(label):
	RAN.append(label)


def queued(queue, label) -> bool:
	return any(isinstance(f, partial) and f.func is mark and f.args == (label,) for f in queue._functions)


def realtime(label) -> int:
	log = getattr(frappe.local, "_realtime_log", None) or []
	return sum(1 for event, message, _room in log if event == "clinic_tx_test" and message["label"] == label)


def webhooks(label) -> int:
	queue = getattr(frappe.local, "_webhook_queue", None) or []
	return sum(1 for item in queue if item.webhook.get("label") == label)


def queue_everything(label) -> None:
	"""What a listener may queue for after the commit."""
	frappe.db.before_commit.add(partial(mark, label))
	frappe.db.after_commit.add(partial(mark, label))
	frappe.publish_realtime("clinic_tx_test", {"label": label}, after_commit=True)
	_add_webhook_to_queue(frappe._dict(label=label), frappe._dict(doctype="ToDo", name=label))


class Boom(Exception):
	pass


@contextmanager
def in_doc_event():
	"""As Frappe runs a doc-event handler: transaction control is disabled (document.py)."""
	frappe.db._disable_transaction_control += 1
	try:
		yield
	finally:
		frappe.db._disable_transaction_control -= 1


class TestAtomic(IntegrationTestCase):
	def setUp(self):
		RAN.clear()
		self.addCleanup(self.forget)

	def forget(self):
		for queue in (frappe.db.before_commit, frappe.db.after_commit):
			kept = [f for f in queue._functions if not (isinstance(f, partial) and f.func is mark)]
			queue.reset()
			for f in kept:
				queue.add(f)
		if log := getattr(frappe.local, "_realtime_log", None):
			log[:] = [p for p in log if p[0] != "clinic_tx_test"]
		if hooks := getattr(frappe.local, "_webhook_queue", None):
			hooks[:] = [h for h in hooks if not h.webhook.get("label")]

	def test_failed_block_drops_everything_it_queued(self):
		with self.assertRaises(Boom), transaction.atomic("test"):
			queue_everything("inside")
			raise Boom
		self.assertFalse(queued(frappe.db.before_commit, "inside"))
		self.assertFalse(queued(frappe.db.after_commit, "inside"))
		self.assertEqual((realtime("inside"), webhooks("inside")), (0, 0))

	def test_work_queued_before_the_block_is_kept(self):
		queue_everything("before")
		with self.assertRaises(Boom), transaction.atomic("test"):
			queue_everything("inside")
			raise Boom
		self.assertTrue(queued(frappe.db.before_commit, "before"))
		self.assertTrue(queued(frappe.db.after_commit, "before"))
		self.assertEqual((realtime("before"), webhooks("before")), (1, 1))
		self.assertEqual((realtime("inside"), webhooks("inside")), (0, 0))

	def test_queues_started_inside_a_failed_block_work_again_afterwards(self):
		"""If the realtime log or webhook queue was started in the block, its flush was queued with
		it: the next message must start a new queue and queue its flush again."""
		# start clean: no queue and no flush left over from earlier tests (they share a transaction)
		for name in ("_realtime_log", "_webhook_queue"):
			if hasattr(frappe.local, name):
				delattr(frappe.local, name)
		flushes = (flush_realtime_log, flush_webhook_execution_queue)
		kept = [f for f in frappe.db.after_commit._functions if f not in flushes]
		frappe.db.after_commit.reset()
		for f in kept:
			frappe.db.after_commit.add(f)
		with self.assertRaises(Boom), transaction.atomic("test"):
			queue_everything("inside")
			raise Boom
		self.assertNotIn(flush_webhook_execution_queue, list(frappe.db.after_commit._functions))
		queue_everything("after")
		queued_now = list(frappe.db.after_commit._functions)
		self.assertIn(flush_realtime_log, queued_now)
		self.assertIn(flush_webhook_execution_queue, queued_now)
		self.assertEqual((realtime("after"), webhooks("after")), (1, 1))

	def test_rollback_watchers_of_the_block_run(self):
		with self.assertRaises(Boom), transaction.atomic("test"):
			frappe.db.after_rollback.add(partial(mark, "watcher"))
			raise Boom
		self.assertEqual(RAN, ["watcher"])

	def test_successful_block_keeps_its_work(self):
		with transaction.atomic("test"):
			queue_everything("inside")
		self.assertTrue(queued(frappe.db.after_commit, "inside"))
		self.assertEqual((realtime("inside"), webhooks("inside")), (1, 1))

	def test_nested_failure_drops_only_the_inner_work(self):
		with transaction.atomic("outer"):
			queue_everything("outer")
			with self.assertRaises(Boom), transaction.atomic("inner"):
				queue_everything("inner")
				raise Boom
		self.assertTrue(queued(frappe.db.after_commit, "outer"))
		self.assertFalse(queued(frappe.db.after_commit, "inner"))
		self.assertEqual((webhooks("outer"), webhooks("inner")), (1, 0))

	def test_outer_failure_drops_a_successful_inner_block_too(self):
		with self.assertRaises(Boom), transaction.atomic("outer"):
			with transaction.atomic("inner"):
				queue_everything("inner")
			raise Boom
		self.assertFalse(queued(frappe.db.after_commit, "inner"))
		self.assertEqual((realtime("inner"), webhooks("inner")), (0, 0))

	def test_failed_block_undoes_its_writes(self):
		before = frappe.db.count("ToDo")
		with self.assertRaises(Boom), transaction.atomic("test"):
			frappe.get_doc({"doctype": "ToDo", "description": "synthetic: undone"}).insert()
			raise Boom
		self.assertEqual(frappe.db.count("ToDo"), before)

	def test_only_exceptions_are_caught(self):
		"""A KeyboardInterrupt or SystemExit isn't an error to undo here; it unwinds the process."""
		with patch.object(frappe.db, "rollback") as rollback:
			with self.assertRaises(KeyboardInterrupt), transaction.atomic("test"):
				raise KeyboardInterrupt
		rollback.assert_not_called()


class TestLostTransaction(IntegrationTestCase):
	"""After a deadlock the server has rolled the whole transaction back and the savepoint is gone.
	Nothing queued since the transaction began may run."""

	def setUp(self):
		RAN.clear()

	@contextmanager
	def savepoint_lost(self, full_rollback_fails=False):
		"""Rolling back to the savepoint fails as on a lost transaction. The test's own transaction
		is never really rolled back."""
		real = frappe.db.rollback
		calls = []

		def rollback(*, save_point=None, chain=False):
			calls.append(save_point)
			if save_point:
				raise frappe.QueryDeadlockError("synthetic: savepoint does not exist")
			if full_rollback_fails:
				raise ConnectionError("synthetic: connection lost")
			if frappe.db._disable_transaction_control:
				return real()  # only warns, as in a doc event
			# what a full rollback does to the queues, without rolling the test back
			frappe.db.before_commit.reset()
			frappe.db.after_commit.reset()
			frappe.db.before_rollback.run()
			frappe.db.after_rollback.run()

		with patch.object(frappe.db, "rollback", side_effect=rollback):
			yield calls

	def assert_nothing_queued(self):
		self.assertFalse(queued(frappe.db.before_commit, "before"))
		self.assertFalse(queued(frappe.db.after_commit, "before"))
		self.assertFalse(queued(frappe.db.after_commit, "inside"))
		self.assertEqual(realtime("before") + realtime("inside"), 0)
		self.assertEqual(webhooks("before") + webhooks("inside"), 0)

	def test_in_a_doc_event_the_queues_are_reset_by_hand(self):
		"""Inside a doc event (a lifecycle listener, billing's handlers) frappe.db.rollback() only
		warns, so atomic() must drop the queues itself and say the transaction is gone."""
		with in_doc_event(), self.savepoint_lost():
			queue_everything("before")
			frappe.db.after_rollback.add(partial(mark, "watcher"))
			with self.assertRaises(transaction.TransactionLost) as raised, transaction.atomic("test"):
				queue_everything("inside")
				raise frappe.QueryDeadlockError("synthetic: deadlock")
		self.assertFalse(raised.exception.rolled_back)
		self.assertIsInstance(raised.exception.__cause__, frappe.QueryDeadlockError)
		self.assert_nothing_queued()
		self.assertEqual(RAN, ["watcher"], "rollback watchers run: the whole transaction is gone")

	def test_outside_a_doc_event_the_transaction_is_rolled_back_in_full(self):
		with self.savepoint_lost() as calls:
			queue_everything("before")
			with self.assertRaises(transaction.TransactionLost) as raised, transaction.atomic("test"):
				queue_everything("inside")
				raise frappe.QueryDeadlockError("synthetic: deadlock")
		self.assertTrue(raised.exception.rolled_back)
		self.assertEqual(calls[-1], None, "a full rollback")
		self.assert_nothing_queued()

	def test_a_failing_full_rollback_raises_the_original_error(self):
		with self.savepoint_lost(full_rollback_fails=True):
			queue_everything("before")
			with self.assertRaises(transaction.TransactionLost) as raised, transaction.atomic("test"):
				raise frappe.QueryDeadlockError("synthetic: deadlock")
		self.assertFalse(raised.exception.rolled_back)
		self.assertIsInstance(raised.exception.__cause__, frappe.QueryDeadlockError)
		self.assert_nothing_queued()

	def test_a_failing_release_means_the_transaction_is_lost(self):
		"""The block succeeded, but its savepoint is gone: something inside lost the transaction
		and swallowed the error. Its work is gone too."""
		with (
			in_doc_event(),
			self.savepoint_lost(),
			patch.object(
				frappe.db,
				"release_savepoint",
				side_effect=frappe.QueryDeadlockError("synthetic: savepoint does not exist"),
			),
		):
			with self.assertRaises(transaction.TransactionLost), transaction.atomic("test"):
				queue_everything("inside")
		self.assert_nothing_queued()

	def test_a_loss_inside_a_doc_event_is_rolled_back_by_the_block_outside_it(self):
		"""A listener (in a doc event) can't roll back; the block around the doc event can, so it
		does, and reports a transaction rolled back in full (the daily job may carry on)."""
		with self.savepoint_lost() as calls:
			with self.assertRaises(transaction.TransactionLost) as raised, transaction.atomic("outer"):
				with in_doc_event(), transaction.atomic("inner"):
					queue_everything("inside")
					raise frappe.QueryDeadlockError("synthetic: deadlock")
		self.assertTrue(raised.exception.rolled_back)
		self.assertIsInstance(raised.exception.__cause__, transaction.TransactionLost)
		self.assertFalse(raised.exception.__cause__.rolled_back)
		self.assertEqual(calls[-1], None, "a full rollback, outside the doc event")
		self.assert_nothing_queued()

	def test_a_catch_all_lets_it_through(self):
		self.assertFalse(issubclass(transaction.TransactionLost, frappe.ValidationError))
		with in_doc_event(), self.savepoint_lost():
			with self.assertRaises(transaction.TransactionLost):
				try:
					with transaction.atomic("outer"):
						with transaction.atomic("inner"):
							raise frappe.QueryDeadlockError("synthetic: deadlock")
				except transaction.TransactionLost:
					raise
				except Exception:
					self.fail("an outer block must re-raise TransactionLost, not a plain error")
