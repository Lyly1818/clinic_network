"""Re-reading a lost Paystack charge answer (specs/043-paystack-lost-charge; spec 3.5, spec 8
"Platform billing"). Paystack's HTTP API is the recording double of test_paystack: no network call."""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from clinic_network import billing, lifecycle
from clinic_network.billing.paystack import PaystackError
from clinic_network.tests.test_billing import status
from clinic_network.tests.test_paystack import PaystackCase

ATTEMPT = "Clinic Billing Charge Attempt"
CHARGE = ("POST", "/transaction/charge_authorization")
VERIFY = ("GET", "/transaction/verify/")


class LostAnswerCase(PaystackCase):
	def setUp(self):
		super().setUp()
		self.cents = self.outstanding_cents()
		self.card_on_file()

	def answer(self, status="success"):
		def charge(payload):
			return self.charge_data(
				reference=payload["reference"],
				amount=int(payload["amount"]),
				currency=payload["currency"],
				status=status,
				metadata=json.loads(payload["metadata"]),
			)

		self.api.routes[CHARGE] = charge

	def paystack_holds(self, status="success", invoice=None):
		"""Verify answers with the charge Paystack holds for the reference it is asked about."""

		def verify(_payload):
			(attempt,) = self.attempts()
			self.held = self.charge_data(
				reference=attempt.payment,
				amount=self.cents,
				status=status,
				metadata={"purpose": "invoice", "invoice": invoice or self.invoice},
			)
			return self.held

		self.api.routes[VERIFY] = verify

	def lose_the_answer(self, status="failed"):
		"""Paystack answers, and the answer never reaches the database (the job died, or the
		database turned it away three times)."""
		self.answer(status)
		with (
			patch.object(billing, "apply_event", side_effect=RuntimeError("worker lost")),
			patch("frappe.db.rollback"),
			patch("frappe.log_error"),
			self.assertRaises(RuntimeError),
		):
			billing.charge_invoice(self.invoice)
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"invoice": self.invoice}))

	def attempts(self):
		return frappe.get_all(
			ATTEMPT,
			filters={"invoice": self.invoice},
			fields=["name", "status", "payment", "company", "gateway", "started_at"],
		)

	def age(self, **delta):
		for row in self.attempts():
			frappe.db.set_value(ATTEMPT, row.name, "started_at", now_datetime() - timedelta(**delta))

	def repair(self):
		self.api.calls.clear()
		billing.repair_lost_answers()

	def calls(self):
		return [(m, p.rsplit("/", 1)[0] + "/" if m == "GET" else p) for m, p, _payload in self.api.calls]


class TestAttemptRecord(LostAnswerCase):
	def test_an_attempt_is_recorded_and_committed_before_paystack_is_called(self):
		seen = []
		answer = self.charge_data

		def charge(payload):
			seen.append((self.attempts(), list(commits.mock_calls)))
			return answer(
				reference=payload["reference"],
				amount=int(payload["amount"]),
				metadata=json.loads(payload["metadata"]),
			)

		self.api.routes[CHARGE] = charge
		with patch.object(billing, "_commit") as commits:
			payment = billing.charge_invoice(self.invoice)
		((rows, commits_before),) = seen
		self.assertEqual(len(rows), 1)
		self.assertEqual((rows[0].status, rows[0].payment), ("Started", payment))
		self.assertEqual((rows[0].company, rows[0].gateway), (self.one, "Paystack"))
		self.assertTrue(commits_before, "the attempt must be committed before the call")

	def test_the_test_gateway_records_no_attempt(self):
		from clinic_network.billing.gateway import TestGateway

		frappe.db.set_value("Clinic Billing Profile", self.one, "gateway", "Test")
		with patch.object(TestGateway, "charge", wraps=TestGateway().charge):
			billing.charge_invoice(self.invoice)
		self.assertEqual(self.attempts(), [])


