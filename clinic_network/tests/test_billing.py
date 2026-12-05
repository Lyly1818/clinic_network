"""Subscription billing (spec 3.5, 3.6, 8, 12 Phase 2; specs/004-billing).

Money paths: webhook signatures, replays, duplicates and out-of-order events first, then the
signup setup, the Phase 2 path end to end, and what clinic members can see. The gateway is the
test double (no network calls); the webhook secret is synthetic and generated per run.
"""

import secrets
import time
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.installer import update_site_config
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import freeze_time, set_user
from frappe.tests.test_api import FrappeAPITestCase, make_request
from frappe.utils import add_days, add_months, cint, date_diff, get_test_client, getdate, today

from clinic_network import billing, lifecycle, tenancy, transaction
from clinic_network.billing import gateway, plans, portal, webhook
from clinic_network.billing.gateway import (
	PAYMENT_FAILED,
	PAYMENT_METHOD_ATTACHED,
	PAYMENT_SUCCEEDED,
	TestGateway,
	WebhookRejected,
)
from clinic_network.tests import harness
from clinic_network.tests.fixtures import (
	ensure_master_key,
	grant_clinic,
	make_company,
	make_two_clinics,
	make_user,
)

PLATFORM = ("Lumen Platform (Test)", "LPT")
ONE = ("Billing Clinic One (Test)", "BC1T")
SECRET = "whsec_test_" + secrets.token_hex(16)  # synthetic, never a real secret
OTHER_SECRET = "whsec_other_" + secrets.token_hex(16)
PRICE_CENTS = 2500


# --- set-up helpers ------------------------------------------------------------------------------


def ensure_fiscal_years():
	"""Fiscal years for this year and the next (the setup wizard creates them on a real site)."""
	year = getdate(today()).year
	for y in (year - 1, year, year + 1):
		if not frappe.db.exists("Fiscal Year", str(y)):
			frappe.get_doc(
				{
					"doctype": "Fiscal Year",
					"year": str(y),
					"year_start_date": f"{y}-01-01",
					"year_end_date": f"{y}-12-31",
				}
			).insert()


def enable_billing(platform_company: str):
	"""Billing on, with the Clinic plan at 25 USD (every feature, a 30-day trial), as on a site
	from before plans after the patch."""
	billing.ensure_plans_seeded()
	settings = frappe.get_doc("Clinic Billing Settings")
	settings.update(
		{
			"enabled": 1,
			"platform_company": platform_company,
			"monthly_price": 25,
			"currency": "USD",
			"gateway": "Test",
			"webhook_tolerance": 300,
		}
	)
	plan_row(settings, "Clinic").update(
		{
			"monthly_price": 25,
			"currency": "USD",
			"on_sale": 1,
			"trial_days": 30,
			**dict.fromkeys(plans.FEATURES, 1),
		}
	)
	# Practice as seeded (free, off sale, no trial), whatever an earlier module left committed: a
	# Practice plan on sale in another currency would refuse this save (plans on sale share the
	# billing currency). Its currency stays: a row clinics are subscribed to can't change it.
	plan_row(settings, "Practice").update({"monthly_price": 0, "on_sale": 0, "trial_days": 0})
	settings.save()
	frappe.local.conf[gateway.SECRET_KEY] = SECRET


def plan_row(settings, plan_code: str):
	return next(r for r in settings.plans if r.plan_code == plan_code)


def set_plan(plan_code: str, **values) -> None:
	"""Change one plan row through the settings form's save (validation and Subscription Plans)."""
	frappe.clear_document_cache("Clinic Billing Settings")
	settings = frappe.get_doc("Clinic Billing Settings")
	plan_row(settings, plan_code).update(values)
	settings.save()


def disable_billing():
	frappe.db.set_single_value("Clinic Billing Settings", "enabled", 0)
	frappe.clear_document_cache("Clinic Billing Settings")


def fresh_account(company: str, status: str | None = None) -> str:
	"""A new Clinic Account with its billing set up. Test set-up only: removes old rows directly."""
	frappe.db.delete("Clinic Billing Event", {"company": company})
	frappe.db.delete("Clinic Billing Profile", {"company": company})
	frappe.db.delete("Clinic Lifecycle Event", {"company": company})
	frappe.db.delete("Clinic Account", {"company": company})
	frappe.clear_document_cache("Clinic Account", company)
	tenancy.clear_membership_cache()
	values = {"doctype": "Clinic Account", "clinic_name": f"Clinic {company}", "company": company}
	if status:
		values["status"] = status
	with patch("frappe.enqueue"):
		frappe.get_doc(values).insert()
	billing.setup_clinic(company)
	billing.ensure_gateway_customer(company)
	return company


def profile(company):
	return frappe.get_doc("Clinic Billing Profile", company)


def invoices(company, **filters):
	customer = frappe.db.get_value("Clinic Account", company, "customer")
	return frappe.get_all(
		"Sales Invoice",
		filters={"customer": customer, "docstatus": 1, **filters},
		fields=["name", "grand_total", "outstanding_amount", "currency", "status", "from_date", "to_date"],
		order_by="from_date asc",
	)


def event(event_type, company, *, invoice=None, created=None, amount=PRICE_CENTS, currency="USD", id=None):
	"""A gateway event as a dict, for TestGateway.signed."""
	data = {"customer": profile(company).gateway_customer, "invoice": invoice, "payment": None}
	if event_type == PAYMENT_SUCCEEDED:
		data.update(payment="pay_" + secrets.token_hex(6), amount=amount, currency=currency)
	if event_type == PAYMENT_FAILED:
		data.update(
			reason="card_declined", payment="pay_" + secrets.token_hex(6), amount=amount, currency=currency
		)
	return {
		"id": id or "evt_" + secrets.token_hex(8),
		"type": event_type,
		"created": int(time.time()) if created is None else created,
		"data": data,
	}


def deliver(payload, secret=SECRET, timestamp=None):
	"""Process a signed webhook the way the endpoint does; returns the outcome."""
	body, headers = TestGateway.signed(payload, secret, timestamp)
	return webhook.process(body, headers)


def pay(company, invoice, created=None):
	"""A signed payment.succeeded for the invoice's outstanding amount."""
	outstanding = frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount")
	payload = event(PAYMENT_SUCCEEDED, company, invoice=invoice, created=created)
	payload["data"]["amount"] = billing.minor_units(outstanding)
	return deliver(payload)


def second_invoice(invoice):
	"""Another unpaid platform invoice for the same clinic (as ERPNext would raise next month)."""
	doc = frappe.copy_doc(frappe.get_doc("Sales Invoice", invoice))
	doc.subscription = None
	doc.flags.ignore_mandatory = True  # as ERPNext's Subscription does for its own invoices
	with patch("frappe.enqueue"):
		doc.insert()
		doc.reload()  # ERPNext updates the invoice while inserting it
		doc.flags.ignore_mandatory = True
		doc.submit()
	return doc.name


