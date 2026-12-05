"""Billing plans, `plan_code` and `api.has_feature` (A1a; specs/034-solo-plans, data-model.md,
ADR-005 §1-2; spec 3.5, 3.6, 3.7).

Solo therapists start on the free Profile plan; existing clinics stay on the $25 Clinic plan with
no change in behaviour (Change 1's regression criterion). A free plan is never billed and never
falls behind; features are read from the clinic's plan row.
"""

from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import set_user
from frappe.utils import getdate, today

from clinic_network import api, billing, lifecycle, tenancy
from clinic_network.billing import plans
from clinic_network.billing.gateway import TestGateway
from clinic_network.patches.v2_0 import billing_plans as patch_billing_plans
from clinic_network.tests.test_billing import (
	BillingTestCase,
	fresh_account,
	invoices,
	plan_row,
	profile,
	set_plan,
	status,
)

FEATURES = ("directory_profile", "booking_page", "messaging", "reminders", "checkins", "clinical_records")


def settings():
	frappe.clear_document_cache("Clinic Billing Settings")
	return frappe.get_doc("Clinic Billing Settings")


def profile_clinic(company: str, status_: str | None = None) -> str:
	"""A clinic on the free Profile plan (as signup will make it, A1c)."""
	frappe.db.delete("Clinic Billing Profile", {"company": company})
	frappe.db.delete("Clinic Lifecycle Event", {"company": company})
	frappe.db.delete("Clinic Account", {"company": company})
	frappe.clear_document_cache("Clinic Account", company)
	tenancy.clear_membership_cache()
	account = frappe.get_doc(
		{"doctype": "Clinic Account", "clinic_name": f"Clinic {company}", "company": company}
	)
	account.plan_code = "Profile"
	account.flags.plan_change = True
	if status_:
		account.status = status_
	with patch("frappe.enqueue"):
		account.insert()
	return company


def clear_plans() -> None:
	"""A site from before plans (test set-up only: the form refuses removing rows clinics use)."""
	frappe.db.delete("Clinic Billing Plan", {"parenttype": "Clinic Billing Settings"})
	frappe.clear_document_cache("Clinic Billing Settings")
	plans.clear_feature_cache()


class TestPlanRows(BillingTestCase):
	def test_seeding_adds_the_three_rows_once(self):
		clear_plans()
		billing.ensure_plans_seeded()
		rows = {r.plan_code: r for r in settings().plans}
		self.assertEqual(set(rows), {"Profile", "Practice", "Clinic"})
		self.assertTrue(rows["Profile"].is_default_for_signup)
		self.assertTrue(rows["Profile"].on_sale)
		self.assertEqual(rows["Profile"].monthly_price, 0)
		self.assertFalse(rows["Practice"].on_sale)
		self.assertEqual([r.plan_code for r in settings().plans if r.is_default_for_signup], ["Profile"])
		# never changes a row a person edited
		set_plan("Profile", label="Free listing")
		billing.ensure_plans_seeded()
		self.assertEqual(plan_row(settings(), "Profile").label, "Free listing")
		self.assertEqual(len(settings().plans), 3)

	def test_each_paid_row_has_its_subscription_plan(self):
		s = settings()
		clinic = plan_row(s, "Clinic")
		self.assertTrue(clinic.subscription_plan)
		plan = frappe.get_doc("Subscription Plan", clinic.subscription_plan)
		self.assertEqual((plan.cost, plan.currency), (25, "USD"))
		self.assertFalse(plan_row(s, "Profile").subscription_plan)  # free: none
		set_plan("Practice", monthly_price=40, currency="USD", on_sale=1)
		practice = plan_row(settings(), "Practice")
		self.assertEqual(frappe.db.get_value("Subscription Plan", practice.subscription_plan, "cost"), 40)
		self.assertNotEqual(practice.subscription_plan, clinic.subscription_plan)
		set_plan("Practice", monthly_price=45)
		self.assertEqual(frappe.db.get_value("Subscription Plan", practice.subscription_plan, "cost"), 45)

	def test_validation_refuses_what_the_data_model_lists(self):
		cases = {
			"two rows for one plan": lambda s: s.append("plans", {"plan_code": "Clinic", "label": "Again"}),
			"no default for signup": lambda s: plan_row(s, "Profile").update({"is_default_for_signup": 0}),
			"two defaults": lambda s: plan_row(s, "Clinic").update({"is_default_for_signup": 1}),
			"an off-sale default": lambda s: plan_row(s, "Profile").update({"on_sale": 0}),
			"a free paid plan": lambda s: plan_row(s, "Clinic").update({"monthly_price": 0}),
			"a priced Profile": lambda s: plan_row(s, "Profile").update({"monthly_price": 5}),
			"a trial on a free plan": lambda s: plan_row(s, "Profile").update({"trial_days": 7}),
			"a paid row without currency": lambda s: plan_row(s, "Clinic").update({"currency": None}),
			"an on-sale row in another currency": lambda s: plan_row(s, "Practice").update(
				{"monthly_price": 300, "currency": "EUR", "on_sale": 1}
			),
		}
		for case, change in cases.items():
			with self.subTest(case=case):
				s = settings()
				change(s)
				with self.assertRaises(frappe.ValidationError):
					s.save()

	def test_a_row_in_use_cannot_be_removed(self):
		s = settings()
		s.plans = [r for r in s.plans if r.plan_code != "Clinic"]
		with self.assertRaises(frappe.ValidationError):
			s.save()

	def test_a_used_rows_currency_cannot_change(self):
		s = settings()
		plan_row(s, "Clinic").update({"currency": "EUR", "on_sale": 0})
		with self.assertRaises(frappe.ValidationError):
			s.save()


