"""Changing a clinic's plan (A1b; specs/034-solo-plans/a1b-change-plan.md; spec 3.5, 3.6).

Moving up is at once; moving down waits for the end of the paid period; a move to a free plan
from Past due or Suspended makes the clinic Active and cancels its Subscription.
"""

from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import freeze_time
from frappe.utils import add_days, flt, getdate, today

from clinic_network import api, billing, lifecycle
from clinic_network.billing import plan_change, plans, portal
from clinic_network.tests.test_billing import (
	ClinicAdminCase,
	disable_billing,
	invoices,
	pay,
	plan_row,
	profile,
	set_plan,
	status,
)
from clinic_network.tests.test_billing_plans import profile_clinic

SYNC = "clinic_network.billing.sync_plan"


def account(company):
	frappe.clear_document_cache("Clinic Account", company)
	return frappe.get_doc("Clinic Account", company)


def subscription(company):
	return frappe.get_doc("Subscription", profile(company).subscription)


def plan_of(sub) -> str:
	return sub.plans[0].plan


def row_plan(code: str) -> str:
	frappe.clear_document_cache("Clinic Billing Settings")
	return plan_row(frappe.get_doc("Clinic Billing Settings"), code).subscription_plan


class PlanChangeCase(ClinicAdminCase):
	def setUp(self):
		super().setUp()
		set_plan("Practice", monthly_price=10, currency="USD", on_sale=1)
		plans.clear_feature_cache()  # billing._commit (daily steps) is replaced by BillingTestCase
		for inv in invoices(self.f.A.company, outstanding_amount=[">", 0]):
			pay(self.f.A.company, inv.name)  # clinic A is paid up: only the tests' own debt counts

	def change(self, company, code):
		"""The internal change, with its queued Subscription work run straight after."""
		with patch("frappe.enqueue") as enqueue:
			result = plan_change.change_plan(company, code)
		queued = [c for c in enqueue.call_args_list if c.args and c.args[0] == SYNC]
		self.assertEqual(len(queued), 1, "every change queues the Subscription work once")
		self.assertTrue(queued[0].kwargs["enqueue_after_commit"])
		billing.sync_plan(company)
		plans.clear_feature_cache()
		return result


class TestMovingUp(PlanChangeCase):
	def test_profile_to_practice_is_at_once(self):
		a = self.f.A.company
		profile_clinic(a)
		self.assertFalse(api.has_feature(a, "reminders"))
		result = self.change(a, "Practice")
		self.assertEqual(
			result, {"plan_code": "Practice", "pending_plan_code": None, "plan_changes_on": None}
		)
		self.assertTrue(api.has_feature(a, "reminders"))  # at once (Change 1 acceptance)
		sub = subscription(a)
		self.assertEqual(plan_of(sub), row_plan("Practice"))
		customer = frappe.db.get_value("Clinic Account", a, "customer")
		self.assertEqual(frappe.db.get_value("Customer", customer, "default_currency"), "USD")
		self.assertTrue(profile(a).gateway_customer)

	def test_a_move_up_switches_the_running_subscription_from_the_next_invoice(self):
		a = self.f.A.company
		set_plan("Practice", monthly_price=40)
		before = subscription(a)
		paid = [inv.name for inv in invoices(a)]
		self.change(a, "Practice")
		sub = subscription(a)
		self.assertEqual(sub.name, before.name)  # switched, not replaced
		self.assertEqual(plan_of(sub), row_plan("Practice"))
		self.assertEqual([inv.name for inv in invoices(a)], paid)  # the invoiced period isn't re-billed

	def test_a_move_up_drops_a_pending_move_down(self):
		a = self.f.A.company
		self.change(a, "Profile")  # down: pending
		self.assertEqual(account(a).pending_plan_code, "Profile")
		set_plan("Practice", monthly_price=40)
		self.change(a, "Practice")  # up: at once
		doc = account(a)
		self.assertEqual(
			(doc.plan_code, doc.pending_plan_code, doc.plan_changes_on), ("Practice", None, None)
		)

	def test_choosing_the_current_plan_drops_a_pending_move(self):
		a = self.f.A.company
		self.change(a, "Practice")  # down: pending
		self.assertEqual(account(a).pending_plan_code, "Practice")
		self.change(a, "Clinic")
		doc = account(a)
		self.assertEqual((doc.plan_code, doc.pending_plan_code, doc.plan_changes_on), ("Clinic", None, None))

	def test_paid_plans_need_billing_on(self):
		a = self.f.A.company
		profile_clinic(a)
		disable_billing()
		with self.assertRaisesRegex(frappe.ValidationError, "aren't available"):
			plan_change.change_plan(a, "Practice")
		self.assertEqual(account(a).plan_code, "Profile")