def settle_by_hand(invoice, posting_date=None):
	"""A bank transfer entered as a Payment Entry: no webhook arrives."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	entry = get_payment_entry("Sales Invoice", invoice)
	entry.reference_no, entry.reference_date = "bank-transfer-1", posting_date or today()
	if posting_date:
		entry.posting_date = posting_date
	entry.insert()
	entry.submit()


def status(company):
	frappe.clear_document_cache("Clinic Account", company)
	return lifecycle.status_of(company)


class BillingTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.f = make_two_clinics()
		ensure_fiscal_years()
		cls.platform_company = make_company(*PLATFORM)
		cls.one = make_company(*ONE)
		enable_billing(cls.platform_company)

	def setUp(self):
		# Each test starts from the class's state: roll back to here afterwards.
		frappe.db.savepoint("billing_test")
		self.addCleanup(self.rollback)
		commits = patch.object(billing, "_commit")  # daily() commits per clinic; keep test data
		commits.start()
		self.addCleanup(commits.stop)
		TestGateway.reset()
		frappe.local.conf[gateway.SECRET_KEY] = SECRET
		fresh_account(self.one, "Active")
		self.invoice = invoices(self.one)[0].name

	def rollback(self):
		frappe.db.rollback(save_point="billing_test")
		for company in (self.one, self.f.A.company, self.f.B.company):
			frappe.clear_document_cache("Clinic Account", company)
		frappe.clear_document_cache("Clinic Billing Settings")
		tenancy.clear_membership_cache()

	def tearDown(self):
		frappe.local.conf.pop(gateway.SECRET_KEY, None)


# --- US2: webhooks are verified ------------------------------------------------------------------


class TestWebhookSignature(BillingTestCase):
	def test_valid_signature_is_accepted(self):
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice)), "Applied")
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def refused(self, body, headers):
		with self.assertRaises(WebhookRejected):
			webhook.process(body, headers)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"company": self.one}))

	def test_missing_signature_is_refused(self):
		body, _headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		self.refused(body, {})

	def test_malformed_signature_is_refused(self):
		body, _headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		for header in ("", "v1=abc", "t=1", "t=abc,v1=abc", "garbage"):
			self.refused(body, {TestGateway.HEADER: header})

	def test_signature_with_another_secret_is_refused(self):
		self.refused(*TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), OTHER_SECRET))

	def test_body_changed_after_signing_is_refused(self):
		payload = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)
		body, headers = TestGateway.signed(payload, SECRET)
		self.refused(body.replace(b"payment.succeeded", b"payment.failed"), headers)

	@contextmanager
	def frozen_gateway_clock(self):
		"""The gateway's clock held still between signing and checking, so a skew right at the
		tolerance can't drift across it on a slow runner (+301 s was accepted on CI at adf43a5).
		Only the gateway module's `time` is replaced; the rest of the request runs normally."""
		now = int(time.time())
		with patch.object(gateway, "time") as clock:
			clock.time.return_value = now
			yield now

	def tolerance(self):
		return cint(frappe.db.get_single_value("Clinic Billing Settings", "webhook_tolerance"))

	def test_expired_or_future_timestamp_is_refused(self):
		payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
		tolerance = self.tolerance()
		with self.frozen_gateway_clock() as now:
			for skew in (-(tolerance + 1), tolerance + 1, -86400):
				with self.subTest(skew=skew):
					self.refused(*TestGateway.signed(payload, SECRET, now + skew))

	def test_timestamp_at_the_edge_of_the_tolerance_is_accepted(self):
		tolerance = self.tolerance()
		with self.frozen_gateway_clock() as now:
			for skew in (-tolerance, tolerance):
				with self.subTest(skew=skew):
					frappe.db.savepoint("billing_skew")
					payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
					self.assertEqual(deliver(payload, timestamp=now + skew), "Applied")
					self.assertEqual(status(self.one), lifecycle.PAST_DUE)
					frappe.db.rollback(save_point="billing_skew")
					frappe.clear_document_cache("Clinic Account", self.one)

	def test_no_secret_configured_refuses_everything(self):
		body, headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		frappe.local.conf.pop(gateway.SECRET_KEY, None)
		self.refused(body, headers)

	def test_malformed_body_is_refused(self):
		for body in (b"not json", b"{}", b'{"id":"evt_1","type":"payment.failed","created":"x","data":{}}'):
			self.refused(body, {TestGateway.HEADER: TestGateway.sign(body, SECRET, int(time.time()))})


# --- US2: each event applies at most once, and only if it's the newest ------------------------------


class TestWebhookDedupAndOrdering(BillingTestCase):
	def test_same_event_twice_applies_once(self):
		payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
		self.assertEqual(deliver(payload), "Applied")
		lifecycle.payment_succeeded(self.one, "synthetic: paid elsewhere")  # status moved on since
		self.assertEqual(deliver(payload), "Duplicate")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertEqual(frappe.db.count("Clinic Billing Event", {"company": self.one}), 1)

	def test_replayed_success_books_one_payment(self):
		payload = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)
		self.assertEqual(deliver(payload), "Applied")
		self.assertEqual(deliver(payload), "Duplicate")
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": payload["data"]["payment"]}), 1)
		self.assertEqual(invoices(self.one)[0].outstanding_amount, 0)

	def test_stale_failure_after_newer_success_keeps_the_clinic_active(self):
		now = int(time.time())
		lifecycle.payment_failed(self.one, "synthetic: first attempt failed")
		self.assertEqual(
			deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, created=now)), "Applied"
		)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		stale = event(PAYMENT_FAILED, self.one, invoice=self.invoice, created=now - 60)
		self.assertEqual(deliver(stale), "Stale")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_a_failure_of_an_unpaid_invoice_counts_whatever_its_time(self):
		# Re-review R1: event times don't decide; only whether that invoice is paid.
		now = int(time.time())
		billing._remember(profile(self.one), now, 1, "evt_newer_success", "Succeeded")
		older = event(PAYMENT_FAILED, self.one, invoice=self.invoice, created=now - 60)
		self.assertEqual(deliver(older), "Applied")
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(profile(self.one).last_payment_status, "Succeeded")  # the newest event shown

	def test_two_invoices_charged_together_one_succeeds_one_fails(self):
		now = int(time.time())
		debt, new = self.invoice, second_invoice(self.invoice)
		lifecycle.payment_failed(self.one, "synthetic: behind")
		for order in ("success first", "failure first"):
			with self.subTest(order=order):
				frappe.db.savepoint("billing_order")
				ok = event(PAYMENT_SUCCEEDED, self.one, invoice=debt, created=now)
				ok["data"]["amount"] = billing.minor_units(25)
				bad = event(PAYMENT_FAILED, self.one, invoice=new, created=now)
				for payload in (ok, bad) if order == "success first" else (bad, ok):
					self.assertEqual(deliver(payload), "Applied")
				self.assertEqual(status(self.one), lifecycle.PAST_DUE)  # the new invoice is unpaid
				self.assertGreater(frappe.db.get_value("Sales Invoice", new, "outstanding_amount"), 0)
				frappe.db.rollback(save_point="billing_order")
				frappe.clear_document_cache("Clinic Account", self.one)

	def test_failure_for_an_already_paid_invoice_is_stale(self):
		now = int(time.time())
		deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, created=now - 60))
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice, created=now)), "Stale")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_success_outranks_failure_at_the_same_second(self):
		now = int(time.time())
		self.assertEqual(
			deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice, created=now)), "Applied"
		)
		self.assertEqual(
			deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, created=now)), "Applied"
		)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		# and a failure at that same second, arriving last, doesn't undo it
		profile_doc = profile(self.one)
		self.assertEqual((profile_doc.last_event_created, profile_doc.last_event_rank), (now, 1))

	def test_a_late_success_books_the_payment_but_a_newer_unpaid_invoice_keeps_past_due(self):
		now = int(time.time())
		newer = second_invoice(self.invoice)
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=newer, created=now - 60)), "Applied")
		late = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, created=now - 120)
		self.assertEqual(deliver(late), "Applied")
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice, "outstanding_amount"), 0)
		self.assertEqual(profile(self.one).last_payment_status, "Failed")  # the newest event stays

	def test_two_invoices_paid_in_the_same_second_make_the_clinic_active(self):
		now = int(time.time())
		newer = second_invoice(self.invoice)
		lifecycle.payment_failed(self.one, "synthetic")
		self.assertEqual(pay(self.one, self.invoice, created=now), "Applied")
		self.assertEqual(pay(self.one, newer, created=now), "Applied")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_concurrent_duplicate_is_caught_by_the_primary_key(self):
		payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
		with patch.object(billing, "_seen", return_value=False):  # both requests passed the check
			self.assertEqual(deliver(payload), "Applied")
			self.assertEqual(deliver(payload), "Duplicate")
		self.assertEqual(frappe.db.count("Clinic Billing Event", {"company": self.one}), 1)


# --- US2: an event must name this clinic's invoice, for its exact amount -----------------------------