class TestRowsClinicsUse(BillingTestCase):
	"""Review of #68, finding 1-4: a row clinics are on keeps billing them as it did."""

	def test_a_used_row_stays_priced(self):
		# the Clinic row is in use (setUp's clinic): taking it off sale and clearing its price
		# would cancel every clinic's Subscription in the next daily run
		with self.assertRaisesRegex(frappe.ValidationError, "Clinics are on the Clinic plan"):
			set_plan("Clinic", monthly_price=0, on_sale=0, trial_days=0)
		# a row nobody uses may stay unpriced
		set_plan("Practice", monthly_price=40, currency="USD", on_sale=1)
		set_plan("Practice", monthly_price=0, on_sale=0)

	def test_a_rows_plan_code_never_changes(self):
		frappe.clear_document_cache("Clinic Billing Settings")
		s = frappe.get_doc("Clinic Billing Settings")
		plan_row(s, "Clinic").plan_code, plan_row(s, "Practice").plan_code = "Practice", "Clinic"
		with self.assertRaisesRegex(frappe.ValidationError, "plan code"):
			s.save()

	def test_a_row_never_takes_another_plans_subscription_plan(self):
		clinic = plan_row(settings(), "Clinic").subscription_plan
		set_plan("Practice", label="Monthly", monthly_price=40, currency="USD", on_sale=1)
		practice = plan_row(settings(), "Practice").subscription_plan
		self.assertNotEqual(practice, clinic)
		self.assertNotEqual(practice, billing.PLAN_NAME)
		self.assertEqual(frappe.db.get_value("Subscription Plan", clinic, "cost"), 25)
		self.assertEqual(frappe.db.get_value("Subscription Plan", practice, "cost"), 40)

	def test_a_row_without_its_plan_is_refused_not_billed_at_the_clinic_price(self):
		set_plan("Practice", monthly_price=40, currency="USD", on_sale=1)
		row = plan_row(settings(), "Practice")
		frappe.db.set_value("Clinic Billing Plan", row.name, "subscription_plan", None)
		frappe.clear_document_cache("Clinic Billing Settings")
		frappe.db.set_value("Clinic Account", self.one, "plan_code", "Practice")
		frappe.clear_document_cache("Clinic Account", self.one)
		old = profile(self.one).subscription
		frappe.db.set_value("Subscription", old, "status", "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			billing.setup_clinic(self.one)

	def test_seeding_checks_only_the_rows(self):
		"""after_migrate and the patch must not fail on a setting that drifted since its last save."""
		clear_plans()
		frappe.db.set_single_value("Subscription Settings", "cancel_after_grace", 1)
		billing.ensure_plans_seeded()  # validate_enabling would refuse this save
		self.assertEqual(len(settings().plans), 3)


class TestPlanCodeOnTheAccount(BillingTestCase):
	def test_an_account_inserted_without_a_plan_is_on_clinic(self):
		"""Until signup chooses (A1c), any other insert keeps today's paid plan (spec: deviation)."""
		self.assertEqual(frappe.db.get_value("Clinic Account", self.one, "plan_code"), "Clinic")

	def test_plan_fields_change_only_through_billing(self):
		for field, value in (
			("plan_code", "Profile"),
			("pending_plan_code", "Profile"),
			("plan_changes_on", today()),
		):
			with self.subTest(field=field):
				account = frappe.get_doc("Clinic Account", self.one)
				account.set(field, value)
				with self.assertRaises(frappe.PermissionError):
					account.save()

	def test_db_set_cannot_change_the_plan(self):
		account = frappe.get_doc("Clinic Account", self.one)
		for field, value in (("plan_code", "Profile"), ("pending_plan_code", "Profile")):
			with self.subTest(field=field), self.assertRaises(frappe.PermissionError):
				account.db_set(field, value)

	def test_an_insert_cannot_pick_a_plan_without_billing(self):
		frappe.db.delete("Clinic Account", {"company": self.one})
		account = frappe.get_doc(
			{"doctype": "Clinic Account", "clinic_name": "One", "company": self.one, "plan_code": "Profile"}
		)
		with patch("frappe.enqueue"), self.assertRaises(frappe.PermissionError):
			account.insert()


class TestProfileIsNeverBilled(BillingTestCase):
	def test_billed(self):
		self.assertTrue(billing.billed(self.one))  # Clinic, Active
		profile_clinic(self.one)
		self.assertFalse(billing.billed(self.one))
		frappe.db.set_value("Clinic Account", self.one, "plan_code", None)  # before the patch
		frappe.clear_document_cache("Clinic Account", self.one)
		self.assertTrue(billing.billed(self.one))  # empty is treated as paid: fails safe

	def test_profile_signup_starts_active_and_sets_up_nothing(self):
		with patch("frappe.enqueue") as enqueue:
			profile_clinic(self.one)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)  # trial_days 0
		self.assertFalse(frappe.db.get_value("Clinic Account", self.one, "trial_ends_on"))
		queued = [c.args[0] for c in enqueue.call_args_list]
		self.assertNotIn("clinic_network.billing.setup_clinic", queued)
		TestGateway.reset()  # setUp's paid clinic made one
		billing.setup_clinic(self.one)
		billing.ensure_gateway_customer(self.one)
		self.assertFalse(frappe.db.exists("Clinic Billing Profile", self.one))
		self.assertFalse(frappe.db.get_value("Clinic Account", self.one, "customer"))
		self.assertFalse(
			[c for c in TestGateway.customers.values() if c["reference"] == self.one],
			"no external call for a free plan",
		)

	def test_profile_never_falls_behind(self):
		profile_clinic(self.one)
		lifecycle.payment_failed(self.one, "synthetic")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		# a Profile account left in Trial (as an old row could be) isn't moved on by the daily job
		frappe.db.set_value(
			"Clinic Account", self.one, {"status": lifecycle.TRIAL, "trial_ends_on": "2020-01-01"}
		)
		with patch.object(lifecycle, "_commit"):
			lifecycle.daily()
		self.assertEqual(status(self.one), lifecycle.TRIAL)

	def test_daily_cancels_a_free_clinics_running_subscription(self):
		subscription = profile(self.one).subscription
		self.assertNotEqual(frappe.db.get_value("Subscription", subscription, "status"), "Cancelled")
		frappe.db.set_value("Clinic Account", self.one, "plan_code", "Profile")
		frappe.clear_document_cache("Clinic Account", self.one)
		billing.daily()
		self.assertEqual(frappe.db.get_value("Subscription", subscription, "status"), "Cancelled")

	def test_a_free_clinics_invoice_is_not_charged(self):
		frappe.db.set_value("Clinic Account", self.one, "plan_code", "Profile")
		frappe.clear_document_cache("Clinic Account", self.one)
		TestGateway.charges.clear()
		self.assertIsNone(billing.charge_invoice(self.invoice))
		self.assertEqual(TestGateway.charges, [])


