"""Recurring documents stop while a clinic can't write (wave 2 isolation review M2;
specs/030-suspension-recurring).

Frappe's scheduler runs Auto Repeat and ERPNext's Subscription processing as Administrator (access
class `all`), which the suspension checks don't restrict: an Auto Repeat set up while Active kept
creating and submitting Journal Entries after the clinic was Suspended.
"""

from unittest.mock import patch

import frappe
from frappe.automation.doctype.auto_repeat.auto_repeat import create_repeated_entries
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate, today

from clinic_network.tests.suspension_harness import make_clinic_s, put_in


def ensure_fiscal_year(company: str):
	"""A Fiscal Year holding today for `company`. ERPNext applies a year that lists companies only to
	those, so which year exists depended on the tests run before (CI of PR #50: "not in any active
	Fiscal Year for Clinic S")."""
	from erpnext.accounts.utils import FiscalYearError, get_fiscal_year

	try:
		get_fiscal_year(today(), company=company)
		return
	except FiscalYearError:
		pass
	year = getdate(today()).year
	frappe.get_doc(
		{
			"doctype": "Fiscal Year",
			"year": f"{year} {company}",
			"year_start_date": f"{year}-01-01",
			"year_end_date": f"{year}-12-31",
			"companies": [{"company": company}],
		}
	).insert()
	frappe.cache.delete_value("fiscal_years")


def journal_entry(company: str, abbr: str) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"company": company,
			"posting_date": today(),
			"user_remark": "synthetic recurring entry",
			"accounts": [
				{"account": f"Cash - {abbr}", "debit_in_account_currency": 1},
				{"account": f"Sales - {abbr}", "credit_in_account_currency": 1},
			],
		}
	).insert()
	doc.submit()
	return doc.name