class TestMovingDown(PlanChangeCase):
	def test_a_cheaper_plan_waits_for_the_paid_periods_last_day(self):
		a = self.f.A.company
		sub = subscription(a)
		last_paid_day = getdate(add_days(sub.current_invoice_start, -1))
		self.assertGreater(last_paid_day, getdate(today()))
		result = self.change(a, "Practice")
		self.assertEqual(result["pending_plan_code"], "Practice")
		self.assertEqual(getdate(result["plan_changes_on"]), last_paid_day)
		self.assertEqual(account(a).plan_code, "Clinic")  # until then
		self.assertEqual(plan_of(subscription(a)), row_plan("Clinic"))
		with freeze_time(add_days(last_paid_day, -1)):
			plan_change.daily()
		self.assertEqual(account(a).plan_code, "Clinic")  # not yet
		with freeze_time(last_paid_day):
			plan_change.daily()
		doc = account(a)
		self.assertEqual(
			(doc.plan_code, doc.pending_plan_code, doc.plan_changes_on), ("Practice", None, None)
		)
		self.assertEqual(plan_of(subscription(a)), row_plan("Practice"))
		# ERPNext invoices the next period, the day after, at Practice's price (review of #69, 3)
		next_day = add_days(last_paid_day, 1)
		with freeze_time(next_day):
			subscription(a).process(posting_date=next_day)
		[nxt] = invoices(a, from_date=next_day)
		self.assertEqual(nxt.grand_total, 10)

	def test_a_pending_target_that_now_costs_more_is_dropped(self):
		a = self.f.A.company
		result = self.change(a, "Practice")  # 10 < 25: pending
		set_plan("Practice", monthly_price=30)
		logs = frappe.db.count("Error Log")
		with freeze_time(result["plan_changes_on"]):
			plan_change.daily()
		doc = account(a)
		self.assertEqual((doc.plan_code, doc.pending_plan_code), ("Clinic", None))  # not without consent
		self.assertGreater(frappe.db.count("Error Log"), logs)

	def test_a_free_plan_waits_then_the_subscription_is_cancelled(self):
		a = self.f.A.company
		running = profile(a).subscription
		result = self.change(a, "Profile")
		self.assertEqual(result["pending_plan_code"], "Profile")
		self.assertNotEqual(frappe.db.get_value("Subscription", running, "status"), "Cancelled")
		with freeze_time(result["plan_changes_on"]):
			plan_change.daily()
		self.assertEqual(account(a).plan_code, "Profile")
		self.assertEqual(frappe.db.get_value("Subscription", running, "status"), "Cancelled")
		self.assertEqual(status(a), lifecycle.ACTIVE)

	def test_with_no_paid_period_ahead_it_is_at_once(self):
		a = self.f.A.company
		frappe.db.set_value("Subscription", profile(a).subscription, "status", "Cancelled")
		result = self.change(a, "Practice")
		self.assertEqual((result["plan_code"], result["pending_plan_code"]), ("Practice", None))

	def test_from_trial_to_a_free_plan_is_at_once_and_active(self):
		one = self.one
		from clinic_network.tests.test_billing import fresh_account

		fresh_account(one)  # Trial, 30 days, Subscription starting at the trial's end
		self.assertEqual(status(one), lifecycle.TRIAL)
		running = profile(one).subscription
		self.change(one, "Profile")
		self.assertEqual(account(one).plan_code, "Profile")
		self.assertEqual(status(one), lifecycle.ACTIVE)
		self.assertEqual(frappe.db.get_value("Subscription", running, "status"), "Cancelled")


