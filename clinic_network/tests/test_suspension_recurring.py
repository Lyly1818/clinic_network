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
from frappe.utils import today

from clinic_network.tests.suspension_harness import make_clinic_s, put_in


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
