"""Signup's plan choice, "Just me" and ZAR for South Africa (A1c; specs/034-solo-plans/a1c-signup.md;
spec 3.1, 3.5)."""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import set_user

from clinic_network import billing, lifecycle
from clinic_network.billing import plans
from clinic_network.tests.data_helpers import on_host
from clinic_network.tests.provisioning_helpers import (
	configure,
	confirmed_signup,
	guest_signup,
	mailbox,
	run_job,
	signup_values,
)
from clinic_network.tests.test_billing import set_plan
from clinic_network.tests.test_provisioning import ProvisioningCase
from clinic_network.www import clinic_signup

SETUP_CLINIC = "clinic_network.billing.setup_clinic"


def default_plan() -> str:
	frappe.clear_document_cache("Clinic Billing Settings")
	(code,) = [
		r.plan_code for r in frappe.get_doc("Clinic Billing Settings").plans if r.is_default_for_signup
	]
	return code


def virtual_flags(company) -> list[int]:
	return frappe.get_all(
		"Healthcare Service Unit",
		{"company": company, "is_group": 1, "parent_healthcare_service_unit": ["is", "set"]},
		pluck="is_virtual",
	)


class SignupPlanCase(ProvisioningCase):
	def setUp(self):
		super().setUp()
		# A plan on sale is priced in the billing currency, whatever the site's is (INR on a fresh CI site).
		self.currency = frappe.db.get_single_value("Clinic Billing Settings", "currency") or "USD"
		set_plan("Practice", monthly_price=10, currency=self.currency, on_sale=1, trial_days=14)
		plans.clear_feature_cache()

	def provisioned(self, before_job=None, **overrides):
		"""A built clinic, with billing on: the jobs the build queued are kept in self.queued."""
		with mailbox() as box:
			name = confirmed_signup(box, **overrides)
			if before_job:
				before_job()
			with patch.object(billing, "enabled", return_value=True), patch("frappe.enqueue") as enqueue:
				run_job(name)
		self.queued = [(c.args[0], c.kwargs.get("company")) for c in enqueue.call_args_list if c.args]
		signup = frappe.get_doc("Clinic Signup", name)
		self.assertEqual(signup.status, "Provisioned", signup.error)
		account = frappe.get_doc("Clinic Account", signup.company)
		return signup, account

	def practitioners(self, company):
		return frappe.get_all("Healthcare Practitioner", {"company": company}, ["name", "user_id"])


class TestPlanChoice(SignupPlanCase):
	def test_no_choice_gives_the_default_plan_active_at_once_and_unbilled(self):
		self.assertEqual(default_plan(), "Profile")
		signup, account = self.provisioned()
		self.assertEqual(signup.plan_code, "Profile")
		self.assertEqual(account.plan_code, "Profile")
		self.assertEqual(account.status, lifecycle.ACTIVE)  # Profile has no trial
		self.assertNotIn((SETUP_CLINIC, account.company), self.queued)  # no Customer, no Subscription
		self.assertFalse(account.customer)

	def test_a_chosen_paid_plan_starts_with_its_trial_and_is_billed(self):
		signup, account = self.provisioned(plan_code="Practice")
		self.assertEqual((signup.plan_code, account.plan_code), ("Practice", "Practice"))
		self.assertEqual(account.status, lifecycle.TRIAL)
		# billing sets the clinic up after commit, from its plan row (A1a: _subscription_plan)
		self.assertIn((SETUP_CLINIC, account.company), self.queued)

	def test_a_plan_that_is_not_on_sale_is_refused_with_one_answer(self):
		set_plan("Practice", on_sale=0)
		messages = []
		for code in ("Practice", "Nonexistent", "profile"):
			values = signup_values(plan_code=code)
			with (
				self.subTest(code=code),
				mailbox() as box,
				self.assertRaises(frappe.ValidationError) as caught,
			):
				guest_signup(**values)
			messages.append(str(caught.exception))
			self.assertEqual(box.sent, [])
			self.assertFalse(frappe.db.exists("Clinic Signup", {"slug": values["slug"]}))
		self.assertEqual(len(set(messages)), 1, messages)

	def test_a_plan_taken_off_sale_before_the_build_gives_the_default_plan(self):
		signup, account = self.provisioned(
			plan_code="Practice", before_job=lambda: set_plan("Practice", on_sale=0)
		)
		self.assertEqual(signup.plan_code, "Practice")  # what the person chose
		self.assertEqual(account.plan_code, "Profile")
		self.assertEqual(account.status, lifecycle.ACTIVE)

	def test_the_built_account_refuses_a_plan_change_by_save_even_to_administrator(self):
		# The build's flag is the only way in: the signup doesn't open the account's plan fields.
		_signup, account = self.provisioned()
		account.plan_code = "Practice"
		with self.assertRaisesRegex(frappe.PermissionError, "Change Plan"):
			account.save()