class TestWebhookRejections(BillingTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		billing.setup_clinic(cls.f.B.company)
		billing.ensure_gateway_customer(cls.f.B.company)

	def assert_rejected(self, payload, outcome="Rejected"):
		self.assertEqual(deliver(payload), outcome)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertFalse(frappe.db.exists("Payment Entry", {"party": profile(self.one).customer}))

	def test_wrong_amount(self):
		self.assert_rejected(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, amount=1))
		lifecycle.payment_failed(self.one, "synthetic")
		self.assertEqual(
			deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, amount=1)), "Rejected"
		)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_wrong_currency(self):
		self.assert_rejected(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, currency="EUR"))

	def test_invoice_of_another_clinic(self):
		b_invoice = invoices(self.f.B.company)[0].name
		self.assert_rejected(event(PAYMENT_SUCCEEDED, self.one, invoice=b_invoice))
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=b_invoice)), "Rejected")
		self.assertEqual(status(self.f.B.company), lifecycle.ACTIVE)

	def test_missing_or_unknown_invoice(self):
		self.assert_rejected(event(PAYMENT_SUCCEEDED, self.one, invoice=None))
		self.assert_rejected(event(PAYMENT_FAILED, self.one, invoice="ACC-SINV-NOPE"))

	def test_unknown_customer_is_ignored(self):
		payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
		payload["data"]["customer"] = "cus_unknown"
		self.assertEqual(deliver(payload), "Ignored")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_unknown_event_type_is_ignored(self):
		self.assertEqual(deliver(event("customer.updated", self.one)), "Ignored")

	def test_clinic_comes_from_the_payload_not_the_host(self):
		frappe.local.clinic_company = self.f.B.company
		try:
			self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice)), "Applied")
		finally:
			frappe.local.clinic_company = None
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(status(self.f.B.company), lifecycle.ACTIVE)

	def test_payment_for_a_cancelled_clinic_doesnt_reactivate_it(self):
		lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		self.assertEqual(deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)), "Ignored")
		self.assertEqual(status(self.one), lifecycle.CANCELLED)
		self.assertEqual(invoices(self.one)[0].outstanding_amount, 0)  # the money is booked

	def test_events_are_recorded_and_append_only(self):
		deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice, id="evt_recorded"))
		row = frappe.get_doc("Clinic Billing Event", "Test:evt_recorded")
		self.assertEqual((row.company, row.outcome, row.invoice), (self.one, "Applied", self.invoice))
		row.detail = "changed"
		with self.assertRaises(frappe.PermissionError):
			row.save(ignore_permissions=True)
		with self.assertRaises(frappe.PermissionError):
			row.delete(ignore_permissions=True)


# --- US1: every new clinic is billed by the platform ---------------------------------------------------


class TestSignupSetup(BillingTestCase):
	def test_signup_event_queues_setup_after_commit(self):
		frappe.db.delete("Clinic Account", {"company": self.one})
		frappe.db.delete("Clinic Lifecycle Event", {"company": self.one})
		with patch("frappe.enqueue") as enqueue:
			frappe.get_doc({"doctype": "Clinic Account", "clinic_name": "One", "company": self.one}).insert()
		calls = [c for c in enqueue.call_args_list if c.args[0] == "clinic_network.billing.setup_clinic"]
		self.assertEqual(len(calls), 1)
		self.assertEqual(calls[0].kwargs["company"], self.one)
		self.assertTrue(calls[0].kwargs["enqueue_after_commit"])

	def test_setup_creates_customer_subscription_and_profile(self):
		account = frappe.get_doc("Clinic Account", self.one)
		customer = frappe.get_doc("Customer", account.customer)
		self.assertEqual(customer.company, self.platform_company)
		p = profile(self.one)
		self.assertEqual((p.customer, p.gateway), (account.customer, "Test"))
		self.assertTrue(p.gateway_customer.startswith("cus_"))
		sub = frappe.get_doc("Subscription", p.subscription)
		self.assertEqual(
			(sub.party_type, sub.party, sub.company), ("Customer", customer.name, self.platform_company)
		)
		clinic_plan = plan_row(frappe.get_doc("Clinic Billing Settings"), "Clinic").subscription_plan
		self.assertEqual([(r.plan, r.qty) for r in sub.plans], [(clinic_plan, 1)])
		plan = frappe.get_doc("Subscription Plan", clinic_plan)
		self.assertEqual((plan.cost, plan.currency, plan.billing_interval), (25, "USD", "Month"))
		self.assertEqual(plan.billing_interval_count, 1)

	def test_active_clinic_is_invoiced_25_at_once_with_one_line(self):
		[inv] = invoices(self.one)
		self.assertEqual((inv.grand_total, inv.currency), (25, "USD"))
		doc = frappe.get_doc("Sales Invoice", inv.name)
		self.assertEqual(doc.company, self.platform_company)
		self.assertEqual([(i.qty, i.rate) for i in doc.items], [(1, 25)])

	def test_trial_matches_trial_days(self):
		for days in (30, 14):  # the plan row's trial (A1a), no longer Clinic Lifecycle Settings'
			set_plan("Clinic", trial_days=days)
			fresh_account(self.one)
			account = frappe.get_doc("Clinic Account", self.one)
			sub = frappe.get_doc("Subscription", profile(self.one).subscription)
			# The paid subscription starts when the trial ends: trial_days after signup.
			self.assertEqual(date_diff(sub.start_date, today()), days)
			self.assertEqual(getdate(sub.start_date), getdate(account.trial_ends_on))
			self.assertEqual(getdate(sub.current_invoice_start), getdate(account.trial_ends_on))
			self.assertFalse(sub.trial_period_start or sub.trial_period_end)  # see _make_subscription
			self.assertEqual(invoices(self.one), [])  # nothing billed during the trial

	def test_first_invoice_falls_on_trial_end(self):
		fresh_account(self.one)
		trial_ends_on = frappe.get_doc("Clinic Account", self.one).trial_ends_on
		sub = frappe.get_doc("Subscription", profile(self.one).subscription)
		with freeze_time(trial_ends_on):
			sub.process(posting_date=trial_ends_on)
		[inv] = invoices(self.one)
		self.assertEqual((getdate(inv.from_date), inv.grand_total), (getdate(trial_ends_on), 25))

	def test_setup_is_idempotent(self):
		before = profile(self.one)
		billing.setup_clinic(self.one)
		billing.ensure_gateway_customer(self.one)
		after = profile(self.one)
		self.assertEqual((before.customer, before.subscription), (after.customer, after.subscription))
		self.assertEqual(frappe.db.count("Subscription", {"party": before.customer}), 1)
		self.assertEqual(len(TestGateway.customers), 1)

	def test_daily_reconciliation_repairs_a_missing_setup(self):
		frappe.db.delete("Clinic Billing Profile", {"company": self.one})
		billing.daily()
		self.assertTrue(frappe.db.exists("Clinic Billing Profile", self.one))
		self.assertEqual(frappe.db.count("Subscription", {"party": profile(self.one).customer}), 1)

	def test_nothing_happens_when_billing_is_disabled(self):
		disable_billing()
		try:
			frappe.db.delete("Clinic Billing Profile", {"company": self.one})
			frappe.db.delete("Clinic Account", {"company": self.one})
			with patch("frappe.enqueue") as enqueue:
				frappe.get_doc(
					{"doctype": "Clinic Account", "clinic_name": "One", "company": self.one}
				).insert()
			billing.setup_clinic(self.one)
			self.assertFalse(
				any(c.args[0] == "clinic_network.billing.setup_clinic" for c in enqueue.call_args_list)
			)
			self.assertFalse(frappe.db.exists("Clinic Billing Profile", self.one))
		finally:
			enable_billing(self.platform_company)

	def test_platform_company_must_not_be_a_clinic(self):
		settings = frappe.get_doc("Clinic Billing Settings")
		settings.platform_company = self.f.A.company
		with self.assertRaises(frappe.ValidationError):
			settings.save()

	def test_submitted_platform_invoice_is_charged_once(self):
		with patch("frappe.enqueue") as enqueue:
			billing.queue_charge(frappe.get_doc("Sales Invoice", self.invoice))
		self.assertEqual(enqueue.call_args.kwargs["invoice"], self.invoice)
		billing.charge_invoice(self.invoice)
		billing.charge_invoice(self.invoice)
		self.assertEqual(len(TestGateway.charges), 1)
		charge = TestGateway.charges[0]
		self.assertEqual(
			(charge["customer"], charge["amount"], charge["currency"], charge["reference"]),
			(profile(self.one).gateway_customer, PRICE_CENTS, "USD", self.invoice),
		)

	def test_invoices_of_other_companies_are_not_charged(self):
		with patch("frappe.enqueue") as enqueue:
			billing.queue_charge(
				frappe._dict(doctype="Sales Invoice", company=self.f.A.company, customer="X")
			)
		enqueue.assert_not_called()