class TestRepair(LostAnswerCase):
	def test_a_lost_decline_is_read_again_and_applied_once(self):
		self.lose_the_answer("failed")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.age(hours=2)
		self.paystack_holds("failed")
		self.repair()
		self.assertEqual(self.calls(), [VERIFY])  # read only: never charged again
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual([r.status for r in self.attempts()], ["Answered"])
		self.assertEqual(frappe.db.count("Clinic Billing Event", {"invoice": self.invoice}), 1)
		self.repair()
		self.assertEqual(self.api.calls, [])  # answered: never read again

	def test_a_lost_success_is_booked_once(self):
		self.lose_the_answer("success")
		self.age(hours=2)
		self.paystack_holds("success")
		self.repair()
		self.assertEqual(self.calls(), [VERIFY])
		self.assertEqual(len(self.entries(self.held["reference"])), 1)
		self.assertEqual(self.deliver(self.held), "Duplicate")  # its webhook, arriving late
		self.assertEqual(len(self.entries(self.held["reference"])), 1)

	def test_an_applied_answer_is_marked_answered_without_a_call(self):
		self.answer("success")
		billing.charge_invoice(self.invoice)
		self.age(hours=2)
		self.repair()
		self.assertEqual(self.api.calls, [])
		self.assertEqual([r.status for r in self.attempts()], ["Answered"])

	def test_a_recent_attempt_is_left_alone(self):
		self.lose_the_answer("failed")
		self.age(minutes=20)
		self.paystack_holds("failed")
		self.repair()
		self.assertEqual(self.api.calls, [])
		self.assertEqual([r.status for r in self.attempts()], ["Started"])

	def test_a_charge_paystack_never_got_is_closed_and_can_be_sent_again(self):
		def unreachable(_payload):
			raise PaystackError(None, "ConnectTimeout")

		self.api.routes[CHARGE] = unreachable
		with patch("frappe.db.rollback"), self.assertRaises(PaystackError):
			billing.charge_invoice(self.invoice)
		(first,) = self.attempts()

		def not_found(_payload):
			raise PaystackError(400, "Transaction reference not found")

		self.api.routes[VERIFY] = not_found
		self.age(hours=2)
		self.repair()
		self.assertEqual(self.calls(), [VERIFY])
		self.assertEqual([r.status for r in self.attempts()], ["No charge"])
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

		self.answer("success")  # the same attempt sent again (a new card queues the unpaid invoices)
		billing.charge_invoice(self.invoice)
		self.assertEqual(self.api.to(*CHARGE)[-1]["reference"], first.payment)
		(row,) = self.attempts()
		self.assertEqual((row.name, row.status), (first.name, "Started"))

	def test_a_charge_still_processing_goes_to_a_person_after_three_days(self):
		self.lose_the_answer("failed")
		self.paystack_holds("ongoing")
		self.age(days=2)
		self.repair()
		self.assertEqual([r.status for r in self.attempts()], ["Started"])  # read again tomorrow
		self.age(days=3, minutes=1)
		with patch("frappe.log_error") as log:
			self.repair()
		self.assertEqual([r.status for r in self.attempts()], ["Needs a person"])
		self.assertIn(self.invoice, log.call_args.kwargs["message"])
		self.repair()
		self.assertEqual(self.api.calls, [])
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_paystack_unreachable_is_read_again_tomorrow(self):
		self.lose_the_answer("failed")

		def down(_payload):
			raise PaystackError(503, "Service unavailable")

		self.api.routes[VERIFY] = down
		self.age(hours=2)
		self.repair()
		self.assertEqual([r.status for r in self.attempts()], ["Started"])

	def test_a_transaction_that_isnt_this_invoices_goes_to_a_person(self):
		self.lose_the_answer("failed")
		self.paystack_holds("failed", invoice="ACC-SINV-ANOTHER")
		self.age(hours=2)
		with patch("frappe.log_error") as log:
			self.repair()
		self.assertEqual([r.status for r in self.attempts()], ["Needs a person"])
		self.assertIn(self.invoice, log.call_args.kwargs["message"])
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"invoice": self.invoice}))

	def test_one_failing_attempt_doesnt_stop_the_others(self):
		self.lose_the_answer("failed")
		self.age(hours=2)
		self.paystack_holds("failed")
		real = billing._reread_attempt
		seen = []

		def first_fails(name):
			seen.append(name)
			if len(seen) == 1:
				raise RuntimeError("boom")
			return real(name)

		frappe.get_doc(  # another clinic's stale attempt, read first
			{
				"doctype": ATTEMPT,
				"gateway": "Paystack",
				"idempotency_key": "invoice:ACC-SINV-ZZZ:attempt-0",
				"invoice": "ACC-SINV-ZZZ",
				"payment": "cn-unknown",
				"gateway_customer": "CUS_other",
				"status": "Started",
				"started_at": now_datetime() - timedelta(days=1),
			}
		).insert()
		with (
			patch.object(billing, "_reread_attempt", side_effect=first_fails),
			patch("frappe.log_error"),
		):
			billing.repair_lost_answers()
		self.assertEqual(len(seen), 2)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_the_daily_job_runs_the_repair(self):
		with patch.object(billing, "repair_lost_answers") as repair:
			billing.daily()
		repair.assert_called_once()