class TestRecurringWhileSuspended(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.s = make_clinic_s()
		cls.abbr = frappe.db.get_value("Company", cls.s.company, "abbr")
		ensure_fiscal_year(cls.s.company)

	def tearDown(self):
		put_in(self.s.company, "Active")
		super().tearDown()

	def _auto_repeat(self) -> str:
		reference = journal_entry(self.s.company, self.abbr)
		return (
			frappe.get_doc(
				{
					"doctype": "Auto Repeat",
					"reference_doctype": "Journal Entry",
					"reference_document": reference,
					"frequency": "Daily",
					"start_date": today(),
					"submit_on_creation": 1,
				}
			)
			.insert()
			.name
		)

	def _run(self, auto_repeat: str) -> int:
		before = frappe.db.count("Journal Entry", {"company": self.s.company})
		frappe.db.set_value("Auto Repeat", auto_repeat, "next_schedule_date", today())
		create_repeated_entries([frappe._dict(name=auto_repeat)])
		return frappe.db.count("Journal Entry", {"company": self.s.company}) - before

	def test_auto_repeat_creates_nothing_for_a_clinic_that_cannot_write(self):
		auto_repeat = self._auto_repeat()
		for status in ("Suspended", "Cancelled"):
			with self.subTest(status=status):
				put_in(self.s.company, status)
				self.assertEqual(self._run(auto_repeat), 0)
				# the schedule moved on; the Auto Repeat stays enabled for reactivation
				self.assertFalse(frappe.db.get_value("Auto Repeat", auto_repeat, "disabled"))

	def test_auto_repeat_runs_for_an_active_clinic(self):
		auto_repeat = self._auto_repeat()
		put_in(self.s.company, "Active")
		self.assertEqual(self._run(auto_repeat), 1)

	def test_subscription_isnt_processed_for_a_clinic_that_cannot_write(self):
		from erpnext.accounts.doctype.subscription.subscription import Subscription

		doc = frappe.new_doc("Subscription")
		doc.company = self.s.company
		for status, runs in (("Suspended", False), ("Active", True)):
			with self.subTest(status=status), patch.object(Subscription, "process") as upstream:
				put_in(self.s.company, status)
				doc.process(today())
				self.assertEqual(upstream.called, runs)

	def test_subscription_without_a_company_uses_the_default_company(self):
		"""ERPNext invoices a Subscription with no `company` under the default company
		(`create_invoice`), so that is its clinic (PR #50 post-merge review L2)."""
		from erpnext.accounts.doctype.subscription.subscription import Subscription

		doc = frappe.new_doc("Subscription")
		self.assertFalse(doc.get("company"))
		for status, runs in (("Suspended", False), ("Cancelled", False), ("Active", True)):
			with (
				self.subTest(status=status),
				patch("erpnext.get_default_company", return_value=self.s.company),
				patch.object(Subscription, "process") as upstream,
			):
				put_in(self.s.company, status)
				doc.process(today())
				self.assertEqual(upstream.called, runs)

	def test_subscription_process_is_still_whitelisted(self):
		"""The form's "Fetch Subscription Updates" calls it (PR #50 review M2)."""
		frappe.new_doc("Subscription").is_whitelisted("process")


PSOA = "Process Statement Of Accounts"
PSOA_MODULE = "erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts"


class TestStatementsWhileSuspended(IntegrationTestCase):
	"""ERPNext's daily send_auto_email emails every Process Statement Of Accounts set to auto-email,
	listed as Administrator (PR #50 review M1)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.s = make_clinic_s()

	def tearDown(self):
		put_in(self.s.company, "Active")
		super().tearDown()

	def _statement(self) -> str:
		doc = frappe.new_doc(PSOA)
		doc.update(
			{
				"name": f"psoa-{frappe.generate_hash(length=8)}",
				"company": self.s.company,
				"report": "Accounts Receivable",
				"enable_auto_email": 1,
				"posting_date": today(),
			}
		)
		doc.db_insert()  # its validation needs customers and ledgers this test doesn't use
		return doc.name

	def _emailed(self) -> list[str]:
		"""Run send_auto_email as the scheduler does (PR #50 post-merge review H1): its Scheduled Job
		Type queues Frappe's run_scheduled_job wrapper, and the worker's execute_job sets
		frappe.local.job from what was queued. Only the queue, the commits and the mail are faked."""
		from erpnext.accounts.doctype.process_statement_of_accounts import process_statement_of_accounts
		from frappe.core.doctype.scheduled_job_type import scheduled_job_type
		from frappe.utils.background_jobs import execute_job

		def worker(method, queue=None, job_id=None, **kwargs):  # frappe.enqueue, then the worker
			execute_job(
				frappe.local.site, method, None, method, kwargs, user=frappe.session.user, is_async=False
			)

		statuses = []
		job_type = frappe.get_doc("Scheduled Job Type", {"method": f"{PSOA_MODULE}.send_auto_email"})
		with (
			patch.object(process_statement_of_accounts, "send_emails") as send,
			patch.object(scheduled_job_type, "enqueue", side_effect=worker),
			patch.object(scheduled_job_type.ScheduledJobType, "is_job_in_queue", return_value=False),
			patch.object(
				scheduled_job_type.ScheduledJobType,
				"log_status",
				autospec=True,
				side_effect=lambda _doc, status: statuses.append(status),
			),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback") as rollback,
			patch.object(frappe.local, "job", None, create=True),
		):
			self.assertTrue(job_type.enqueue(force=True))
		# the job ran to the end: a failure is caught and logged by run_scheduled_job, not raised
		self.assertEqual(statuses, ["Start", "Complete"])
		self.assertFalse(rollback.called)
		return [c.args[0] for c in send.call_args_list]

	def test_no_statements_for_a_clinic_that_cannot_write(self):
		statement = self._statement()
		for status in ("Suspended", "Cancelled"):
			with self.subTest(status=status):
				put_in(self.s.company, status)
				self.assertNotIn(statement, self._emailed())

	def test_statements_for_an_active_clinic(self):
		statement = self._statement()
		put_in(self.s.company, "Active")
		self.assertIn(statement, self._emailed())

	def test_the_desk_still_lists_them(self):
		statement = self._statement()
		put_in(self.s.company, "Suspended")
		self.assertEqual(frappe.get_list(PSOA, filters={"name": statement}, pluck="name"), [statement])