class TestBillingPeriods(BillingTestCase):
	"""Review finding 1: a clinic that started with a trial is invoiced every month, and again
	after a reactivation."""

	def test_three_periods_then_cancel_and_reactivate(self):
		fresh_account(self.one)  # Trial
		start = getdate(frappe.get_doc("Clinic Account", self.one).trial_ends_on)
		name = profile(self.one).subscription
		for i in range(3):
			day = add_months(start, i)
			with freeze_time(day):
				frappe.get_doc("Subscription", name).process(posting_date=day)
			rows = invoices(self.one)
			self.assertEqual(len(rows), i + 1)
			self.assertEqual((getdate(rows[-1].from_date), rows[-1].grand_total), (day, 25))
			self.assertEqual(pay(self.one, rows[-1].name), "Applied")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

		day = add_months(start, 3)
		with freeze_time(day):
			lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
			frappe.get_doc("Subscription", name).process(posting_date=day)
			self.assertEqual(len(invoices(self.one)), 3)  # nothing after cancellation
			with patch("frappe.enqueue") as enqueue:
				lifecycle.transition(self.one, lifecycle.ACTIVE, "synthetic: reactivated", "Platform Admin")
			queued = [c.kwargs for c in enqueue.call_args_list if c.args[0].endswith("setup_clinic")]
			self.assertEqual(queued, [{"company": self.one, "enqueue_after_commit": True}])
			billing.setup_clinic(self.one)  # the queued job: a new Subscription from today
			self.assertNotEqual(profile(self.one).subscription, name)
		rows = invoices(self.one)
		self.assertEqual(len(rows), 4)
		self.assertEqual(getdate(rows[-1].from_date), day)
		new = frappe.get_doc("Subscription", profile(self.one).subscription)
		pay(self.one, rows[-1].name)
		day = add_months(day, 1)
		with freeze_time(day):
			new.reload()
			new.process(posting_date=day)
		self.assertEqual(len(invoices(self.one)), 5)  # and it keeps invoicing

	def test_a_suspended_clinic_is_still_invoiced(self):
		"""The platform's Subscription for a clinic has the platform Company, so the suspension guard
		on Subscription.process doesn't stop it: billing a Suspended clinic is what dunning needs
		(PR #50 post-merge review L5). A guard that resolved the clinic from the party would."""
		name = profile(self.one).subscription
		deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice))
		grace_ends_on = frappe.get_doc("Clinic Account", self.one).grace_ends_on
		with freeze_time(grace_ends_on), patch.object(lifecycle, "_commit"):
			lifecycle.daily()
		self.assertEqual(status(self.one), lifecycle.SUSPENDED)
		self.assertFalse(lifecycle.can(self.one, "write"))
		# Paid by bank transfer: the clinic stays Suspended until billing.daily sees it, and
		# ERPNext invoices the next period only once nothing is outstanding.
		settle_by_hand(self.invoice)
		day = getdate(frappe.db.get_value("Subscription", name, "current_invoice_start"))
		with freeze_time(day):
			frappe.get_doc("Subscription", name).process(posting_date=day)
		self.assertEqual(status(self.one), lifecycle.SUSPENDED)
		rows = invoices(self.one)
		self.assertEqual(len(rows), 2)
		self.assertEqual((getdate(rows[-1].from_date), rows[-1].grand_total), (day, 25))

	def test_late_setup_never_bills_a_past_period(self):
		frappe.db.delete("Clinic Billing Profile", {"company": self.one})
		frappe.db.set_value("Clinic Account", self.one, "customer", None)
		with freeze_time(add_days(today(), 40)):
			billing.setup_clinic(self.one)
			sub = frappe.get_doc("Subscription", profile(self.one).subscription)
			self.assertEqual(getdate(sub.start_date), getdate(today()))
			[inv] = invoices(self.one)
			self.assertEqual(getdate(inv.from_date), getdate(today()))


class TestCancelledClinicsAreNotCharged(BillingTestCase):
	"""Review finding 2."""

	def test_cancelled_clinic_is_not_charged_even_with_a_new_card(self):
		lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		self.assertIsNone(billing.charge_invoice(self.invoice))
		with patch("frappe.enqueue") as enqueue:
			self.assertEqual(deliver(event(PAYMENT_METHOD_ATTACHED, self.one)), "Applied")
		self.assertFalse([c for c in enqueue.call_args_list if c.args[0].endswith("charge_invoice")])
		self.assertEqual(TestGateway.charges, [])

	def test_daily_cancels_the_subscription_a_failed_listener_left_running(self):
		with patch.object(billing, "_cancel_subscription", side_effect=frappe.ValidationError("synthetic")):
			lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		sub = profile(self.one).subscription
		self.assertNotEqual(frappe.db.get_value("Subscription", sub, "status"), "Cancelled")
		billing.daily()
		self.assertEqual(frappe.db.get_value("Subscription", sub, "status"), "Cancelled")

	def test_daily_restarts_a_subscription_erpnext_cancelled_for_a_billed_clinic(self):
		sub = frappe.get_doc("Subscription", profile(self.one).subscription)
		sub.cancel_subscription()  # what Subscription Settings > Cancel After Grace would do
		billing.daily()
		self.assertNotEqual(profile(self.one).subscription, sub.name)
		self.assertNotEqual(
			frappe.db.get_value("Subscription", profile(self.one).subscription, "status"), "Cancelled"
		)

	def test_queue_charge_skips_a_cancelled_clinic(self):
		lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		with patch("frappe.enqueue") as enqueue:
			billing.queue_charge(frappe.get_doc("Sales Invoice", self.invoice))
		enqueue.assert_not_called()

	def test_a_failed_listener_step_drops_what_it_queued(self):
		"""transaction.atomic: the step's after-commit jobs and realtime messages go with it."""
		queued = frappe.db.after_commit._functions

		def job():
			pass

		def failing_step():
			frappe.db.after_commit.add(job)
			frappe.publish_realtime("clinic_billing_probe", {"step": "failed"}, after_commit=True)
			raise frappe.ValidationError("synthetic")

		billing._safely(failing_step)  # logged, not raised; Error Log may queue its own callbacks
		self.assertNotIn(job, queued)
		messages = getattr(frappe.local, "_realtime_log", None) or []
		self.assertFalse([m for m in messages if "clinic_billing_probe" in str(m)])

	def test_billing_cant_be_enabled_while_erpnext_cancels_unpaid_subscriptions(self):
		frappe.db.set_single_value("Subscription Settings", "cancel_after_grace", 1)
		with self.assertRaises(frappe.ValidationError):
			enable_billing(self.platform_company)


