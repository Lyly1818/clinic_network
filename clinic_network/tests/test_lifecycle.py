"""Clinic Account lifecycle (spec 3.6; specs/002-clinic-account-lifecycle US1-US3).

The expected tables below are copied from contracts/lifecycle.md (and spec 3.6), not from
lifecycle.py, so a change to either side fails here.
"""

from contextlib import contextmanager
from functools import partial
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, timeout
from frappe.tests.classes.context_managers import change_settings, freeze_time, set_user
from frappe.utils import add_days, getdate, today

from clinic_network import lifecycle, tenancy, transaction
from clinic_network.billing import plans
from clinic_network.tests.fixtures import ensure_master_key, make_company, make_two_clinics, make_user

STATUSES = ["Trial", "Active", "Past due", "Suspended", "Cancelled", "Archived"]

EXPECTED_TRANSITIONS = {
	"Trial": {"Active", "Past due", "Cancelled"},
	"Active": {"Past due", "Cancelled"},
	"Past due": {"Active", "Suspended", "Cancelled"},
	"Suspended": {"Active", "Cancelled"},
	"Cancelled": {"Active", "Archived"},
	"Archived": set(),
}

CAPABILITIES = [
	"sign_in",
	"read",
	"write",
	"create_appointments",
	"export",
	"sign_started_notes",
	"send_messages",  # ADR-005 §3: allowed in Trial, Active and Past due only
]
_ALL = set(CAPABILITIES)
EXPECTED_CAPABILITIES = {
	"Trial": _ALL,
	"Active": _ALL,
	"Past due": _ALL,
	"Suspended": {"sign_in", "read", "export", "sign_started_notes"},
	"Cancelled": {"sign_in", "export"},
	"Archived": set(),
}

ONE = ("Lifecycle Clinic One (Test)", "LC1T")
TWO = ("Lifecycle Clinic Two (Test)", "LC2T")
BILLING_USER = "platform-billing@platform.test"

LISTENER_CALLS: list[tuple[str, str, str | None]] = []
FAIL_FOR: set[str] = set()
NESTED: dict[str, str] = {}  # company whose event triggers -> company the listener moves
COMMITS: list[dict[str, str]] = []


def recording_listener(event, method=None):
	"""A listener as another feature would register it (doc_events on Clinic Lifecycle Event)."""
	LISTENER_CALLS.append((event.company, event.to_status, lifecycle.status_of(event.company)))


def nested_listener(event, method=None):
	"""A listener that itself changes another clinic's status."""
	if target := NESTED.pop(event.company, None):
		lifecycle.transition(target, "Active", "synthetic: nested", "Platform Admin")


def failing_listener(event, method=None):
	if event.company in FAIL_FOR:
		raise frappe.ValidationError("synthetic listener failure")


def side_effect(company):
	"""Stands in for an email or a job a listener sends once the transition is committed."""


def queueing_listener(event, method=None):
	"""A listener written the way the contract says: slow work goes after the commit."""
	frappe.db.after_commit.add(partial(side_effect, event.company))
	frappe.publish_realtime("clinic_lifecycle_test", {"company": event.company}, after_commit=True)


def queued_for(company) -> int:
	"""After-commit work queued for `company` that would run at the next commit."""
	return sum(
		1
		for f in frappe.db.after_commit._functions
		if isinstance(f, partial) and f.func is side_effect and f.args == (company,)
	)


def forget_side_effects() -> None:
	"""Tests never commit, so queued after-commit work would carry over to the next test."""
	queue = frappe.db.after_commit._functions
	kept = [f for f in queue if not (isinstance(f, partial) and f.func is side_effect)]
	queue.clear()
	queue.extend(kept)
	if log := getattr(frappe.local, "_realtime_log", None):
		log[:] = [params for params in log if params[0] != "clinic_lifecycle_test"]


def realtime_for(company) -> int:
	log = getattr(frappe.local, "_realtime_log", None) or []
	# each entry is [event, message, room]
	return sum(
		1
		for event, message, _room in log
		if event == "clinic_lifecycle_test" and message["company"] == company
	)


@contextmanager
def listener(path):
	"""Register `path` as an after_insert listener on Clinic Lifecycle Event for the block."""
	hooks = frappe.get_doc_hooks()
	saved = hooks.get("Clinic Lifecycle Event")
	events = {k: list(v) for k, v in (saved or {}).items()}
	events.setdefault("after_insert", []).append(path)
	hooks["Clinic Lifecycle Event"] = events
	try:
		yield
	finally:
		if saved is None:
			hooks.pop("Clinic Lifecycle Event", None)
		else:
			hooks["Clinic Lifecycle Event"] = saved


def events(company, **filters):
	return frappe.get_all(
		"Clinic Lifecycle Event",
		filters={"company": company, **filters},
		fields=["*"],
		order_by="creation asc, name asc",
	)


def account(company):
	return frappe.get_doc("Clinic Account", company)


def new_account(company, status=None):
	"""A fresh Clinic Account for `company`. Test set-up only: removes the previous one directly,
	with the exports a cancellation queued (TestConcurrency commits them)."""
	frappe.db.delete("Clinic Lifecycle Event", {"company": company})
	frappe.db.delete("Clinic Data Export", {"company": company})
	frappe.db.delete("Clinic Account", {"company": company})
	frappe.clear_document_cache("Clinic Account", company)
	tenancy.clear_membership_cache()
	values = {"doctype": "Clinic Account", "clinic_name": f"Clinic {company}", "company": company}
	if status:
		values["status"] = status
	frappe.get_doc(values).insert()
	return company


def put_in(company, status):
	"""Drive a fresh account to `status` through the lifecycle (real transitions, frozen time)."""
	new_account(company)
	if status == "Trial":
		return
	if status == "Past due":
		lifecycle.transition(company, "Past due", "synthetic: payment failed", "Billing")
		return
	lifecycle.transition(company, "Active", "synthetic: paid", "Billing")
	if status == "Active":
		return
	if status == "Suspended":
		lifecycle.transition(company, "Past due", "synthetic: payment failed", "Billing")
		with freeze_time(add_days(today(), 30)):
			lifecycle.daily()
		return
	lifecycle.cancel(company, "synthetic: clinic cancelled", "Clinic")
	if status == "Archived":
		purge_due = account(company).purge_due_on
		for days in (30, 7, 0):
			with freeze_time(add_days(purge_due, -days)):
				lifecycle.daily()


class LifecycleTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		cls.one = make_company(*ONE)
		cls.two = make_company(*TWO)
		make_user(BILLING_USER, ["Platform Billing"])

	def setUp(self):
		LISTENER_CALLS.clear()
		FAIL_FOR.clear()
		NESTED.clear()
		COMMITS.clear()
		forget_side_effects()
		# The daily job commits after each account; record the state at each commit instead, so
		# the test's data is still rolled back.
		commits = patch.object(lifecycle, "_commit", side_effect=self.record_commit)
		commits.start()
		self.addCleanup(commits.stop)
		new_account(self.one)

	def record_commit(self):
		COMMITS.append(dict(frappe.get_all("Clinic Account", fields=["name", "status"], as_list=True)))


# --- US1: transitions ----------------------------------------------------------------------------


class TestTransitions(LifecycleTestCase):
	def test_table_matches_spec(self):
		self.assertEqual({s: set(lifecycle.allowed_next(s)) for s in STATUSES}, EXPECTED_TRANSITIONS)
		self.assertEqual(list(lifecycle.STATUSES), STATUSES)

	def test_new_account_starts_in_trial_with_trial_end_and_event(self):
		doc = account(self.one)
		self.assertEqual(doc.status, "Trial")
		self.assertEqual(getdate(doc.trial_ends_on), getdate(add_days(today(), 30)))
		self.assertTrue(doc.status_since)
		[created] = events(self.one)
		self.assertEqual(
			(created.event, created.from_status or "", created.to_status), ("Transition", "", "Trial")
		)
		self.assertTrue(created.reason and created.source and created.user)

	def test_new_account_may_start_active_but_nowhere_else(self):
		new_account(self.one, status="Active")
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertIsNone(account(self.one).trial_ends_on)
		for status in ("Past due", "Suspended", "Cancelled", "Archived"):
			with self.assertRaises(frappe.ValidationError):
				new_account(self.one, status=status)

	def test_every_illegal_pair_is_refused_and_records_nothing(self):
		for source in STATUSES:
			for target in sorted(set(STATUSES) - EXPECTED_TRANSITIONS[source] - {source}):
				with self.subTest(source=source, target=target):
					put_in(self.one, source)
					before = len(events(self.one))
					with self.assertRaises(lifecycle.IllegalTransition):
						lifecycle.transition(self.one, target, "synthetic", "Platform Admin")
					self.assertEqual(lifecycle.status_of(self.one), source)
					self.assertEqual(len(events(self.one)), before)

	def test_every_allowed_pair_succeeds_and_records_one_event(self):
		for source, targets in EXPECTED_TRANSITIONS.items():
			for target in sorted(targets):
				with self.subTest(source=source, target=target):
					put_in(self.one, source)
					before = len(events(self.one))
					if target in ("Suspended", "Archived"):
						# time-guarded: reached through the daily job (TestDailyJob)
						continue
					event = lifecycle.transition(self.one, target, "synthetic", "Platform Admin")
					self.assertEqual(lifecycle.status_of(self.one), target)
					self.assertEqual((event.from_status, event.to_status), (source, target))
					# by name: put_in may have used frozen (future) time, so creation order isn't telling
					[row] = events(self.one, name=event.name)
					self.assertEqual(
						(row.event, row.from_status, row.to_status), ("Transition", source, target)
					)
					self.assertEqual(len(events(self.one)), before + 1 + (target == "Cancelled"))

	def test_transition_records_who_when_from_to_reason_source(self):
		with set_user(self.f.platform):
			event = lifecycle.transition(self.one, "Active", "synthetic: invoice paid", "Billing")
		row = events(self.one, name=event.name)[0]
		self.assertEqual(
			(row.user, row.from_status, row.to_status, row.reason, row.source),
			(self.f.platform, "Trial", "Active", "synthetic: invoice paid", "Billing"),
		)
		self.assertTrue(row.timestamp)

	def test_reason_and_known_source_are_required(self):
		for reason in ("", "  ", None):
			with self.assertRaises(frappe.ValidationError):
				lifecycle.transition(self.one, "Active", reason, "Billing")
		with self.assertRaises(frappe.ValidationError):
			lifecycle.transition(self.one, "Active", "synthetic", "Somebody")
		with self.assertRaises(frappe.ValidationError):
			lifecycle.transition(self.one, "Paused", "synthetic", "Billing")
		self.assertEqual(lifecycle.status_of(self.one), "Trial")

	def test_same_status_is_a_no_op(self):
		before = len(events(self.one))
		self.assertIsNone(lifecycle.transition(self.one, "Trial", "synthetic retry", "Billing"))
		self.assertEqual(len(events(self.one)), before)

	def test_expected_from_makes_a_stale_caller_a_no_op(self):
		lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		before = len(events(self.one))
		self.assertIsNone(
			lifecycle.transition(self.one, "Past due", "synthetic: stale", "Scheduler", expected_from="Trial")
		)
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertEqual(len(events(self.one)), before)

	def test_expected_from_must_be_a_known_status(self):
		for typo in ("Past Due", "trial", "Paused"):
			with self.subTest(typo=typo), self.assertRaises(frappe.ValidationError):
				lifecycle.transition(self.one, "Active", "synthetic", "Billing", expected_from=typo)
		self.assertEqual(lifecycle.status_of(self.one), "Trial")

	def test_deadlines_for_banners_and_notices(self):
		lifecycle.payment_failed(self.one, "synthetic")
		doc = account(self.one)
		self.assertEqual(
			lifecycle.deadlines(self.one),
			{
				"status": "Past due",
				"trial_ends_on": None,
				"grace_ends_on": doc.grace_ends_on,
				"suspended_on": None,
				"purge_due_on": None,
			},
		)
		self.assertIsNone(lifecycle.deadlines("No Such Clinic (Test)"))
		self.assertIsNone(lifecycle.deadlines(None))

	def test_unknown_clinic_raises(self):
		with self.assertRaises(frappe.DoesNotExistError):
			lifecycle.transition("No Such Clinic (Test)", "Active", "synthetic", "Billing")

	def test_dates_are_set_on_entry_and_cleared_on_exit(self):
		lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertIsNone(account(self.one).trial_ends_on)
		lifecycle.transition(self.one, "Past due", "synthetic", "Billing")
		doc = account(self.one)
		self.assertEqual(getdate(doc.past_due_since), getdate(today()))
		self.assertEqual(getdate(doc.grace_ends_on), getdate(add_days(today(), 14)))
		lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		doc = account(self.one)
		self.assertIsNone(doc.past_due_since)
		self.assertIsNone(doc.grace_ends_on)
		lifecycle.transition(self.one, "Cancelled", "synthetic", "Clinic")
		doc = account(self.one)
		self.assertEqual(getdate(doc.cancelled_on), getdate(today()))
		self.assertEqual(getdate(doc.purge_due_on), getdate(add_days(today(), 90)))
		self.assertEqual(getdate(doc.purge_notice_30_on), getdate(add_days(today(), 60)))
		self.assertEqual(getdate(doc.purge_notice_7_on), getdate(add_days(today(), 83)))
		lifecycle.transition(self.one, "Active", "synthetic: reactivated", "Platform Admin")
		doc = account(self.one)
		self.assertIsNone(doc.cancelled_on)
		self.assertIsNone(doc.purge_due_on)

	def test_settings_drive_trial_and_grace_lengths(self):
		# The trial is the plan row's (A1a); the setting only when the row can't be read.
		with (
			change_settings("Clinic Lifecycle Settings", trial_days=10, grace_days=3),
			patch.object(plans, "trial_days", return_value=None),
		):
			new_account(self.one)
			self.assertEqual(getdate(account(self.one).trial_ends_on), getdate(add_days(today(), 10)))
			lifecycle.transition(self.one, "Past due", "synthetic", "Billing")
			self.assertEqual(getdate(account(self.one).grace_ends_on), getdate(add_days(today(), 3)))

	def test_the_plan_row_drives_the_trial(self):
		with patch.object(plans, "trial_days", return_value=21):
			new_account(self.one)
		self.assertEqual(getdate(account(self.one).trial_ends_on), getdate(add_days(today(), 21)))
		with patch.object(plans, "trial_days", return_value=0):
			new_account(self.one)
		self.assertEqual(account(self.one).status, lifecycle.ACTIVE)  # no trial: Active at once
		self.assertIsNone(account(self.one).trial_ends_on)

	def test_settings_are_validated(self):
		settings = frappe.get_doc("Clinic Lifecycle Settings")
		for field, value in (("trial_days", 0), ("grace_days", 0), ("cancel_after_suspended_days", -1)):
			settings.reload()
			settings.set(field, value)
			with self.subTest(field=field), self.assertRaises(frappe.ValidationError):
				settings.save()

	def test_suspension_waits_for_the_grace_period(self):
		lifecycle.transition(self.one, "Past due", "synthetic", "Billing")
		with self.assertRaises(lifecycle.IllegalTransition):
			lifecycle.transition(self.one, "Suspended", "synthetic: too early", "Platform Admin")

	def test_archive_waits_for_the_export_window(self):
		lifecycle.cancel(self.one, "synthetic", "Clinic")
		with self.assertRaises(lifecycle.IllegalTransition):
			lifecycle.transition(self.one, "Archived", "synthetic: too early", "Platform Admin")
		self.assertTrue(lifecycle.can(self.one, "export"))

	def test_payment_helpers(self):
		self.assertEqual(lifecycle.payment_failed(self.one, "synthetic").to_status, "Past due")
		self.assertIsNone(lifecycle.payment_failed(self.one, "synthetic retry"))
		grace_end = account(self.one).grace_ends_on
		self.assertEqual(lifecycle.payment_succeeded(self.one, "synthetic").to_status, "Active")
		self.assertIsNone(lifecycle.payment_succeeded(self.one, "synthetic retry"))
		self.assertEqual(lifecycle.payment_failed(self.one, "synthetic").to_status, "Past due")
		with freeze_time(add_days(grace_end, 30)):
			lifecycle.daily()
			self.assertEqual(lifecycle.status_of(self.one), "Suspended")
			self.assertIsNone(lifecycle.payment_failed(self.one, "synthetic: still failing"))
			self.assertEqual(lifecycle.status_of(self.one), "Suspended")
			self.assertEqual(lifecycle.payment_succeeded(self.one, "synthetic").to_status, "Active")
		lifecycle.cancel(self.one, "synthetic", "Clinic")
		with self.assertRaises(lifecycle.IllegalTransition):
			lifecycle.payment_succeeded(self.one, "synthetic: late payment")
		self.assertIsNone(lifecycle.payment_failed(self.one, "synthetic"))