class TestPaidPlansFromTheirRow(BillingTestCase):
	def test_subscription_uses_the_accounts_plan_row(self):
		set_plan("Practice", monthly_price=40, currency="USD", on_sale=1)
		frappe.db.set_value("Clinic Account", self.one, "plan_code", "Practice")
		frappe.clear_document_cache("Clinic Account", self.one)
		# the Clinic plan's Subscription ended (A1b's change_plan does this): a new one on Practice
		old = profile(self.one).subscription
		frappe.db.set_value("Subscription", old, "status", "Cancelled")
		billing.setup_clinic(self.one)
		self.assertNotEqual(profile(self.one).subscription, old)
		sub = frappe.get_doc("Subscription", profile(self.one).subscription)
		self.assertEqual([r.plan for r in sub.plans], [plan_row(settings(), "Practice").subscription_plan])

	def test_trial_length_comes_from_the_plan_row(self):
		set_plan("Clinic", trial_days=14)
		fresh_account(self.one)
		trial_ends_on = frappe.db.get_value("Clinic Account", self.one, "trial_ends_on")
		self.assertEqual((getdate(trial_ends_on) - getdate(today())).days, 14)


class TestPatch(BillingTestCase):
	def test_existing_clinics_are_unchanged(self):
		"""Change 1 regression: Customer, Subscription, plan, price and lifecycle stay as they were."""
		account = frappe.get_doc("Clinic Account", self.one)
		before = (account.customer, profile(self.one).subscription, account.status, account.status_since)
		sub_plans = [r.plan for r in frappe.get_doc("Subscription", before[1]).plans]
		frappe.db.set_value("Clinic Account", self.one, "plan_code", None)  # as before the patch
		frappe.clear_document_cache("Clinic Account", self.one)
		self.assertTrue(billing.billed(self.one))  # unchanged before it runs, too
		for _run in range(2):  # running it again changes nothing
			patch_billing_plans.execute()
			account = frappe.get_doc("Clinic Account", self.one)
			self.assertEqual(account.plan_code, "Clinic")
			self.assertEqual(
				(account.customer, profile(self.one).subscription, account.status, account.status_since),
				before,
			)
			self.assertEqual([r.plan for r in frappe.get_doc("Subscription", before[1]).plans], sub_plans)
			self.assertEqual(plan_row(settings(), "Clinic").subscription_plan, sub_plans[0])
			self.assertEqual(invoices(self.one)[0].grand_total, 25)

	def test_the_patch_keeps_the_legacy_subscription_plan(self):
		"""A site shaped like one from before plans: the old `plan`, no rows."""
		legacy = frappe.get_doc("Subscription", profile(self.one).subscription).plans[0].plan
		frappe.db.set_single_value(
			"Clinic Billing Settings", {"plan": legacy, "monthly_price": 25, "currency": "USD"}
		)
		clear_plans()
		frappe.db.set_value("Clinic Account", self.one, "plan_code", None)
		plans_before = frappe.db.count("Subscription Plan")
		for _run in range(2):
			patch_billing_plans.execute()
			clinic = plan_row(settings(), "Clinic")
			self.assertEqual(clinic.subscription_plan, legacy)
			cost, currency = frappe.db.get_value("Subscription Plan", legacy, ["cost", "currency"])
			self.assertEqual((cost, currency), (25, "USD"))
			self.assertEqual(frappe.db.count("Subscription Plan"), plans_before)
			self.assertEqual(
				frappe.get_doc("Subscription", profile(self.one).subscription).plans[0].plan, legacy
			)

	def test_patch_fills_the_clinic_row_from_the_old_settings(self):
		clear_plans()
		frappe.db.set_single_value("Clinic Billing Settings", {"monthly_price": 25, "currency": "USD"})
		patch_billing_plans.execute()
		clinic = plan_row(settings(), "Clinic")
		self.assertEqual((clinic.monthly_price, clinic.currency, clinic.on_sale), (25, "USD", 1))
		self.assertEqual(clinic.trial_days, lifecycle.setting("trial_days"))
		self.assertTrue(all(clinic.get(f) for f in FEATURES))