class TestPaymentRules(BillingTestCase):
	"""Review findings 4-6."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		billing.setup_clinic(cls.f.B.company)
		billing.ensure_gateway_customer(cls.f.B.company)

	def test_paying_an_old_invoice_while_a_newer_is_unpaid_keeps_past_due(self):
		newer = second_invoice(self.invoice)
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=newer)), "Applied")
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(pay(self.one, self.invoice), "Applied")
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(pay(self.one, newer), "Applied")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_a_payment_booked_against_another_invoice_is_rejected(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		b_invoice = invoices(self.f.B.company)[0].name
		entry = get_payment_entry("Sales Invoice", b_invoice)
		entry.reference_no, entry.reference_date = "pay_reused", today()
		entry.insert()
		entry.submit()
		lifecycle.payment_failed(self.one, "synthetic")
		payload = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)
		payload["data"]["payment"] = "pay_reused"
		self.assertEqual(deliver(payload), "Applied")  # B's entry is another Customer's: not evidence
		self.assertEqual(invoices(self.one)[0].outstanding_amount, 0)
		again = event(PAYMENT_SUCCEEDED, self.one, invoice=second_invoice(self.invoice))
		again["data"]["payment"] = "pay_reused"  # same gateway payment, another invoice
		self.assertEqual(deliver(again), "Rejected")
		[message] = frappe.get_all(
			"Error Log",
			filters={"method": "Clinic billing: a gateway payment needs a person"},
			pluck="error",
			order_by="creation desc",
			limit=1,
		)
		self.assertIn("already booked against another invoice", message)

	def test_the_platform_company_cant_become_a_clinic(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{"doctype": "Clinic Account", "clinic_name": "Platform", "company": self.platform_company}
			).insert()


class TestSettingsAndHardening(BillingTestCase):
	"""Review finding 7 and the follow-ups."""

	def test_non_ascii_signature_is_a_401_not_a_500(self):
		body, _headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		with self.assertRaises(WebhookRejected):
			webhook.process(body, {TestGateway.HEADER: f"t={int(time.time())},v1=é"})

	def test_overlong_event_id_is_refused(self):
		payload = event(PAYMENT_FAILED, self.one, invoice=self.invoice, id="evt_" + "x" * 200)
		with self.assertRaises(WebhookRejected):
			deliver(payload)

	def test_every_rejection_has_the_same_message(self):
		body, headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		messages = set()
		for b, h in ((body, {}), (body + b" ", headers), (b"{}", headers)):
			try:
				webhook.process(b, h)
			except WebhookRejected as e:
				messages.add(str(e))
		self.assertEqual(messages, {"Webhook rejected"})

	def test_test_gateway_refused_on_a_production_site(self):
		body, headers = TestGateway.signed(event(PAYMENT_FAILED, self.one, invoice=self.invoice), SECRET)
		with patch.object(frappe, "in_test", False), patch.dict(frappe.local.conf, {"developer_mode": 0}):
			with self.assertRaises(WebhookRejected):
				webhook.process(body, headers)
			with self.assertRaises(frappe.ValidationError):
				enable_billing(self.platform_company)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_accounts_must_belong_to_the_platform_company(self):
		settings = frappe.get_doc("Clinic Billing Settings")
		settings.deposit_account = frappe.db.get_value(
			"Account", {"company": self.f.A.company, "account_type": "Cash"}
		)
		with self.assertRaises(frappe.ValidationError):
			settings.save()

	def test_only_two_decimal_currencies(self):
		for currency in ("JPY", "KWD"):
			settings = frappe.get_doc("Clinic Billing Settings")
			settings.currency = currency
			with (
				self.subTest(currency=currency),
				self.assertRaisesRegex(frappe.ValidationError, "two decimal"),
			):
				settings.save()

	def test_float_or_string_amount_is_refused(self):
		for amount in (2500.9, "2500", True):
			payload = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)
			payload["data"]["amount"] = amount
			with self.subTest(amount=amount), self.assertRaises(WebhookRejected):
				deliver(payload)

	def test_a_second_failure_event_for_one_charge_doesnt_charge_twice(self):
		payment = billing.charge_invoice(self.invoice)
		for _i in range(2):
			failed = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
			failed["data"]["payment"] = payment
			deliver(failed)
		retry = billing.charge_invoice(self.invoice)  # attempt 1
		self.assertEqual(billing.charge_invoice(self.invoice), retry)  # still attempt 1
		self.assertEqual(len(TestGateway.charges), 2)

	def test_only_restartable_database_errors_are_retried(self):
		import MySQLdb

		# Not 1205: a lock wait already took innodb_lock_wait_timeout; the gateway retries later.
		for code, expected in ((1020, True), (1213, True), (1205, False), (1062, False)):
			try:
				try:
					raise MySQLdb.OperationalError(code, "synthetic")
				except MySQLdb.OperationalError as cause:
					raise frappe.ValidationError("wrapped") from cause
			except frappe.ValidationError as e:
				with self.subTest(code=code):
					self.assertEqual(webhook.retryable(e), expected)
		self.assertFalse(webhook.retryable(WebhookRejected()))
		# what transaction.atomic raises after a deadlock: a fresh transaction can try again
		self.assertTrue(webhook.retryable(transaction.TransactionLost(rolled_back=True)))

	def test_system_work_refused_in_a_signed_in_users_request(self):
		with set_user(self.f.A.staff), patch.object(tenancy, "in_request", return_value=True):
			with self.assertRaises(frappe.PermissionError):
				billing.charge_invoice(self.invoice)


class TestPaidUpAndOldDebt(BillingTestCase):
	"""Re-review R2(b), S1, S2, S4."""

	def test_daily_counts_a_backdated_settlement_entered_after_falling_behind(self):
		# Re-review R3: an advance received earlier but reconciled now has an earlier
		# accounting date; what counts is when it was entered.
		deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice))
		past_due_since = frappe.get_doc("Clinic Account", self.one).past_due_since
		settle_by_hand(self.invoice, posting_date=add_days(past_due_since, -5))
		billing.daily()
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_a_settlement_entered_before_falling_behind_doesnt_count(self):
		settle_by_hand(self.invoice)
		lifecycle.payment_failed(self.one, "synthetic")  # behind since today
		frappe.db.set_value(  # entered two days before the clinic fell behind
			"Payment Ledger Entry",
			{"against_voucher_no": self.invoice, "voucher_no": ["!=", self.invoice]},
			"creation",
			add_days(today(), -2),
		)
		billing.daily()
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_lost_transaction_in_a_listener_step_is_raised_not_logged(self):
		def lost():
			raise transaction.TransactionLost(rolled_back=False)

		frappe.db._disable_transaction_control += 1  # as Frappe runs a doc-event listener
		try:
			with self.assertRaises(transaction.TransactionLost):
				billing._safely(lost)
		finally:
			frappe.db._disable_transaction_control -= 1

	def test_a_lock_wait_timeout_in_a_listener_step_is_only_logged(self):
		# Only the statement failed; the transaction (a clinic admin's cancel) goes on.
		import MySQLdb

		def timed_out():
			raise MySQLdb.OperationalError(1205, "Lock wait timeout exceeded")

		billing._safely(timed_out)

	def test_lost_transaction_in_a_daily_step_doesnt_stop_the_other_clinics(self):
		ran = []

		def lost_and_rolled_back():
			raise transaction.TransactionLost(rolled_back=True)  # atomic() already rolled back

		billing._daily_step("Clinic One", lost_and_rolled_back)
		billing._daily_step("Clinic Two", lambda: ran.append(1))
		self.assertEqual(ran, [1])

	def test_a_dead_connection_stops_the_daily_run(self):
		"""Only when even a full rollback fails (the connection is gone) does the run stop."""
		real_rollback = frappe.db.rollback

		def rollback(*args, **kwargs):
			if kwargs.get("save_point"):
				return real_rollback(*args, **kwargs)
			raise ConnectionError("synthetic: connection lost")

		def lost_in_a_doc_event():
			raise transaction.TransactionLost(rolled_back=False)

		with patch.object(frappe.db, "rollback", side_effect=rollback):
			with self.assertRaises(transaction.TransactionLost) as raised:
				billing._daily_step("Clinic One", lost_in_a_doc_event)
		self.assertFalse(raised.exception.rolled_back)

	def test_daily_makes_a_clinic_paid_by_hand_active(self):
		deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice))
		grace_ends_on = frappe.get_doc("Clinic Account", self.one).grace_ends_on
		with freeze_time(grace_ends_on), patch.object(lifecycle, "_commit"):
			lifecycle.daily()
		self.assertEqual(status(self.one), lifecycle.SUSPENDED)
		settle_by_hand(self.invoice)  # no webhook arrives
		billing.daily()
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_daily_leaves_a_clinic_past_due_before_its_first_invoice(self):
		fresh_account(self.one)  # Trial, no invoice yet
		lifecycle.transition(self.one, lifecycle.PAST_DUE, "synthetic: trial ended", "Scheduler")
		billing.daily()
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_daily_leaves_a_clinic_with_an_unpaid_invoice_past_due(self):
		deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice))
		billing.daily()
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_old_debt_of_a_cancelled_subscription_is_left_to_a_person(self):
		debt = self.invoice  # unpaid when the clinic cancels
		lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		with patch("frappe.enqueue"):
			lifecycle.transition(self.one, lifecycle.ACTIVE, "synthetic: reactivated", "Platform Admin")
		billing.setup_clinic(self.one)  # new Subscription: invoices this month at once
		new = [r.name for r in invoices(self.one) if r.name != debt]
		self.assertEqual(len(new), 1)
		with patch("frappe.enqueue") as enqueue:
			deliver(event(PAYMENT_METHOD_ATTACHED, self.one))
		queued = [c.kwargs["invoice"] for c in enqueue.call_args_list if c.args[0].endswith("charge_invoice")]
		self.assertEqual(queued, new)  # the old debt isn't charged automatically
		self.assertIsNone(billing.charge_invoice(debt))
		self.assertEqual(pay(self.one, new[0]), "Applied")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)  # the old debt doesn't block it

	def test_cancel_after_grace_cant_be_turned_on_while_billing_is_enabled(self):
		ss = frappe.get_doc("Subscription Settings")
		ss.cancel_after_grace = 1
		with self.assertRaises(frappe.ValidationError):
			ss.save()

	def test_a_booked_payment_for_a_cancelled_clinic_is_flagged_as_booked(self):
		title = "Clinic billing: a gateway payment needs a person"
		lifecycle.cancel(self.one, "synthetic: clinic cancelled", "Clinic")
		self.assertEqual(deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice)), "Ignored")
		[message] = frappe.get_all(
			"Error Log", filters={"method": title}, pluck="error", order_by="creation desc", limit=1
		)
		self.assertIn("booked, clinic not reactivated", message)
		self.assertNotIn("not booked", message.replace("booked, clinic not reactivated", ""))

	def test_money_received_but_not_booked_is_flagged_for_a_person(self):
		title = "Clinic billing: a gateway payment needs a person"
		before = frappe.db.count("Error Log", {"method": title})
		self.assertEqual(
			deliver(event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, amount=1)), "Rejected"
		)
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), before + 1)
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice="ACC-SINV-NOPE")), "Rejected")
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), before + 1)  # failures: no money


# --- US3: the Phase 2 path end to end -------------------------------------------------------------------


class TestPhaseTwoPath(BillingTestCase):
	def test_failed_payment_to_suspended_with_export_then_payment_to_active(self):
		with patch.object(lifecycle, "_commit"):
			billing.charge_invoice(self.invoice)
			[charge] = TestGateway.charges
			failed = event(PAYMENT_FAILED, self.one, invoice=self.invoice)
			self.assertEqual(deliver(failed), "Applied")
			self.assertEqual(status(self.one), lifecycle.PAST_DUE)
			self.assertTrue(lifecycle.can(self.one, "write"))  # Past due: everything, with a banner

			grace_ends_on = frappe.get_doc("Clinic Account", self.one).grace_ends_on
			with freeze_time(grace_ends_on):
				lifecycle.daily()
			self.assertEqual(status(self.one), lifecycle.SUSPENDED)
			self.assertTrue(lifecycle.can(self.one, "export"))
			self.assertTrue(lifecycle.can(self.one, "read"))
			self.assertFalse(lifecycle.can(self.one, "create_appointments"))

			# The clinic adds a card: its unpaid invoice is charged again.
			with patch("frappe.enqueue") as enqueue:
				self.assertEqual(deliver(event(PAYMENT_METHOD_ATTACHED, self.one)), "Applied")
			self.assertTrue(profile(self.one).payment_method_on_file)
			queued = [
				c.kwargs["invoice"] for c in enqueue.call_args_list if c.args[0].endswith("charge_invoice")
			]
			self.assertEqual(queued, [self.invoice])

			paid = event(PAYMENT_SUCCEEDED, self.one, invoice=self.invoice, created=int(time.time()) + 1)
			paid["data"]["payment"] = charge["payment"]
			self.assertEqual(deliver(paid), "Applied")
			self.assertEqual(status(self.one), lifecycle.ACTIVE)
			self.assertEqual(invoices(self.one)[0].status, "Paid")


# --- US4: billing data is platform-scoped -----------------------------------------------------------------


CLINIC_ADMIN_ROLE = "Clinic Admin"


class ClinicAdminCase(BillingTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Role", CLINIC_ADMIN_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": CLINIC_ADMIN_ROLE, "desk_access": 1}).insert()
		cls.admin = {}
		for key in ("A", "B"):
			clinic = cls.f[key]
			billing.setup_clinic(clinic.company)
			billing.ensure_gateway_customer(clinic.company)
			user = make_user(f"admin-{key.lower()}@clinic-{key.lower()}.test", [CLINIC_ADMIN_ROLE])
			grant_clinic(user, clinic.company)
			cls.admin[key] = user
		tenancy.clear_membership_cache()

	@contextmanager
	def on_host(self, key, user):
		"""Act as `user` on clinic `key`'s address (api.current_clinic())."""
		with set_user(user), patch.object(tenancy, "in_request", return_value=True):
			frappe.local.clinic_company = self.f[key].company if key else None
			try:
				yield
			finally:
				frappe.local.clinic_company = None