class TestUnpaidClinics(PlanChangeCase):
	def test_past_due_to_a_free_plan_is_active_at_once_and_the_debt_is_left(self):
		a = self.f.A.company
		profile_clinic(a)
		self.change(a, "Practice")  # invoiced at once, not paid
		[unpaid] = invoices(a)
		lifecycle.payment_failed(a, "synthetic")
		self.assertEqual(status(a), lifecycle.PAST_DUE)
		running = profile(a).subscription
		self.change(a, "Profile")
		self.assertEqual(account(a).plan_code, "Profile")
		self.assertEqual(status(a), lifecycle.ACTIVE)
		self.assertEqual(frappe.db.get_value("Subscription", running, "status"), "Cancelled")
		self.assertGreater(flt(frappe.db.get_value("Sales Invoice", unpaid.name, "outstanding_amount")), 0)
		self.assertIsNone(billing.charge_invoice(unpaid.name))  # a person decides the old debt

	def test_the_free_and_paid_loop_is_closed(self):
		"""Review of #69, 1: up to Practice, fall behind, down to Profile, up again, without paying."""
		a = self.f.A.company
		profile_clinic(a)
		self.change(a, "Practice")
		lifecycle.payment_failed(a, "synthetic: no card")
		self.change(a, "Profile")
		self.assertEqual(status(a), lifecycle.ACTIVE)
		with self.assertRaisesRegex(frappe.ValidationError, "unpaid"):
			plan_change.change_plan(a, "Practice")
		self.assertFalse(api.has_feature(a, "reminders"))

	def test_suspended_to_a_free_plan_is_active_at_once_and_a_paid_plan_refused(self):
		a = self.f.A.company
		lifecycle.payment_failed(a, "synthetic")
		frappe.db.set_value("Clinic Account", a, "grace_ends_on", add_days(today(), -1))
		frappe.clear_document_cache("Clinic Account", a)
		lifecycle.transition(a, lifecycle.SUSPENDED, "synthetic", "Scheduler")
		with self.assertRaisesRegex(frappe.ValidationError, "unpaid"):
			plan_change.change_plan(a, "Practice")
		self.change(a, "Profile")
		self.assertEqual((account(a).plan_code, status(a)), ("Profile", lifecycle.ACTIVE))

	def test_a_clinic_that_falls_behind_with_a_free_move_pending(self):
		"""Review of #69, 2: asking again, or the move falling due, makes it Active."""
		a = self.f.A.company
		result = self.change(a, "Profile")  # pending
		lifecycle.payment_failed(a, "synthetic: a late failure")
		self.change(a, "Profile")  # asked again: at once now
		self.assertEqual((account(a).plan_code, status(a)), ("Profile", lifecycle.ACTIVE))
		self.assertIsNone(account(a).pending_plan_code)
		self.assertTrue(result["plan_changes_on"])

	def test_a_due_free_move_makes_a_clinic_that_fell_behind_active(self):
		a = self.f.A.company
		result = self.change(a, "Profile")  # pending
		lifecycle.payment_failed(a, "synthetic: a late failure")
		with freeze_time(result["plan_changes_on"]):
			plan_change.daily()
		self.assertEqual((account(a).plan_code, status(a)), ("Profile", lifecycle.ACTIVE))

	def test_past_due_to_a_paid_plan_is_refused(self):
		a = self.f.A.company
		lifecycle.payment_failed(a, "synthetic")
		with self.assertRaisesRegex(frappe.ValidationError, "unpaid"):
			plan_change.change_plan(a, "Practice")
		self.assertEqual(account(a).plan_code, "Clinic")


