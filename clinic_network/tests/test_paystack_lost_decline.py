"""A lost decline doesn't block a new card (specs/047-paystack-lost-decline; spec 3.5, spec 8
"Platform billing"). Paystack's HTTP API is the recording double of test_paystack: no network call."""

import json
import re
from unittest.mock import patch

import frappe

from clinic_network import billing, lifecycle
from clinic_network.billing.paystack import PaystackError
from clinic_network.tests.test_billing import status
from clinic_network.tests.test_paystack_lost_answer import ATTEMPT, CHARGE, VERIFY, LostAnswerCase


class LostDeclineCase(LostAnswerCase):
	def a_new_card(self):
		"""The clinic adds another card (its card check's webhook); the unpaid invoice is then charged."""
		self.new_card = self.card_on_file()["authorization"]["authorization_code"]

	def paystack_charges(self, used: list[str], status="success"):
		"""Charge Authorization as Paystack answers it: a reference already used is refused."""

		def charge(payload):
			if payload["reference"] in used:
				raise PaystackError(400, "Duplicate Transaction Reference")
			used.append(payload["reference"])
			return self.charge_data(
				reference=payload["reference"],
				amount=int(payload["amount"]),
				currency=payload["currency"],
				status=status,
				metadata=json.loads(payload["metadata"]),
			)

		self.api.routes[CHARGE] = charge

	def charge_again(self):
		self.api.calls.clear()
		return billing.charge_invoice(self.invoice)

	def rows(self):
		return {r.name: r for r in frappe.get_all(ATTEMPT, {"invoice": self.invoice}, ["*"])}

	def outstanding(self):
		return frappe.db.get_value("Sales Invoice", self.invoice, "outstanding_amount")


class TestANewCardAfterALostAnswer(LostDeclineCase):
	def test_a_lost_decline_then_a_new_card_charges_the_new_card_with_a_fresh_reference(self):
		self.lose_the_answer("failed")
		(first,) = self.attempts()
		self.a_new_card()
		self.paystack_holds("failed")
		self.paystack_charges(used=[first.payment])
		payment = self.charge_again()

		self.assertEqual(self.calls(), [VERIFY, CHARGE])  # read the old attempt first, then one charge
		(sent,) = self.api.to(*CHARGE)
		self.assertEqual(sent["authorization_code"], self.new_card)
		self.assertNotEqual(sent["reference"], first.payment)
		self.assertEqual(payment, sent["reference"])
		self.assertEqual(self.outstanding(), 0)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertEqual(len(self.entries(payment)), 1)
		failed = frappe.get_all(
			"Clinic Billing Event", {"invoice": self.invoice, "event_type": "payment.failed"}, pluck="payment"
		)
		self.assertEqual(failed, [first.payment])  # the old decline, applied once
		rows = self.rows()
		self.assertEqual(rows[first.name].status, "Answered")
		self.assertEqual(len(rows), 2)

		self.charge_again()  # paid: a later job charges nothing
		self.assertEqual(self.api.calls, [])

	def test_a_lost_success_then_a_new_card_charges_nothing(self):
		self.lose_the_answer("success")
		(first,) = self.attempts()
		self.a_new_card()
		self.paystack_holds("success")
		self.paystack_charges(used=[first.payment])
		self.assertIsNone(self.charge_again())
		self.assertEqual(self.calls(), [VERIFY])  # booked from Verify; the new card isn't charged
		self.assertEqual(len(self.entries(first.payment)), 1)
		self.assertEqual(self.outstanding(), 0)
		self.assertEqual([r.status for r in self.attempts()], ["Answered"])

	def test_an_attempt_paystack_never_got_sends_the_new_card_with_its_reference(self):
		def unreachable(_payload):
			raise PaystackError(None, "ConnectTimeout")

		self.api.routes[CHARGE] = unreachable
		with patch("frappe.db.rollback"), self.assertRaises(PaystackError):
			billing.charge_invoice(self.invoice)
		(first,) = self.attempts()
		self.a_new_card()

		def not_found(_payload):
			raise PaystackError(400, "Transaction reference not found")

		self.api.routes[VERIFY] = not_found
		self.paystack_charges(used=[])
		payment = self.charge_again()
		self.assertEqual(self.calls(), [VERIFY, CHARGE])
		self.assertEqual(payment, first.payment)  # never used: the new card takes it
		(sent,) = self.api.to(*CHARGE)
		self.assertEqual(sent["authorization_code"], self.new_card)
		self.assertEqual(self.outstanding(), 0)
		(row,) = self.attempts()
		self.assertEqual((row.name, row.status), (first.name, "Started"))

	def test_an_old_attempt_still_processing_leaves_the_new_card_to_a_person(self):
		self.lose_the_answer("failed")
		self.age(hours=5)
		(first,) = self.attempts()
		self.a_new_card()
		self.paystack_holds("ongoing")
		self.paystack_charges(used=[first.payment])
		with patch("frappe.log_error") as log:
			self.assertIsNone(self.charge_again())
		self.assertEqual(self.calls(), [VERIFY])  # never charged: the old charge may still succeed
		self.assertIn("new card", log.call_args.kwargs["title"])
		self.assertIn(self.invoice, log.call_args.kwargs["message"])
		(row,) = self.attempts()
		self.assertEqual(row.status, "Started")  # the daily repair still reads it
		self.assertEqual(row.started_at, first.started_at)  # its hour and 3 days still count from then
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_paystack_unreachable_leaves_the_new_card_to_a_person(self):
		self.lose_the_answer("failed")
		self.a_new_card()

		def down(_payload):
			raise PaystackError(503, "Service unavailable")

		self.api.routes[VERIFY] = down
		self.paystack_charges(used=[])
		with patch("frappe.log_error") as log:
			self.assertIsNone(self.charge_again())
		self.assertEqual(self.calls(), [VERIFY])
		self.assertIn("new card", log.call_args.kwargs["title"])
		self.assertEqual([r.status for r in self.attempts()], ["Started"])

	def test_a_transaction_that_isnt_this_invoices_goes_to_a_person(self):
		self.lose_the_answer("failed")
		self.a_new_card()
		self.paystack_holds("failed", invoice="ACC-SINV-ANOTHER")
		self.paystack_charges(used=[])
		with patch("frappe.log_error"):
			self.assertIsNone(self.charge_again())
		self.assertEqual(self.calls(), [VERIFY])
		self.assertEqual([r.status for r in self.attempts()], ["Needs a person"])
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"invoice": self.invoice}))