class TestBillingIsolation(ClinicAdminCase):
	def platform_records(self):
		records = [
			("Clinic Billing Profile", self.f.A.company),
			("Clinic Billing Profile", self.f.B.company),
		]
		for key in ("A", "B"):
			p = profile(self.f[key].company)
			records += [("Customer", p.customer), ("Subscription", p.subscription)]
			records += [("Sales Invoice", inv.name) for inv in invoices(self.f[key].company)]
		deliver(event(PAYMENT_SUCCEEDED, self.f.A.company, invoice=invoices(self.f.A.company)[0].name))
		records += [
			("Payment Entry", n)
			for n in frappe.get_all("Payment Entry", {"company": self.platform_company}, pluck="name")
		]
		records += [("Clinic Billing Event", n) for n in frappe.get_all("Clinic Billing Event", pluck="name")]
		attempt = frappe.get_doc(  # a Paystack charge attempt of clinic A (specs/043)
			{
				"doctype": "Clinic Billing Charge Attempt",
				"gateway": "Paystack",
				"idempotency_key": "invoice:ISOLATION:attempt-0",
				"company": self.f.A.company,
				"invoice": invoices(self.f.A.company)[0].name,
				"payment": "cn-isolation",
				"status": "Started",
			}
		).insert()
		records.append(("Clinic Billing Charge Attempt", attempt.name))
		dispute = frappe.get_doc(  # a dispute of clinic A (specs/044)
			{
				"doctype": "Clinic Billing Dispute",
				"gateway": "Paystack",
				"dispute_id": "isolation",
				"company": self.f.A.company,
				"invoice": invoices(self.f.A.company)[0].name,
				"status": "Open",
			}
		).insert()
		records.append(("Clinic Billing Dispute", dispute.name))
		return records

	def test_no_clinic_member_reaches_any_platform_billing_record(self):
		members = [self.f.A.staff, self.f.B.staff, self.admin["A"], self.admin["B"]]
		for doctype, name in self.platform_records():
			for user in members:
				with self.subTest(doctype=doctype, name=name, user=user):
					self.assertEqual(harness.reachable_paths(user, doctype, name), [])

	def test_no_clinic_member_reads_the_billing_settings(self):
		import frappe.client

		for user in (self.f.A.staff, self.admin["A"], self.f.A.client):
			with self.subTest(user=user), set_user(user):
				self.assertFalse(frappe.has_permission("Clinic Billing Settings", "read"))
				with self.assertRaises(frappe.PermissionError):
					frappe.get_doc("Clinic Billing Settings").check_permission("read")
				with self.assertRaises(frappe.PermissionError):
					frappe.client.get("Clinic Billing Settings")

	def test_platform_invoices_are_not_listed_for_clinic_members(self):
		for user in (self.f.A.staff, self.admin["A"]):
			for doctype in (
				"Sales Invoice",
				"Subscription",
				"Payment Entry",
				"Clinic Billing Profile",
				"Clinic Billing Event",
			):
				with self.subTest(user=user, doctype=doctype):
					self.assertEqual(harness.visible_names(user, doctype), [])