class TestJustMe(SignupPlanCase):
	def test_just_me_names_the_clinic_after_the_person_and_links_the_practitioner(self):
		signup, account = self.provisioned(
			just_me=1, clinic_name="Ignored Practice Name", first_name="Thandi", last_name="Nkosi"
		)
		self.assertEqual(signup.just_me, 1)
		self.assertEqual((signup.clinic_name, account.clinic_name), ("Thandi Nkosi", "Thandi Nkosi"))
		(practitioner,) = self.practitioners(account.company)
		self.assertEqual(practitioner.user_id, signup.email)
		self.assertEqual(virtual_flags(account.company), [1])

		# Marley's restriction (spec, "Decisions"): the admin is limited to their own practitioner.
		self.assertTrue(
			frappe.db.exists(
				"User Permission",
				{
					"user": signup.email,
					"allow": "Healthcare Practitioner",
					"for_value": practitioner.name,
					"apply_to_all_doctypes": 1,
				},
			)
		)
		with on_host(account.company, signup.email):
			self.assertEqual(frappe.get_list("Healthcare Practitioner", pluck="name"), [practitioner.name])

	def test_the_page_sends_an_empty_clinic_name_and_any_value_is_ignored(self):
		for clinic_name in ("", "<b>x</b>", "x"):  # the page sends "" (required argument)
			with self.subTest(clinic_name=clinic_name), mailbox():
				guest_signup(**signup_values(just_me="1", clinic_name=clinic_name, first_name="Naledi"))

	def test_just_me_with_a_first_name_only(self):
		signup, account = self.provisioned(just_me="1", first_name="Lindiwe", last_name=None)
		self.assertEqual(account.clinic_name, "Lindiwe")
		self.assertEqual(signup.just_me, 1)

	def test_a_name_too_long_for_a_clinic_name_is_refused_as_such(self):
		values = signup_values(just_me=1, first_name="A" * 50, last_name="B" * 40)
		with self.assertRaisesRegex(frappe.ValidationError, "too long"):
			guest_signup(**values)

	def test_just_me_keeps_an_address(self):
		_signup, account = self.provisioned(just_me=1, address_line1="1 Long Street", city="Cape Town")
		self.assertEqual(virtual_flags(account.company), [0])

	def test_without_just_me_the_practitioner_stays_unlinked(self):
		signup, account = self.provisioned()
		self.assertEqual(signup.just_me, 0)
		(practitioner,) = self.practitioners(account.company)
		self.assertFalse(practitioner.user_id)
		self.assertFalse(
			frappe.db.exists("User Permission", {"user": signup.email, "allow": "Healthcare Practitioner"})
		)


class TestSouthAfrica(SignupPlanCase):
	def test_a_south_african_clinic_keeps_its_books_in_zar(self):
		# Not ERPNext's VAT Custom Fields: creating them is DDL, which would commit the test's
		# transaction (and, inside the build, fail it: that's what ensure_regional_fields is for).
		with patch("erpnext.regional.south_africa.setup.make_custom_fields"):
			configure(signup_countries="United States\nGermany\nSouth Africa")
			signup, account = self.provisioned(country="South Africa", just_me=1)
		self.assertEqual(signup.country, "South Africa")
		self.assertEqual(frappe.db.get_value("Company", account.company, "default_currency"), "ZAR")

	def test_south_africa_stays_closed_until_a_person_opens_it(self):
		with self.assertRaises(frappe.ValidationError):
			guest_signup(**signup_values(country="South Africa"))
		shipped = frappe.get_meta("Clinic Provisioning Settings").get_field("signup_countries").default
		self.assertNotIn("South Africa", (shipped or "").splitlines())  # a person opens it (A4 spec)


class TestSignupPage(SignupPlanCase):
	def test_the_page_offers_the_plans_on_sale_with_the_default_first_chosen(self):
		context = SimpleNamespace()
		with set_user("Guest"):
			clinic_signup.get_context(context)
		offered = {p["plan_code"]: p for p in context.plans}
		self.assertIn("Profile", offered)
		self.assertIsNone(offered["Profile"]["price"])  # shown as free
		self.assertEqual(
			(offered["Practice"]["monthly_price"], offered["Practice"]["currency"]), (10, self.currency)
		)
		self.assertIn("10", offered["Practice"]["price"])
		self.assertEqual(context.default_plan, "Profile")
		set_plan("Practice", on_sale=0)
		with set_user("Guest"):
			clinic_signup.get_context(context)
		self.assertNotIn("Practice", {p["plan_code"] for p in context.plans})