class TestHasFeature(BillingTestCase):
	"""ADR-005 §1-2, with the two-clinic fixture: A on Profile, B on Clinic."""

	def setUp(self):
		super().setUp()
		for company, code in ((self.f.A.company, "Profile"), (self.f.B.company, "Clinic")):
			frappe.db.set_value("Clinic Account", company, "plan_code", code)
			frappe.clear_document_cache("Clinic Account", company)
		plans.clear_feature_cache()

	def test_reads_the_plan_row(self):
		a, b = self.f.A.company, self.f.B.company
		self.assertTrue(api.has_feature(a, "directory_profile"))
		self.assertFalse(api.has_feature(a, "reminders"))
		self.assertFalse(api.has_feature(a, "clinical_records"))
		for feature in FEATURES:
			with self.subTest(feature=feature):
				self.assertTrue(api.has_feature(b, feature))

	def test_unknown_feature(self):
		with self.assertRaises(ValueError):
			api.has_feature(self.f.A.company, "mental_health_clinical")  # renamed by ADR-005

	def test_not_a_clinic(self):
		self.assertFalse(api.has_feature(self.platform_company, "directory_profile"))
		self.assertFalse(api.has_feature("No Such Company (Test)", "directory_profile"))

	def test_an_empty_plan_answers_false_and_logs(self):
		frappe.db.set_value("Clinic Account", self.f.B.company, "plan_code", None)
		frappe.clear_document_cache("Clinic Account", self.f.B.company)
		plans.clear_feature_cache()
		logs = frappe.db.count("Error Log")
		self.assertFalse(api.has_feature(self.f.B.company, "reminders"))
		self.assertGreater(frappe.db.count("Error Log"), logs)

	def test_a_settings_change_is_seen_at_once(self):
		a = self.f.A.company
		self.assertFalse(api.has_feature(a, "reminders"))
		set_plan("Profile", reminders=1)
		self.assertTrue(api.has_feature(a, "reminders"))

	def test_a_member_asks_only_about_their_own_clinic(self):
		with set_user(self.f.A.staff):
			self.assertTrue(api.has_feature(self.f.A.company, "directory_profile"))
			with self.assertRaises(frappe.PermissionError):
				api.has_feature(self.f.B.company, "directory_profile")

	def test_a_guest_asks_only_about_public_features(self):
		with set_user("Guest"):
			self.assertTrue(api.has_feature(self.f.B.company, "booking_page"))
			with self.assertRaises(frappe.PermissionError):
				api.has_feature(self.f.B.company, "clinical_records")

	def test_a_member_of_two_clinics_asks_only_about_public_features(self):
		from clinic_network.tests.fixtures import make_user

		user = make_user("billing-plans-two@clinics.test", ["Physician"])
		for company in (self.f.A.company, self.f.B.company):
			frappe.get_doc(
				{"doctype": "User Permission", "user": user, "allow": "Company", "for_value": company}
			).db_insert()  # past the one-clinic guard: data from before it
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.access(user)[0], tenancy.NOBODY)
		with set_user(user):
			self.assertTrue(api.has_feature(self.f.B.company, "booking_page"))
			with self.assertRaises(frappe.PermissionError):
				api.has_feature(self.f.B.company, "clinical_records")

	def test_a_support_grant_asks_only_about_its_clinic(self):
		from clinic_network.tests.fixtures import make_user

		support = make_user("billing-plans-support@platform.test", ["Platform Admin"])
		with patch.object(tenancy, "_support_grant_clinic", return_value=self.f.A.company):
			self.assertEqual(tenancy.access(support), (tenancy.CLINIC, self.f.A.company))
			with set_user(support):
				self.assertFalse(api.has_feature(self.f.A.company, "reminders"))  # A is on Profile
				with self.assertRaises(frappe.PermissionError):
					api.has_feature(self.f.B.company, "reminders")

	def test_platform_staff_and_jobs_ask_about_any_clinic(self):
		staff = "billing-plans-platform@platform.test"
		from clinic_network.tests.fixtures import make_user

		make_user(staff, ["Platform Admin"])
		with set_user(staff):
			self.assertTrue(api.has_feature(self.f.B.company, "clinical_records"))
		with api.cross_clinic("test: a job asks about every clinic"):
			self.assertFalse(api.has_feature(self.f.A.company, "clinical_records"))

	def test_lifecycle_is_not_considered(self):
		frappe.db.set_value("Clinic Account", self.f.B.company, "status", lifecycle.SUSPENDED)
		frappe.clear_document_cache("Clinic Account", self.f.B.company)
		plans.clear_feature_cache()
		self.assertTrue(api.has_feature(self.f.B.company, "clinical_records"))

	def test_a_site_without_clinics_answers_true(self):
		with patch.object(tenancy, "clinic_companies", return_value=set()):
			plans.clear_feature_cache()
			self.assertTrue(api.has_feature(self.platform_company, "clinical_records"))