class TestClinicAdminEndpoints(ClinicAdminCase):
	def test_admin_sees_only_own_invoices_with_allow_listed_fields(self):
		with self.on_host("A", self.admin["A"]):
			result = portal.overview()
		own = {inv.name for inv in invoices(self.f.A.company)}
		self.assertTrue(own)
		self.assertEqual({inv["name"] for inv in result["invoices"]}, own)
		allowed = {
			"name",
			"posting_date",
			"from_date",
			"to_date",
			"grand_total",
			"outstanding_amount",
			"currency",
			"status",
		}
		self.assertTrue(all(set(inv) <= allowed for inv in result["invoices"]))
		self.assertEqual(result["status"], lifecycle.ACTIVE)
		self.assertIn("payment_method_on_file", result)

	def test_company_is_never_taken_from_arguments(self):
		with self.on_host("A", self.admin["A"]), self.assertRaises(TypeError):
			portal.overview(company=self.f.B.company)

	def test_admin_of_another_clinic_on_this_host_is_refused(self):
		with self.on_host("A", self.admin["B"]), self.assertRaises(frappe.PermissionError):
			portal.overview()

	def test_non_admin_staff_platform_user_and_guest_are_refused(self):
		for key, user in (
			("A", self.f.A.staff),
			(None, self.f.platform),
			("A", "Guest"),
			("A", self.f.A.client),
		):
			with self.subTest(user=user), self.on_host(key, user), self.assertRaises(frappe.PermissionError):
				portal.overview()
			with self.subTest(user=user), self.on_host(key, user), self.assertRaises(frappe.PermissionError):
				portal.cancel_subscription(acknowledge_export_window=1)
		self.assertEqual(status(self.f.A.company), lifecycle.ACTIVE)

	def test_primary_contact_counts_as_admin(self):
		frappe.db.set_value("Clinic Account", self.f.A.company, "primary_contact", self.f.A.staff)
		frappe.clear_document_cache("Clinic Account", self.f.A.company)
		with self.on_host("A", self.f.A.staff):
			self.assertTrue(portal.overview()["invoices"])

	def test_cancel_terms_state_the_90_day_window(self):
		with self.on_host("A", self.admin["A"]):
			terms = portal.cancel_terms()
		self.assertIn("90", terms["message"])
		self.assertEqual(
			getdate(terms["export_until"]), getdate(add_days(today(), lifecycle.PURGE_AFTER_DAYS))
		)

	def test_cancel_needs_acknowledgement_then_cancels_through_the_lifecycle(self):
		company = self.f.A.company
		with self.on_host("A", self.admin["A"]):
			with self.assertRaises(frappe.ValidationError):
				portal.cancel_subscription()
			self.assertEqual(status(company), lifecycle.ACTIVE)
			portal.cancel_subscription(acknowledge_export_window=1)
		self.assertEqual(status(company), lifecycle.CANCELLED)
		last = frappe.get_all(
			"Clinic Lifecycle Event",
			filters={"company": company, "event": "Transition"},
			fields=["to_status", "source", "user"],
			order_by="creation desc",
			limit=1,
		)[0]
		self.assertEqual(
			(last.to_status, last.source, last.user), (lifecycle.CANCELLED, "Clinic", self.admin["A"])
		)
		sub = frappe.get_doc("Subscription", profile(company).subscription)
		self.assertEqual(sub.status, "Cancelled")

	def test_reactivation_starts_a_new_subscription(self):
		company = self.f.B.company
		old = profile(company).subscription
		lifecycle.cancel(company, "synthetic", "Platform Admin")
		self.assertEqual(frappe.db.get_value("Subscription", old, "status"), "Cancelled")
		with patch("frappe.enqueue"):
			lifecycle.transition(company, lifecycle.ACTIVE, "synthetic: reactivated", "Platform Admin")
		billing.setup_clinic(company)  # the job the reactivation queued
		sub = frappe.get_doc("Subscription", profile(company).subscription)
		self.assertNotEqual((sub.name, sub.status), (old, "Cancelled"))

	def test_payment_method_url_is_for_own_gateway_customer(self):
		with self.on_host("A", self.admin["A"]):
			url = portal.payment_method_url()
		self.assertIn(profile(self.f.A.company).gateway_customer, url)


# --- the real endpoint --------------------------------------------------------------------------------


class TestWebhookEndpoint(FrappeAPITestCase):
	"""Through frappe.app: Guest POST, raw body, HTTP status codes. The secret is written to the
	site config for the request's own connection and removed afterwards."""

	TEST_CLIENT = get_test_client(use_cookies=False)
	PATH = "/api/method/clinic_network.billing.webhook.receive"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		update_site_config(gateway.SECRET_KEY, SECRET)
		update_site_config(gateway.ALLOW_TEST_KEY, 1)

	@classmethod
	def tearDownClass(cls):
		update_site_config(gateway.SECRET_KEY, "None")
		update_site_config(gateway.ALLOW_TEST_KEY, "None")
		frappe.db.delete("Clinic Billing Event", {"event_id": ["like", "evt_e2e_%"]})
		frappe.db.commit()  # the endpoint's own connection committed these rows
		super().tearDownClass()

	def post(self, body, headers, host="platform.test"):
		headers = {"Host": host, "X-Frappe-Site-Name": frappe.local.site, **headers}
		return make_request(
			target=self.TEST_CLIENT.post, args=(self.PATH,), kwargs={"data": body, "headers": headers}
		)

	def payload(self):
		return {
			"id": "evt_e2e_" + secrets.token_hex(6),
			"type": PAYMENT_FAILED,
			"created": int(time.time()),
			"data": {"customer": "cus_not_a_clinic", "invoice": None},
		}

	def test_signed_event_is_accepted_and_a_replay_is_a_duplicate(self):
		body, headers = TestGateway.signed(self.payload(), SECRET)
		first = self.post(body, headers)
		self.assertEqual((first.status_code, first.json["message"]["outcome"]), (200, "Ignored"))
		again = self.post(body, headers)
		self.assertEqual((again.status_code, again.json["message"]["outcome"]), (200, "Duplicate"))

	def test_unsigned_tampered_and_expired_requests_are_refused(self):
		payload = self.payload()
		body, headers = TestGateway.signed(payload, SECRET)
		self.assertEqual(self.post(body, {}).status_code, 401)
		self.assertEqual(self.post(body + b" ", headers).status_code, 401)
		old_body, old_headers = TestGateway.signed(payload, SECRET, int(time.time()) - 3600)
		self.assertEqual(self.post(old_body, old_headers).status_code, 401)
		self.assertEqual(self.post(*TestGateway.signed(payload, OTHER_SECRET)).status_code, 401)

	def test_get_is_not_allowed(self):
		response = make_request(
			target=self.TEST_CLIENT.get,
			args=(self.PATH,),
			kwargs={"headers": {"Host": "platform.test", "X-Frappe-Site-Name": frappe.local.site}},
		)
		self.assertNotEqual(response.status_code, 200)