class TestConcurrency(IntegrationTestCase):
	"""Two database connections, so a change committed by another request is really concurrent.
	The account must be committed for the second connection to see it; tearDown removes it."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.company = make_company("Lifecycle Concurrency Clinic (Test)", "LCCT")

	def setUp(self):
		new_account(self.company)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the second connection must see it

	def tearDown(self):
		with self.primary_connection():
			frappe.db.rollback()
		frappe.db.delete("Clinic Lifecycle Event", {"company": self.company})
		frappe.db.delete("Clinic Data Export", {"company": self.company})  # queued by a committed cancel
		frappe.db.delete("Clinic Account", {"company": self.company})
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- undo the committed set-up
		frappe.clear_document_cache("Clinic Account", self.company)

	@timeout(20, "the lifecycle's row lock wasn't released")
	def test_transition_decides_on_the_committed_status_not_a_stale_snapshot(self):
		with self.primary_connection():
			# this request has read the account (its snapshot says Trial) ...
			self.assertEqual(frappe.db.get_value("Clinic Account", self.company, "status"), "Trial")
		with self.secondary_connection():
			# ... and another request cancels the clinic and commits
			lifecycle.cancel(self.company, "synthetic: cancelled elsewhere", "Clinic")
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the concurrent request
		frappe.clear_document_cache("Clinic Account", self.company)
		with self.primary_connection():
			# Trial -> Past due is allowed; Cancelled -> Past due isn't. The row lock reads the latest
			# committed status (IllegalTransition), or, with MariaDB's snapshot isolation (on by
			# default since 11.6), refuses to read a row changed since this transaction's snapshot
			# (QueryDeadlockError, error 1020). Either way the stale Trial can't decide.
			with self.assertRaises((lifecycle.IllegalTransition, frappe.QueryDeadlockError)):
				lifecycle.transition(self.company, "Past due", "synthetic", "Billing")
			frappe.db.rollback()
			frappe.clear_document_cache("Clinic Account", self.company)
			self.assertIsNone(
				lifecycle.transition(self.company, "Active", "synthetic", "Billing", expected_from="Trial")
			)
			self.assertEqual(lifecycle.status_of(self.company), "Cancelled")
			self.assertFalse(
				frappe.db.exists("Clinic Lifecycle Event", {"company": self.company, "to_status": "Past due"})
			)

	@timeout(20, "the lifecycle's row lock wasn't released")
	def test_transition_holds_the_row_lock_until_the_transaction_ends(self):
		with self.primary_connection():
			lifecycle.transition(self.company, "Active", "synthetic", "Billing")
		with self.secondary_connection(), self.assertRaises(frappe.QueryTimeoutError):
			frappe.db.get_value("Clinic Account", self.company, "status", for_update=True, wait=False)


# --- US1: the lifecycle is the only way ----------------------------------------------------------


class TestGuard(LifecycleTestCase):
	def test_direct_status_edit_is_refused_even_for_administrator(self):
		doc = account(self.one)
		doc.status = "Archived"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		self.assertEqual(lifecycle.status_of(self.one), "Trial")

	def test_direct_date_edit_is_refused(self):
		for field in ("trial_ends_on", "grace_ends_on", "purge_due_on", "purged_on"):
			doc = account(self.one)
			doc.set(field, "2020-01-01")
			with self.subTest(field=field), self.assertRaises(frappe.PermissionError):
				doc.save()

	def test_db_set_of_lifecycle_fields_is_refused(self):
		doc = account(self.one)
		field = "status"  # held in a variable: Semgrep can't see it, the controller can
		for fieldname, value in ((field, "Archived"), ({"purge_due_on": "2020-01-01"}, None)):
			with self.subTest(fieldname=fieldname), self.assertRaises(frappe.PermissionError):
				doc.db_set(fieldname, value)
		self.assertEqual(lifecycle.status_of(self.one), "Trial")
		self.assertIsNone(account(self.one).purge_due_on)
		doc.db_set("clinic_name", "Renamed by db_set")
		self.assertEqual(account(self.one).clinic_name, "Renamed by db_set")

	def test_rest_set_value_is_refused(self):
		import frappe.client

		with set_user(self.f.platform), self.assertRaises(frappe.PermissionError):
			frappe.client.set_value("Clinic Account", self.one, "status", "Active")

	def test_desk_save_with_unchanged_lifecycle_fields_is_allowed(self):
		"""A form or REST save sends dates as strings and empty values as "" or None."""
		import frappe.client

		lifecycle.payment_failed(self.one, "synthetic")
		values = account(self.one).as_dict(convert_dates_to_str=True)
		values.update({f: "" for f in lifecycle.DATE_FIELDS if not values.get(f)})
		values["clinic_name"] = "Renamed through the desk"
		with set_user(self.f.platform):
			frappe.client.save(values)
		self.assertEqual(account(self.one).clinic_name, "Renamed through the desk")
		self.assertEqual(lifecycle.status_of(self.one), "Past due")

	def test_form_offers_only_allowed_next_statuses(self):
		doc = account(self.one)
		doc.run_method("onload")
		self.assertEqual(set(doc.get_onload().allowed_next), EXPECTED_TRANSITIONS["Trial"])

	def test_other_fields_stay_editable(self):
		doc = account(self.one)
		doc.clinic_name = "Renamed synthetic clinic"
		doc.save()
		self.assertEqual(account(self.one).clinic_name, "Renamed synthetic clinic")

	def test_events_are_append_only(self):
		row = frappe.get_doc("Clinic Lifecycle Event", events(self.one)[0].name)
		row.reason = "rewritten"
		with self.assertRaises(frappe.PermissionError):
			row.save()
		with self.assertRaises(frappe.PermissionError):
			row.delete()

	def test_events_are_recorded_only_by_the_lifecycle_with_server_time(self):
		backdated = {
			"doctype": "Clinic Lifecycle Event",
			"company": self.one,
			"event": "Purge notice",
			"to_status": "Cancelled",
			"reason": "synthetic: backdated",
			"source": "Scheduler",
			"notice_days": 7,
			"timestamp": "2020-01-01 00:00:00",
		}
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(backdated).insert(ignore_permissions=True)
		with freeze_time("2031-05-04 10:00:00"):
			row = lifecycle._record(self.one, "Transition", "Trial", "Trial", "synthetic", "Billing")
		self.assertEqual(
			str(frappe.db.get_value("Clinic Lifecycle Event", row.name, "timestamp")), "2031-05-04 10:00:00"
		)

	def test_new_doctypes_are_platform_scoped(self):
		from clinic_network import scope

		for doctype in ("Clinic Lifecycle Event", "Clinic Lifecycle Settings"):
			self.assertEqual(scope.scope_of(doctype), scope.PLATFORM_SCOPE, doctype)
		self.assertEqual(scope.query_conditions(self.f.A.staff, "Clinic Lifecycle Event"), "1=0")


class TestChangeStatusEndpoint(LifecycleTestCase):
	def call(self, user, status="Active", expected_from="Trial"):
		with set_user(user):
			return lifecycle.change_status(self.one, status, "synthetic: by hand", expected_from)

	def test_clinic_staff_and_billing_users_are_refused(self):
		for user in (self.f.A.staff, BILLING_USER, "Guest"):
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				self.call(user)
		self.assertEqual(lifecycle.status_of(self.one), "Trial")

	def test_platform_admin_can_change_along_allowed_paths(self):
		self.call(self.f.platform)
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertEqual(events(self.one)[-1].source, "Platform Admin")
		with self.assertRaises(lifecycle.IllegalTransition):
			self.call(self.f.platform, "Archived", expected_from="Active")

	def test_endpoint_is_whitelisted(self):
		self.assertIn(lifecycle.change_status, frappe.whitelisted)

	def test_admin_acting_on_a_stale_form_is_refused(self):
		"""The admin opened the form while the clinic was Trial; it paid before they clicked Cancel."""
		lifecycle.payment_succeeded(self.one, "synthetic: paid")
		before = len(events(self.one))
		with self.assertRaises(lifecycle.StaleStatus):
			self.call(self.f.platform, "Cancelled", expected_from="Trial")
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertEqual(len(events(self.one)), before)
		with self.assertRaises(frappe.ValidationError):
			self.call(self.f.platform, "Cancelled", expected_from="Payed")


# --- US3: capabilities and listeners -------------------------------------------------------------


class TestCapabilities(LifecycleTestCase):
	def test_matrix_matches_spec(self):
		self.assertEqual(list(lifecycle.CAPABILITIES), CAPABILITIES)
		for status in STATUSES:
			with self.subTest(status=status):
				put_in(self.one, status)
				self.assertEqual(lifecycle.status_of(self.one), status)
				expected = {c: c in EXPECTED_CAPABILITIES[status] for c in CAPABILITIES}
				self.assertEqual(lifecycle.capabilities(self.one), expected)
				for capability in CAPABILITIES:
					self.assertEqual(lifecycle.can(self.one, capability), expected[capability])

	def test_non_clinics_are_unrestricted(self):
		for company in (None, "", "No Such Clinic (Test)"):
			self.assertIsNone(lifecycle.status_of(company))
			self.assertTrue(all(lifecycle.can(company, c) for c in CAPABILITIES))

	def test_unknown_capability_raises(self):
		for company in (self.one, None):
			with self.assertRaises(ValueError):
				lifecycle.can(company, "delete_everything")


class TestListeners(LifecycleTestCase):
	def test_listener_sees_the_event_and_the_new_status(self):
		with listener("clinic_network.tests.test_lifecycle.recording_listener"):
			lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual(LISTENER_CALLS, [(self.one, "Active", "Active")])

	def test_listener_may_itself_change_a_status(self):
		new_account(self.two)
		NESTED[self.one] = self.two
		with listener("clinic_network.tests.test_lifecycle.nested_listener"):
			lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual((lifecycle.status_of(self.one), lifecycle.status_of(self.two)), ("Active", "Active"))

	def test_failing_listener_rolls_the_transition_back(self):
		FAIL_FOR.add(self.one)
		before = len(events(self.one))
		with listener("clinic_network.tests.test_lifecycle.failing_listener"):
			with self.assertRaises(frappe.ValidationError):
				lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual(lifecycle.status_of(self.one), "Trial")
		self.assertEqual(account(self.one).status, "Trial")
		self.assertEqual(len(events(self.one)), before)

	def test_rolled_back_transition_drops_its_after_commit_work(self):
		"""Frappe's rollback to a savepoint keeps db.after_commit: the lifecycle must drop what the
		undone transition queued, or its emails and jobs go out for a change that never happened."""
		FAIL_FOR.add(self.one)
		with (
			listener("clinic_network.tests.test_lifecycle.queueing_listener"),
			listener("clinic_network.tests.test_lifecycle.failing_listener"),
		):
			with self.assertRaises(frappe.ValidationError):
				lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual(queued_for(self.one), 0)
		self.assertEqual(realtime_for(self.one), 0)
		# the realtime queue still works afterwards (its flush is re-registered)
		frappe.publish_realtime("clinic_lifecycle_test", {"company": "probe"}, after_commit=True)
		self.assertIn(
			"flush_realtime_log", [getattr(f, "__name__", "") for f in frappe.db.after_commit._functions]
		)

	def test_committed_transition_keeps_its_after_commit_work(self):
		with listener("clinic_network.tests.test_lifecycle.queueing_listener"):
			lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual(queued_for(self.one), 1)
		self.assertEqual(realtime_for(self.one), 1)

	def test_work_queued_before_a_failed_transition_is_kept(self):
		frappe.db.after_commit.add(partial(side_effect, self.one))
		FAIL_FOR.add(self.one)
		with listener("clinic_network.tests.test_lifecycle.failing_listener"):
			with self.assertRaises(frappe.ValidationError):
				lifecycle.transition(self.one, "Active", "synthetic", "Billing")
		self.assertEqual(queued_for(self.one), 1)


# --- US2: the daily job --------------------------------------------------------------------------


class TestDailyJob(LifecycleTestCase):
	def test_daily_job_is_scheduled(self):
		self.assertIn("clinic_network.lifecycle.daily", frappe.get_hooks("scheduler_events")["daily"])

	def test_unpaid_trial_moves_to_past_due_not_suspended(self):
		trial_end = account(self.one).trial_ends_on
		with freeze_time(add_days(trial_end, -1)):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Trial")
		with freeze_time(trial_end):
			lifecycle.daily()
			self.assertEqual(lifecycle.status_of(self.one), "Past due")
			self.assertEqual(getdate(account(self.one).grace_ends_on), getdate(add_days(trial_end, 14)))
		self.assertEqual(events(self.one)[-1].source, "Scheduler")

	def test_failed_payment_goes_past_due_then_suspended_with_export(self):
		"""Spec 12, Phase 2: a failed payment moves the clinic through Past due to Suspended, with
		export still available (SC-002)."""
		lifecycle.payment_succeeded(self.one, "synthetic: first invoice paid")
		lifecycle.payment_failed(self.one, "synthetic: card declined")
		grace_end = account(self.one).grace_ends_on
		with freeze_time(add_days(grace_end, -1)):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Past due")
		self.assertTrue(lifecycle.can(self.one, "write"))
		with freeze_time(grace_end):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Suspended")
		self.assertEqual(getdate(account(self.one).suspended_on), getdate(grace_end))
		self.assertTrue(lifecycle.can(self.one, "export"))
		self.assertTrue(lifecycle.can(self.one, "read"))
		self.assertFalse(lifecycle.can(self.one, "create_appointments"))

	def test_suspended_clinic_is_never_cancelled_by_default(self):
		put_in(self.one, "Suspended")
		with freeze_time(add_days(today(), 3650)):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Suspended")

	def test_auto_cancel_when_configured(self):
		put_in(self.one, "Suspended")
		suspended_on = account(self.one).suspended_on
		with change_settings("Clinic Lifecycle Settings", cancel_after_suspended_days=60):
			with freeze_time(add_days(suspended_on, 59)):
				lifecycle.daily()
			self.assertEqual(lifecycle.status_of(self.one), "Suspended")
			with freeze_time(add_days(suspended_on, 60)):
				lifecycle.daily()
		doc = account(self.one)
		self.assertEqual(doc.status, "Cancelled")
		self.assertEqual(getdate(doc.purge_due_on), getdate(add_days(suspended_on, 150)))

	def test_purge_notices_once_each_then_archive(self):
		lifecycle.cancel(self.one, "synthetic", "Clinic")
		purge_due = account(self.one).purge_due_on
		self.assertEqual([e.notice_days for e in events(self.one, event="Purge notice")], [90])
		for day in (-31, -30, -30, -8, -7, -7, -1):
			with freeze_time(add_days(purge_due, day)):
				lifecycle.daily()
		self.assertEqual([e.notice_days for e in events(self.one, event="Purge notice")], [90, 30, 7])
		self.assertEqual(lifecycle.status_of(self.one), "Cancelled")
		self.assertFalse(lifecycle.purge_allowed(self.one))
		with freeze_time(purge_due):
			lifecycle.daily()
			self.assertEqual(lifecycle.status_of(self.one), "Archived")
			self.assertEqual(getdate(account(self.one).archived_on), getdate(purge_due))
			self.assertFalse(any(lifecycle.capabilities(self.one).values()))
			self.assertTrue(lifecycle.purge_allowed(self.one))

	def test_late_notice_postpones_purge_never_brings_it_forward(self):
		lifecycle.cancel(self.one, "synthetic", "Clinic")
		purge_due = getdate(account(self.one).purge_due_on)
		late = add_days(purge_due, -20)  # the 30-day notice is 10 days late
		with freeze_time(late):
			lifecycle.daily()
		doc = account(self.one)
		self.assertEqual(getdate(doc.purge_due_on), getdate(add_days(late, 30)))
		self.assertEqual(getdate(doc.purge_notice_7_on), getdate(add_days(late, 23)))
		with freeze_time(purge_due):  # the original date: too early now
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Cancelled")
		# a scheduler that skips straight to the new purge date still gives 7 days' notice
		with freeze_time(add_days(late, 30)):
			lifecycle.daily()
			self.assertEqual(lifecycle.status_of(self.one), "Cancelled")
			self.assertEqual([e.notice_days for e in events(self.one, event="Purge notice")], [90, 30, 7])
			self.assertEqual(getdate(account(self.one).purge_due_on), getdate(add_days(late, 37)))
		with freeze_time(add_days(late, 37)):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Archived")

	def test_running_twice_changes_nothing(self):
		lifecycle.payment_failed(self.one, "synthetic")
		with freeze_time(add_days(today(), 14)):
			lifecycle.daily()
			before = len(events(self.one))
			lifecycle.daily()
		self.assertEqual(len(events(self.one)), before)
		self.assertEqual(lifecycle.status_of(self.one), "Suspended")

	def stale_listing(self, status, company):
		"""The daily job's unlocked listing returns `company` for `status`, as if read just before
		the clinic changed status in another transaction."""
		real = lifecycle._accounts

		def accounts(wanted, **filters):
			return [company] if wanted == status else real(wanted, **filters)

		return patch.object(lifecycle, "_accounts", side_effect=accounts)

	def test_trial_that_paid_after_the_listing_is_left_alone(self):
		trial_end = account(self.one).trial_ends_on
		lifecycle.payment_succeeded(self.one, "synthetic: paid on the last day")
		before = len(events(self.one))
		with freeze_time(trial_end), self.stale_listing("Trial", self.one):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertEqual(len(events(self.one)), before)

	def test_suspended_clinic_that_paid_after_the_listing_is_not_cancelled(self):
		put_in(self.one, "Suspended")
		suspended_on = account(self.one).suspended_on
		lifecycle.payment_succeeded(self.one, "synthetic: paid")
		with change_settings("Clinic Lifecycle Settings", cancel_after_suspended_days=30):
			with freeze_time(add_days(suspended_on, 30)), self.stale_listing("Suspended", self.one):
				lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Active")
		self.assertFalse(events(self.one, to_status="Cancelled"))

	def test_trial_whose_end_moved_after_the_listing_is_left_alone(self):
		with freeze_time(add_days(today(), 1)), self.stale_listing("Trial", self.one):
			lifecycle.daily()  # trial_ends_on is 30 days away: the re-check under the lock says no
		self.assertEqual(lifecycle.status_of(self.one), "Trial")

	def test_reactivated_clinic_gets_no_purge_notices(self):
		lifecycle.cancel(self.one, "synthetic", "Clinic")
		purge_due = account(self.one).purge_due_on
		lifecycle.transition(self.one, "Active", "synthetic: reactivated", "Platform Admin")
		with (
			freeze_time(add_days(purge_due, -30)),
			self.stale_listing(["in", ("Cancelled", "Archived")], self.one),
		):
			lifecycle.daily()
		self.assertEqual([e.notice_days for e in events(self.one, event="Purge notice")], [90])
		self.assertEqual(lifecycle.status_of(self.one), "Active")

	def past_due_listing(self, *companies):
		"""The daily job's Past due listing is exactly `companies`, in that order (other listings
		empty), so the commits can be counted."""

		def accounts(wanted, **filters):
			return list(companies) if wanted == "Past due" else []

		return patch.object(lifecycle, "_accounts", side_effect=accounts)

	def test_each_account_is_committed_on_its_own(self):
		new_account(self.two)
		for company in (self.one, self.two):
			lifecycle.payment_failed(company, "synthetic")
		FAIL_FOR.add(self.one)
		with (
			listener("clinic_network.tests.test_lifecycle.failing_listener"),
			freeze_time(add_days(today(), 14)),
			self.past_due_listing(self.one, self.two),
		):
			lifecycle.daily()
		# one commit per account, in order: after the failing account (nothing changed yet), then
		# after the other one (its change). A single commit at the end would leave one entry.
		self.assertEqual(
			[(c[self.one], c[self.two]) for c in COMMITS],
			[("Past due", "Past due"), ("Past due", "Suspended")],
		)

	def test_one_failing_account_does_not_stop_the_others(self):
		new_account(self.two)
		for company in (self.one, self.two):
			lifecycle.payment_failed(company, "synthetic")
		FAIL_FOR.add(self.one)
		logged_before = {company: set(error_logs(company)) for company in (self.one, self.two)}
		with listener("clinic_network.tests.test_lifecycle.failing_listener"):
			with freeze_time(add_days(today(), 14)):
				lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.one), "Past due")
		self.assertEqual(lifecycle.status_of(self.two), "Suspended")
		new_logs = {company: set(error_logs(company)) - logged_before[company] for company in logged_before}
		self.assertEqual(len(new_logs[self.one]), 1, "one new Error Log for the failing clinic")
		self.assertFalse(new_logs[self.two], "none for the other one")

	def test_failed_account_sends_nothing_and_the_others_still_do(self):
		"""The daily job commits after a failed account: its undone transition must not send the
		emails and jobs its listeners queued (and again on every retry)."""
		new_account(self.two)
		for company in (self.one, self.two):
			lifecycle.payment_failed(company, "synthetic")
		FAIL_FOR.add(self.one)
		with (
			listener("clinic_network.tests.test_lifecycle.queueing_listener"),
			listener("clinic_network.tests.test_lifecycle.failing_listener"),
			freeze_time(add_days(today(), 14)),
			self.past_due_listing(self.one, self.two),
		):
			lifecycle.daily()
		self.assertEqual((queued_for(self.one), realtime_for(self.one)), (0, 0))
		self.assertEqual((queued_for(self.two), realtime_for(self.two)), (1, 1))

	def lost_for(self, company, rolled_back):
		"""The daily step for `company` loses the database transaction (a deadlock)."""
		real = lifecycle._when_due

		def when_due(target, *args):
			if target == company:
				raise transaction.TransactionLost(rolled_back=rolled_back)
			return real(target, *args)

		return patch.object(lifecycle, "_when_due", side_effect=when_due)

	def test_lost_transaction_that_was_rolled_back_costs_one_account(self):
		"""Outside a doc event atomic() rolls the whole transaction back: it held only this account's
		step (the previous account was committed), so the job logs it and goes on."""
		new_account(self.two)
		for company in (self.one, self.two):
			lifecycle.payment_failed(company, "synthetic")
		logged_before = set(error_logs(self.one))
		with (
			freeze_time(add_days(today(), 14)),
			self.past_due_listing(self.one, self.two),
			self.lost_for(self.one, rolled_back=True),
		):
			lifecycle.daily()
		self.assertEqual(lifecycle.status_of(self.two), "Suspended")
		self.assertEqual(len(set(error_logs(self.one)) - logged_before), 1)

	def test_lost_transaction_that_could_not_be_rolled_back_stops_the_job(self):
		"""Nothing can be committed on a transaction the server discarded and nobody rolled back.
		Out of a doc event atomic() rolls back itself, so that is a dead connection: even the full
		rollback fails."""
		new_account(self.two)
		for company in (self.one, self.two):
			lifecycle.payment_failed(company, "synthetic")
		real_rollback = frappe.db.rollback

		def rollback(*args, **kwargs):
			if kwargs.get("save_point"):
				return real_rollback(*args, **kwargs)
			raise ConnectionError("synthetic: connection lost")

		with (
			freeze_time(add_days(today(), 14)),
			self.past_due_listing(self.one, self.two),
			self.lost_for(self.one, rolled_back=False),
			patch.object(frappe.db, "rollback", side_effect=rollback),
			self.assertRaises(transaction.TransactionLost),
		):
			lifecycle.daily()
		self.assertEqual(COMMITS, [], "nothing committed after the lost transaction")


def error_logs(company) -> list[str]:
	return frappe.get_all(
		"Error Log",
		filters={"reference_doctype": "Clinic Account", "reference_name": company},
		pluck="name",
	)


# --- purge hand-over ------------------------------------------------------------------------------


class TestPurgeHandOver(LifecycleTestCase):
	def test_mark_purged_only_when_archived_and_due(self):
		for status in ("Trial", "Active", "Suspended", "Cancelled"):
			with self.subTest(status=status):
				put_in(self.one, status)
				self.assertFalse(lifecycle.purge_allowed(self.one))
				with self.assertRaises(lifecycle.IllegalTransition):
					lifecycle.mark_purged(self.one, "synthetic")
		put_in(self.one, "Archived")
		with freeze_time(account(self.one).purge_due_on):
			event = lifecycle.mark_purged(self.one, "synthetic: purged by the purge job")
		self.assertEqual(event.event, "Purged")
		self.assertTrue(account(self.one).purged_on)
		self.assertEqual(lifecycle.status_of(self.one), "Archived")
		with self.assertRaises(lifecycle.IllegalTransition):
			lifecycle.mark_purged(self.one, "synthetic: twice")


def as_before_the_lifecycle(company, status, **values):
	"""An account as it was before the lifecycle: a status and no lifecycle dates."""
	frappe.db.set_value(
		"Clinic Account",
		company,
		{"status": status, **{f: None for f in lifecycle.LIFECYCLE_FIELDS if f != "status"}, **values},
	)


class TestPurgeNeedsNotices(LifecycleTestCase):
	def test_archived_account_from_before_the_lifecycle_keeps_its_export_window(self):
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch_module

		as_before_the_lifecycle(self.one, "Archived")
		patch_module.backfill(account(self.one))
		self.assertEqual(lifecycle.status_of(self.one), "Cancelled")
		self.assertTrue(lifecycle.can(self.one, "export"))
		purge_due = account(self.one).purge_due_on
		self.assertEqual(getdate(purge_due), getdate(add_days(today(), 90)))
		with freeze_time(purge_due):
			self.assertFalse(lifecycle.purge_allowed(self.one))
		for day in (-30, -7, 0):
			with freeze_time(add_days(purge_due, day)):
				lifecycle.daily()
		self.assertEqual([e.notice_days for e in events(self.one, event="Purge notice")], [90, 30, 7])
		with freeze_time(purge_due):
			self.assertEqual(lifecycle.status_of(self.one), "Archived")
			self.assertTrue(lifecycle.purge_allowed(self.one))

	def test_cancelled_account_without_a_cancellation_date_gets_no_notices(self):
		put_in(self.one, "Cancelled")
		purge_due = account(self.one).purge_due_on
		frappe.db.delete("Clinic Lifecycle Event", {"company": self.one, "to_status": "Cancelled"})
		frappe.db.set_value("Clinic Account", self.one, "cancelled_on", None)
		frappe.clear_document_cache("Clinic Account", self.one)
		for day in (-30, -29, 0):
			with freeze_time(add_days(purge_due, day)):
				lifecycle.daily()
				self.assertFalse(lifecycle.purge_allowed(self.one))
		self.assertFalse(events(self.one, event="Purge notice"), "no fresh notice cycle every day")
		self.assertEqual(lifecycle.status_of(self.one), "Cancelled")
		self.assertTrue(
			frappe.db.exists("Error Log", {"method": ["like", f"%daily job failed for {self.one}%"]})
		)

	def test_purge_waits_for_the_seven_day_notice_to_age(self):
		put_in(self.one, "Archived")
		purge_due = account(self.one).purge_due_on
		frappe.db.delete("Clinic Lifecycle Event", {"company": self.one, "notice_days": 7})
		with freeze_time(purge_due):
			self.assertFalse(lifecycle.purge_allowed(self.one))
			with self.assertRaises(lifecycle.IllegalTransition):
				lifecycle.mark_purged(self.one, "synthetic")


class TestPatch(LifecycleTestCase):
	def test_existing_accounts_get_the_dates_of_their_status_from_today(self):
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch

		for status, field, days in (
			("Trial", "trial_ends_on", 30),
			("Past due", "grace_ends_on", 14),
			("Suspended", "suspended_on", 0),
			("Cancelled", "purge_due_on", 90),
			("Archived", "purge_due_on", 90),
		):
			with self.subTest(status=status):
				new_account(self.one)
				as_before_the_lifecycle(self.one, status)
				self.assertTrue(patch.backfill(account(self.one)))
				doc = account(self.one)
				# an archived clinic that was never purged gets its export window (decision D10)
				self.assertEqual(doc.status, "Cancelled" if status == "Archived" else status)
				self.assertTrue(doc.status_since)
				self.assertEqual(getdate(doc.get(field)), getdate(add_days(today(), days)))
				self.assertEqual(
					events(self.one)[-1 if status not in ("Cancelled", "Archived") else -2].source,
					"Migration",
				)
				self.assertFalse(patch.backfill(account(self.one)), "a second run changes nothing")

	def test_suspended_account_gets_its_past_due_dates(self):
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch

		as_before_the_lifecycle(self.one, "Suspended")
		patch.backfill(account(self.one))
		doc = account(self.one)
		for field in lifecycle.STATE_FIELDS["Suspended"]:
			self.assertTrue(doc.get(field), field)
		# as if its grace period had just ended
		self.assertEqual(getdate(doc.grace_ends_on), getdate(today()))
		self.assertEqual(getdate(doc.past_due_since), getdate(add_days(today(), -14)))

	def test_unchanged_status_is_recorded_as_a_backfill_not_a_transition(self):
		"""A listener reacting to Transition events (billing, the contract's example) must not fire
		for a clinic that only got its dates."""
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch

		for status in ("Trial", "Past due", "Suspended", "Cancelled"):
			with self.subTest(status=status):
				new_account(self.one)
				as_before_the_lifecycle(self.one, status)
				before = len(events(self.one))
				patch.backfill(account(self.one))
				added = events(self.one)[before:]
				self.assertEqual(added[0].event, "Backfill")
				self.assertEqual((added[0].from_status, added[0].to_status), (status, status))
				self.assertFalse([e for e in added if e.event == "Transition"])

	def test_archived_and_not_purged_is_a_real_transition_to_cancelled(self):
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch

		as_before_the_lifecycle(self.one, "Archived")
		before = len(events(self.one))
		patch.backfill(account(self.one))
		added = events(self.one)[before:]
		self.assertEqual(
			[(e.event, e.from_status, e.to_status, e.notice_days or 0) for e in added],
			[("Transition", "Archived", "Cancelled", 0), ("Purge notice", "Cancelled", "Cancelled", 90)],
		)

	def test_archived_and_already_purged_stays_archived(self):
		"""Its data is gone: no export window, no purge date, no purge notice."""
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates as patch

		as_before_the_lifecycle(self.one, "Archived", purged_on="2026-01-15")
		before = len(events(self.one))
		self.assertTrue(patch.backfill(account(self.one)))
		doc = account(self.one)
		self.assertEqual((doc.status, str(doc.purged_on)), ("Archived", "2026-01-15"))
		self.assertTrue(doc.status_since)
		for field in lifecycle.DATE_FIELDS:
			if field != "purged_on":
				self.assertIsNone(doc.get(field), field)
		added = events(self.one)[before:]
		self.assertEqual([(e.event, e.to_status) for e in added], [("Backfill", "Archived")])
		self.assertFalse(lifecycle.purge_allowed(self.one))
		self.assertFalse(patch.backfill(account(self.one)), "a second run changes nothing")


class TestPatchCorrections(LifecycleTestCase):
	"""For sites that ran the first version of the lifecycle-dates patch."""

	def correct(self):
		from clinic_network.patches.v2_0 import clinic_account_lifecycle_dates_corrections as patch

		return patch.correct(account(self.one))

	def test_purged_clinic_loses_the_dates_the_first_patch_gave_it(self):
		as_before_the_lifecycle(
			self.one,
			"Archived",
			purged_on="2026-01-15",
			status_since="2026-11-29 01:00:00",
			cancelled_on=today(),
			purge_due_on=add_days(today(), 90),
			purge_notice_30_on=add_days(today(), 60),
			purge_notice_7_on=add_days(today(), 83),
			archived_on=today(),
		)
		before = len(events(self.one))
		self.assertTrue(self.correct())
		doc = account(self.one)
		self.assertEqual(str(doc.purged_on), "2026-01-15")
		for field in lifecycle.DATE_FIELDS:
			if field != "purged_on":
				self.assertIsNone(doc.get(field), field)
		self.assertEqual([e.event for e in events(self.one)[before:]], ["Backfill"])
		self.assertFalse(self.correct(), "a second run changes nothing")

	def test_suspended_clinic_gets_the_past_due_dates(self):
		suspended_on = add_days(today(), -3)
		as_before_the_lifecycle(
			self.one, "Suspended", status_since="2026-11-29 01:00:00", suspended_on=suspended_on
		)
		self.assertTrue(self.correct())
		doc = account(self.one)
		self.assertEqual(getdate(doc.grace_ends_on), getdate(suspended_on))
		self.assertEqual(getdate(doc.past_due_since), getdate(add_days(suspended_on, -14)))
		self.assertFalse(self.correct())

	def test_accounts_the_lifecycle_moved_are_left_alone(self):
		for status in ("Suspended", "Archived"):
			with self.subTest(status=status):
				put_in(self.one, status)
				if status == "Archived":
					with freeze_time(account(self.one).purge_due_on):
						lifecycle.mark_purged(self.one, "synthetic: purged")
				self.assertFalse(self.correct())