class TestTheSameCard(LostDeclineCase):
	def test_the_same_card_sent_again_reads_the_first_transaction_without_verify_first(self):
		self.lose_the_answer("failed")
		(first,) = self.attempts()
		self.paystack_holds("failed")
		self.paystack_charges(used=[first.payment])
		self.charge_again()  # a retried job, same card: A1d's duplicate path
		self.assertEqual(self.calls(), [CHARGE, VERIFY])
		self.assertEqual(self.api.to(*CHARGE)[0]["reference"], first.payment)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertEqual(len(self.attempts()), 1)

	def test_an_attempt_recorded_without_a_card_is_read_first(self):
		self.lose_the_answer("failed")
		(first,) = self.attempts()
		frappe.db.set_value(ATTEMPT, first.name, "card", None)  # a row from before specs/047
		self.paystack_holds("failed")
		self.paystack_charges(used=[first.payment])
		self.charge_again()
		self.assertEqual(self.calls(), [VERIFY, CHARGE])
		self.assertNotEqual(self.api.to(*CHARGE)[0]["reference"], first.payment)

	def test_the_attempt_keeps_a_keyed_hash_of_the_card_never_the_card(self):
		self.answer("success")
		billing.charge_invoice(self.invoice)
		(row,) = self.rows().values()
		secret = frappe.get_doc("Clinic Billing Profile", self.one).get_password("gateway_payment_method")
		code = json.loads(secret)["authorization_code"]
		self.assertTrue(re.fullmatch(r"[0-9a-f]{40}", row.card))
		self.assertNotIn(code, json.dumps(row, default=str))
		with patch("clinic_network.crypto.derived_key", return_value=b"another site"):
			self.assertNotEqual(billing.card_mark(secret), row.card)