class TestRefusals(PlanChangeCase):
	def test_unknown_or_off_sale_plans(self):
		a = self.f.A.company
		with self.assertRaises(frappe.ValidationError):
			plan_change.change_plan(a, "Enterprise")
		set_plan("Practice", on_sale=0)
		with self.assertRaisesRegex(frappe.ValidationError, "isn't on sale"):
			plan_change.change_plan(a, "Practice")

	def test_a_cancelled_or_archived_clinic(self):
		a = self.f.A.company
		lifecycle.cancel(a, "synthetic", "Platform Admin")
		with self.assertRaisesRegex(frappe.ValidationError, "can't change its plan"):
			plan_change.change_plan(a, "Profile")
		frappe.db.set_value("Clinic Account", a, "status", lifecycle.ARCHIVED)
		frappe.clear_document_cache("Clinic Account", a)
		with self.assertRaisesRegex(frappe.ValidationError, "can't change its plan"):
			plan_change.change_plan(a, "Profile")

	def test_another_currency(self):
		a = self.f.A.company
		customer = frappe.db.get_value("Clinic Account", a, "customer")
		frappe.db.set_value("Customer", customer, "default_currency", "EUR")
		with self.assertRaisesRegex(frappe.ValidationError, "contact"):
			plan_change.change_plan(a, "Practice")

	def test_the_current_plan_changes_nothing(self):
		a = self.f.A.company
		with patch("frappe.enqueue"):
			result = plan_change.change_plan(a, "Clinic")
		self.assertEqual(result["plan_code"], "Clinic")
		self.assertEqual(plan_of(subscription(a)), row_plan("Clinic"))


class TestTheEndpoint(PlanChangeCase):
	def test_only_the_clinics_admin_for_their_own_clinic(self):
		for key, user in (
			("A", self.f.A.staff),
			("A", self.admin["B"]),
			("A", "Guest"),
			(None, self.f.platform),
		):
			with self.subTest(user=user), self.on_host(key, user), self.assertRaises(frappe.PermissionError):
				portal.change_plan("Practice")
		self.assertEqual(account(self.f.A.company).plan_code, "Clinic")
		with self.on_host("A", self.admin["A"]), self.assertRaises(TypeError):
			portal.change_plan("Practice", company=self.f.B.company)

	def test_the_admin_changes_their_plan(self):
		with self.on_host("A", self.admin["A"]), patch("frappe.enqueue"):
			result = portal.change_plan("Practice")
			overview = portal.overview()
			on_sale = portal.plans_on_sale()
		self.assertEqual(result["pending_plan_code"], "Practice")
		self.assertEqual(overview["pending_plan_code"], "Practice")
		self.assertEqual(overview["plan_code"], "Clinic")
		self.assertEqual({p["plan_code"] for p in on_sale}, {"Profile", "Practice", "Clinic"})
		practice = next(p for p in on_sale if p["plan_code"] == "Practice")
		self.assertEqual((practice["monthly_price"], practice["currency"]), (10, "USD"))
		self.assertIn("reminders", practice["features"])
		set_plan("Practice", on_sale=0)
		with self.on_host("A", self.admin["A"]):
			self.assertNotIn("Practice", {p["plan_code"] for p in portal.plans_on_sale()})


class TestDailyRepair(PlanChangeCase):
	def test_a_subscription_on_another_plan_is_switched(self):
		a = self.f.A.company
		frappe.db.set_value("Clinic Account", a, "plan_code", "Practice")  # a lost sync job
		frappe.clear_document_cache("Clinic Account", a)
		billing.daily()
		self.assertEqual(plan_of(subscription(a)), row_plan("Practice"))