class TestWebhookChangesStatusEndToEnd(FrappeAPITestCase):
	"""A real Guest webhook request moves a clinic to Past due and back. The clinic, its billing and
	the site config are committed for the request's own connection and removed afterwards."""

	TEST_CLIENT = get_test_client(use_cookies=False)
	PATH = TestWebhookEndpoint.PATH
	E2E = ("Billing E2E Clinic (Test)", "BE2T")

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		ensure_fiscal_years()
		cls.platform_company = make_company(*PLATFORM)
		cls.company = make_company(*cls.E2E)
		enable_billing(cls.platform_company)
		frappe.local.conf[gateway.SECRET_KEY] = SECRET
		fresh_account(cls.company, "Active")
		cls.invoice = invoices(cls.company)[0].name
		update_site_config(gateway.SECRET_KEY, SECRET)
		update_site_config(gateway.ALLOW_TEST_KEY, 1)
		frappe.db.commit()  # the endpoint runs on its own connection

	@classmethod
	def tearDownClass(cls):
		update_site_config(gateway.SECRET_KEY, "None")
		update_site_config(gateway.ALLOW_TEST_KEY, "None")
		for doctype in (
			"Clinic Billing Event",
			"Clinic Billing Profile",
			"Clinic Lifecycle Event",
			"Clinic Account",
		):
			frappe.db.delete(doctype, {"company": cls.company})
		frappe.db.set_single_value("Clinic Billing Settings", "enabled", 0)
		frappe.db.commit()
		frappe.local.conf.pop(gateway.SECRET_KEY, None)
		tenancy.clear_membership_cache()
		super().tearDownClass()

	def post(self, payload):
		body, headers = TestGateway.signed(payload, SECRET)
		headers = {"Host": "platform.test", "X-Frappe-Site-Name": frappe.local.site, **headers}
		response = make_request(
			target=self.TEST_CLIENT.post, args=(self.PATH,), kwargs={"data": body, "headers": headers}
		)
		frappe.db.rollback()  # see what the request's connection committed
		return response.status_code, (response.json or {}).get("message", {}).get("outcome")

	def test_a_deadlock_after_booking_is_retried_cleanly(self):
		"""Re-review S7: the first attempt books the Payment Entry, then the database deadlocks;
		the retry starts over in a fresh transaction. One entry, nothing queued or said twice."""
		import threading

		import MySQLdb

		fresh_account(self.company, "Active")
		invoice = invoices(self.company)[0].name
		lifecycle.payment_failed(self.company, "synthetic: behind")
		frappe.db.commit()
		payload = event(PAYMENT_SUCCEEDED, self.company, invoice=invoice)
		body, headers = TestGateway.signed(payload, SECRET)
		real, calls, seen = lifecycle.payment_succeeded, [], {}

		def failed_attempts_job():
			pass

		def deadlock_once(*args, **kwargs):
			calls.append(1)
			if len(calls) == 1:
				frappe.db.after_commit.add(failed_attempts_job)  # work the failed attempt had queued
				frappe.msgprint("synthetic message from the failed attempt")
				frappe.db.sql("rollback")  # as the server does on a deadlock: the savepoint goes too
				raise MySQLdb.OperationalError(1213, "Deadlock found when trying to get lock")
			return real(*args, **kwargs)

		site = frappe.local.site

		def run():
			frappe.init(site)
			frappe.connect()
			try:
				frappe.set_user("Guest")
				seen["outcome"] = webhook.process_with_retry(body, headers)
				seen["queued"] = failed_attempts_job in frappe.db.after_commit._functions
				seen["messages"] = [str(m) for m in frappe.local.message_log]
				frappe.db.commit()
			except Exception as e:
				seen["error"] = repr(e)
				frappe.db.rollback()
			finally:
				frappe.destroy()

		with patch.object(lifecycle, "payment_succeeded", side_effect=deadlock_once):
			thread = threading.Thread(target=run)
			thread.start()
			thread.join(timeout=120)
		self.assertEqual((seen.get("outcome"), len(calls)), ("Applied", 2), seen.get("error"))
		self.assertFalse(seen["queued"])
		self.assertFalse([m for m in seen["messages"] if "failed attempt" in m])
		frappe.db.rollback()
		reference = payload["data"]["payment"]
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": reference, "docstatus": 1}), 1)
		self.assertEqual(status(self.company), lifecycle.ACTIVE)

	def test_two_concurrent_successes_leave_the_clinic_active(self):
		"""Re-review R2(a): two webhooks at once for two invoices, each on its own database
		connection. Each locks the clinic and then reads the latest rows, so the second sees the
		first's payment. (Connections are opened one at a time: Frappe's site set-up isn't
		thread-safe; the webhooks themselves run together.)"""
		import threading

		fresh_account(self.company, "Active")
		first = invoices(self.company)[0].name
		second = second_invoice(first)
		lifecycle.payment_failed(self.company, "synthetic: behind")
		frappe.db.commit()
		now = int(time.time())
		site, opening, start = frappe.local.site, threading.Lock(), threading.Barrier(2)
		results = {}
		signed = {
			invoice: TestGateway.signed(
				event(PAYMENT_SUCCEEDED, self.company, invoice=invoice, created=now), SECRET
			)
			for invoice in (first, second)
		}

		def deliver_on_own_connection(invoice):
			body, headers = signed[invoice]
			try:
				with opening:
					frappe.init(site)
					frappe.connect()
				frappe.set_user("Guest")
				start.wait(timeout=30)
				results[invoice] = webhook.process_with_retry(body, headers)  # what receive() runs
				frappe.db.commit()
			except Exception:
				import traceback

				results[invoice] = traceback.format_exc()
				if getattr(frappe.local, "db", None):
					frappe.db.rollback()
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=deliver_on_own_connection, args=(i,)) for i in (first, second)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=120)
		self.assertEqual(results, {first: "Applied", second: "Applied"})
		frappe.db.rollback()
		self.assertEqual(status(self.company), lifecycle.ACTIVE)
		for invoice in (first, second):
			self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 0)

	def test_failed_then_succeeded_through_real_requests(self):
		fresh_account(self.company, "Active")  # each test of this class sets up its own clinic
		self.invoice = invoices(self.company)[0].name
		frappe.db.commit()
		self.assertEqual(
			self.post(event(PAYMENT_FAILED, self.company, invoice=self.invoice)), (200, "Applied")
		)
		self.assertEqual(status(self.company), lifecycle.PAST_DUE)
		later = int(time.time()) + 1
		self.assertEqual(
			self.post(event(PAYMENT_SUCCEEDED, self.company, invoice=self.invoice, created=later)),
			(200, "Applied"),
		)
		self.assertEqual(status(self.company), lifecycle.ACTIVE)
		self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice, "status"), "Paid")


class TestDeadlockInAListenerDuringTheDailyRun(IntegrationTestCase):
	"""Re-review R6: a real deadlock inside a lifecycle listener (a doc event, where Frappe won't
	roll back) during the daily run costs only that clinic's step; the run goes on. Real
	rollbacks, so the clinics are committed and removed afterwards."""

	CLINICS = (("Deadlock Clinic One (Test)", "DL1T"), ("Deadlock Clinic Two (Test)", "DL2T"))

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_master_key()
		cls.companies = [make_company(*c) for c in cls.CLINICS]
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		for company in cls.companies:
			for doctype in (
				"Clinic Billing Event",
				"Clinic Billing Profile",
				"Clinic Lifecycle Event",
				"Clinic Account",
			):
				frappe.db.delete(doctype, {"company": company})
		frappe.db.commit()
		tenancy.clear_membership_cache()
		super().tearDownClass()

	def setUp(self):
		# Billing stays off here, so the committed clinics get no Customer, Subscription or
		# invoices that would outlive the class.
		with patch.object(billing, "enabled", return_value=False):
			for company in self.companies:
				fresh_account(company, "Active")
		frappe.db.commit()

	def deadlocked_listener(self, company):
		frappe.db.sql("rollback")  # as the server does on a deadlock: transaction and savepoints gone
		raise frappe.QueryDeadlockError("synthetic: deadlock in the listener")

	def run_steps(self, runner):
		one, two = self.companies
		with patch.object(billing, "_cancel_subscription", side_effect=self.deadlocked_listener):
			runner(one, lifecycle.cancel, one, "synthetic: auto-cancel", "Scheduler")
			runner(two, lifecycle.payment_failed, two, "synthetic: next clinic")
		frappe.db.rollback()  # read what the steps committed
		return status(one), status(two)

	def test_the_lifecycle_daily_run_goes_on(self):
		self.assertEqual(
			self.run_steps(lambda company, fn, *args: lifecycle._isolated(company, fn, *args)),
			(lifecycle.ACTIVE, lifecycle.PAST_DUE),
		)

	def test_the_billing_daily_run_goes_on(self):
		self.assertEqual(
			self.run_steps(lambda company, fn, *args: billing._daily_step(company, fn, *args)),
			(lifecycle.ACTIVE, lifecycle.PAST_DUE),
		)
