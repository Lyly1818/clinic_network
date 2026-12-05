"""The Paystack gateway (A1d; specs/034-solo-plans/a1d-paystack.md; spec 3.5, spec 8 "Platform
billing"). Paystack's HTTP API is replaced by a recording double: no network call, synthetic keys."""

import json
import re
import secrets
import time
from datetime import UTC, datetime
from unittest.mock import patch

import frappe

from clinic_network import billing, lifecycle
from clinic_network.billing import gateway, paystack, portal, webhook
from clinic_network.billing.gateway import GatewayEvent, WebhookRejected
from clinic_network.billing.paystack import CARD_CHECK, PaystackError, PaystackGateway
from clinic_network.tests.test_billing import (
	BillingTestCase,
	invoices,
	profile,
	set_plan,
	status,
)

SECRET_KEY = "sk_test_" + secrets.token_hex(20)  # synthetic
SIGNING_SECRET = "whsec_" + secrets.token_hex(24)  # synthetic
REFUND_JOB = "clinic_network.billing.refund_setup_charge"


def iso_now() -> str:
	return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakePaystack:
	"""Records each API call; answers from `routes`: {(method, path): data or callable}."""

	def __init__(self):
		self.calls: list[tuple[str, str, dict | None]] = []
		self.routes: dict = {}

	def __call__(self, method, path, payload=None):
		self.calls.append((method, path, payload))
		answer = self.routes.get((method, path))
		if answer is None:  # a route ending in "/" answers every path under it
			answer = next(
				(
					a
					for (m, p), a in self.routes.items()
					if m == method and p.endswith("/") and path.startswith(p)
				),
				None,
			)
		if answer is None:
			raise AssertionError(f"unexpected Paystack call {method} {path}")
		return answer(payload) if callable(answer) else answer

	def to(self, method, path):
		return [payload for m, p, payload in self.calls if (m, p) == (method, path)]


class PaystackCase(BillingTestCase):
	def setUp(self):
		super().setUp()
		frappe.local.conf["paystack_secret_key"] = SECRET_KEY
		frappe.local.conf["paystack_webhook_secret"] = SIGNING_SECRET
		self.addCleanup(frappe.local.conf.pop, "paystack_secret_key", None)
		self.addCleanup(frappe.local.conf.pop, "paystack_webhook_secret", None)
		set_plan("Clinic", gateway="Paystack")  # the settings now use Paystack (webhook dispatch)
		self.customer = "CUS_" + secrets.token_hex(8)
		self.email = "billing@one.example"
		frappe.db.set_value(
			"Clinic Billing Profile",
			self.one,
			{"gateway": "Paystack", "gateway_customer": self.customer},
		)
		self.api = FakePaystack()
		self.api_patch = patch.object(PaystackGateway, "_request", side_effect=self.api)
		self.api_patch.start()
		self.addCleanup(self.api_patch.stop)

	# --- payloads ---------------------------------------------------------------------------

	def charge_data(self, *, reference, amount, currency="USD", status="success", metadata=None, **extra):
		return {
			"id": int(time.time() * 1000) + secrets.randbelow(1000),
			"status": status,
			"reference": reference,
			"amount": amount,
			"currency": currency,
			"paid_at": iso_now(),
			"created_at": iso_now(),
			"channel": "card",
			"gateway_response": "Approved" if status == "success" else "Declined",
			"metadata": json.dumps(metadata or {}),
			"customer": {"customer_code": self.customer, "email": self.email},
			"authorization": {
				"authorization_code": "AUTH_" + secrets.token_hex(5),
				"brand": "visa",
				"last4": "4081",
				"channel": "card",
				"reusable": True,
				"signature": "SIG_" + secrets.token_hex(6),
			},
			**extra,
		}

	def deliver(self, data, event="charge.success", secret=SIGNING_SECRET, timestamp=None):
		body, headers = PaystackGateway.signed({"event": event, "data": data}, secret, timestamp)
		return webhook.process(body, headers)

	def outstanding_cents(self, invoice=None):
		value = frappe.db.get_value("Sales Invoice", invoice or self.invoice, "outstanding_amount")
		return billing.minor_units(value)

	def entries(self, reference):
		return frappe.get_all("Payment Entry", {"reference_no": reference, "docstatus": 1}, pluck="name")

	def card_on_file(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		with patch("frappe.enqueue"):
			self.assertEqual(self.deliver(data), "Applied")
		return data


class TestWebhookSignature(PaystackCase):
	def invoice_payment(self):
		return self.charge_data(
			reference="cn-" + secrets.token_hex(8),
			amount=self.outstanding_cents(),
			metadata={"purpose": "invoice", "invoice": self.invoice},
		)

	def refused(self, body, headers):
		with self.assertRaises(WebhookRejected) as caught:
			webhook.process(body, headers)
		self.assertEqual(str(caught.exception), "Webhook rejected")
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"company": self.one}))

	def test_a_signed_charge_success_books_the_invoice_once(self):
		data = self.invoice_payment()
		self.assertEqual(self.deliver(data), "Applied")
		self.assertEqual(len(self.entries(data["reference"])), 1)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertEqual(self.deliver(data), "Duplicate")  # Paystack's retry or a resend
		self.assertEqual(len(self.entries(data["reference"])), 1)

	def test_any_matching_v1_is_enough_during_a_secret_rotation(self):
		data = self.invoice_payment()
		body, headers = PaystackGateway.signed({"event": "charge.success", "data": data}, SIGNING_SECRET)
		t = headers["Paystack-Signature"].split(",")[0]
		good = headers["Paystack-Signature"].split(",", 1)[1]
		headers["Paystack-Signature"] = f"{t},v1=whk_old:{'0' * 128},{good}"
		self.assertEqual(webhook.process(body, headers), "Applied")

	def test_forged_stale_unsigned_and_legacy_only_webhooks_get_one_answer(self):
		data = self.invoice_payment()
		payload = {"event": "charge.success", "data": data}
		body, headers = PaystackGateway.signed(payload, "whsec_" + secrets.token_hex(24))
		self.refused(body, headers)  # another secret
		body, headers = PaystackGateway.signed(payload, SIGNING_SECRET, int(time.time()) - 301)
		self.refused(body, headers)  # outside the tolerance
		body, headers = PaystackGateway.signed(payload, SIGNING_SECRET)
		self.refused(body + b" ", headers)  # the body changed
		self.refused(body, {})  # no signature
		import hashlib
		import hmac

		legacy = hmac.new(SECRET_KEY.encode(), body, hashlib.sha512).hexdigest()
		self.refused(body, {"x-paystack-signature": legacy})  # no timestamp: not accepted
		frappe.local.conf.pop("paystack_webhook_secret")
		body, headers = PaystackGateway.signed(payload, SIGNING_SECRET)
		self.refused(body, headers)  # no signing secret configured

	def test_an_unsigned_json_body_never_reaches_billing(self):
		with patch.object(billing, "apply_event") as apply:
			body = b'{"event":"charge.success","data":{}}'
			header = f"t={int(time.time())},v1=whk_test:{'0' * 128}"  # well formed: the HMAC refuses it
			self.refused(body, {"Paystack-Signature": header})
		apply.assert_not_called()

	def test_a_timestamp_in_the_future_is_refused(self):
		body, headers = PaystackGateway.signed(
			{"event": "charge.success", "data": self.invoice_payment()},
			SIGNING_SECRET,
			int(time.time()) + 301,
		)
		self.refused(body, headers)

	def test_a_test_signed_event_cant_touch_a_paystack_clinic(self):
		from clinic_network.tests.test_billing import PAYMENT_FAILED, deliver, event

		# The Test gateway's secret is configured (staging); the event names this clinic's customer.
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice)), "Ignored")
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def test_a_clinic_keeps_its_gateways_webhooks_after_its_row_moves_on(self):
		set_plan("Clinic", gateway="Test")  # new clinics on Test; this clinic stays on Paystack
		frappe.db.set_single_value("Clinic Billing Settings", "gateway", "Test")
		frappe.clear_document_cache("Clinic Billing Settings")
		self.assertEqual(self.deliver(self.invoice_payment()), "Applied")

	def test_the_test_gateway_still_answers_on_its_own_header(self):
		from clinic_network.tests.test_billing import PAYMENT_FAILED, deliver, event

		set_plan("Clinic", gateway="Test")
		frappe.db.set_value("Clinic Billing Profile", self.one, "gateway", "Test")
		frappe.db.set_value("Clinic Billing Profile", self.one, "gateway_customer", "cus_one")
		frappe.clear_document_cache("Clinic Billing Profile", self.one)
		self.assertEqual(deliver(event(PAYMENT_FAILED, self.one, invoice=self.invoice)), "Applied")

	def test_other_events_are_recorded_as_ignored(self):
		data = {"id": 99, "status": "processed", "customer": {"customer_code": self.customer}}
		self.assertEqual(self.deliver(data, event="refund.processed"), "Ignored")


class TestCardCheck(PaystackCase):
	def test_the_card_page_starts_a_card_check_of_the_minimum_amount(self):
		self.api.routes[("GET", f"/customer/{self.customer}")] = {"email": self.email}
		self.api.routes[("POST", "/transaction/initialize")] = {
			"authorization_url": "https://checkout.paystack.com/abc",
			"reference": "x",
		}
		url = PaystackGateway().payment_method_url(
			customer=self.customer, return_url="https://platform.test/app/clinic-billing", currency="USD"
		)
		self.assertEqual(url, "https://checkout.paystack.com/abc")
		(sent,) = self.api.to("POST", "/transaction/initialize")
		self.assertEqual(
			(sent["email"], sent["amount"], sent["currency"], sent["channels"]),
			(self.email, "200", "USD", ["card"]),
		)
		self.assertEqual(sent["callback_url"], "https://platform.test/app/clinic-billing")
		self.assertEqual(json.loads(sent["metadata"])["purpose"], CARD_CHECK)
		self.assertRegex(sent["reference"], r"^[A-Za-z0-9.=-]+$")

	def test_zar_card_check_is_one_rand(self):
		self.api.routes[("GET", f"/customer/{self.customer}")] = {"email": self.email}
		self.api.routes[("POST", "/transaction/initialize")] = {"authorization_url": "https://x"}
		PaystackGateway().payment_method_url(customer=self.customer, return_url="https://r", currency="ZAR")
		(sent,) = self.api.to("POST", "/transaction/initialize")
		self.assertEqual((sent["amount"], sent["currency"]), ("100", "ZAR"))

	def test_a_reusable_card_is_stored_encrypted_and_the_check_refunded(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		with patch("frappe.enqueue") as enqueue:
			self.assertEqual(self.deliver(data), "Applied")
		doc = profile(self.one)
		self.assertEqual(doc.payment_method_on_file, 1)
		self.assertEqual(doc.payment_method_label, "visa 4081")
		stored = json.loads(doc.get_password("gateway_payment_method"))
		self.assertEqual(
			stored,
			{
				"authorization_code": data["authorization"]["authorization_code"],
				"email": self.email,
				"card_check": data["reference"],  # each card add is told apart (specs/047)
			},
		)
		self.assertNotIn(  # never in the row itself
			"AUTH_", str(frappe.db.get_value("Clinic Billing Profile", self.one, "gateway_payment_method"))
		)
		refunds = [c.kwargs for c in enqueue.call_args_list if c.args and c.args[0] == REFUND_JOB]
		self.assertEqual(len(refunds), 1)
		self.assertEqual((refunds[0]["gateway"], refunds[0]["payment"]), ("Paystack", data["reference"]))
		self.assertTrue(refunds[0]["enqueue_after_commit"])

		self.api.routes[("POST", "/refund")] = {"status": "pending"}
		billing.refund_setup_charge(gateway="Paystack", payment=data["reference"])
		(sent,) = self.api.to("POST", "/refund")
		self.assertEqual(sent["transaction"], data["reference"])
		self.assertRegex(sent["reference"], r"^[A-Za-z0-9_-]{8,64}$")

	def test_a_resent_card_check_queues_one_refund(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		with patch("frappe.enqueue") as enqueue:
			self.assertEqual(self.deliver(data), "Applied")
			self.assertEqual(self.deliver(data), "Duplicate")
		self.assertEqual(len([c for c in enqueue.call_args_list if c.args and c.args[0] == REFUND_JOB]), 1)

	def test_a_repeated_refund_reference_counts_as_done(self):
		def duplicate(_payload):
			raise PaystackError(400, "Duplicate Refund Reference")

		self.api.routes[("POST", "/refund")] = duplicate
		with patch("frappe.log_error") as log:
			billing.refund_setup_charge(gateway="Paystack", payment="cn-chk-1")
		log.assert_not_called()

	def test_a_refused_refund_is_left_to_a_person(self):
		def refused(_payload):
			raise PaystackError(400, "Transaction has been fully reversed")

		self.api.routes[("POST", "/refund")] = refused
		with patch("frappe.log_error") as log:
			billing.refund_setup_charge(gateway="Paystack", payment="cn-chk-1")  # doesn't raise
		self.assertIn("by hand", log.call_args.kwargs["title"])
		self.assertIn("cn-chk-1", log.call_args.kwargs["message"])

	def test_a_card_that_cant_be_reused_isnt_stored_but_is_refunded(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		data["authorization"]["reusable"] = False
		with patch("frappe.enqueue") as enqueue:
			self.deliver(data)
		self.assertFalse(profile(self.one).payment_method_on_file)
		self.assertFalse(profile(self.one).get_password("gateway_payment_method", raise_exception=False))
		self.assertTrue([c for c in enqueue.call_args_list if c.args and c.args[0] == REFUND_JOB])

	def test_a_new_card_queues_the_unpaid_invoices(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		with patch("frappe.enqueue") as enqueue:
			self.deliver(data)
		charged = [
			c.kwargs["invoice"]
			for c in enqueue.call_args_list
			if c.args and c.args[0] == "clinic_network.billing.charge_invoice"
		]
		self.assertIn(self.invoice, charged)


class TestChargingTheSavedCard(PaystackCase):
	def answer(self, status="success"):
		def charge(payload):
			self.answered = self.charge_data(
				reference=payload["reference"],
				amount=int(payload["amount"]),
				currency=payload["currency"],
				status=status,
				metadata=json.loads(payload["metadata"]),
			)
			return self.answered

		self.api.routes[("POST", "/transaction/charge_authorization")] = charge

	def test_no_card_on_file_means_no_call(self):
		self.assertIsNone(billing.charge_invoice(self.invoice))
		self.assertEqual(self.api.calls, [])

	def test_the_saved_card_is_charged_and_a_success_booked_once(self):
		card = self.card_on_file()
		self.answer("success")
		payment = billing.charge_invoice(self.invoice)
		(sent,) = self.api.to("POST", "/transaction/charge_authorization")
		self.assertEqual(sent["authorization_code"], card["authorization"]["authorization_code"])
		self.assertEqual(sent["email"], self.email)
		self.assertEqual((sent["amount"], sent["currency"]), (str(self.outstanding_cents_at_start), "USD"))
		self.assertTrue(re.fullmatch(r"[A-Za-z0-9.=-]+", sent["reference"]))
		self.assertEqual(json.loads(sent["metadata"])["invoice"], self.invoice)
		self.assertEqual(payment, sent["reference"])
		self.assertEqual(len(self.entries(payment)), 1)  # booked from the answer, no webhook needed
		self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice, "outstanding_amount"), 0)

		# the webhook for the same charge arrives later: a duplicate
		self.assertEqual(self.deliver(self.answered), "Duplicate")
		self.assertEqual(len(self.entries(payment)), 1)

	def test_a_declined_answer_makes_the_clinic_past_due(self):
		self.card_on_file()
		self.answer("failed")
		billing.charge_invoice(self.invoice)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)
		self.assertGreater(frappe.db.get_value("Sales Invoice", self.invoice, "outstanding_amount"), 0)

	def test_a_retried_job_reads_the_existing_transaction(self):
		self.card_on_file()

		def duplicate(payload):
			raise PaystackError(400, "Duplicate Transaction Reference")

		def verify(_payload):
			(sent,) = self.api.to("POST", "/transaction/charge_authorization")
			return self.charge_data(
				reference=sent["reference"],
				amount=int(sent["amount"]),
				metadata={"purpose": "invoice", "invoice": self.invoice},
			)

		self.api.routes[("POST", "/transaction/charge_authorization")] = duplicate
		self.api.routes[("GET", "/transaction/verify/")] = verify
		payment = billing.charge_invoice(self.invoice)
		self.assertEqual(self.api.calls[-1][:2], ("GET", f"/transaction/verify/{payment}"))
		self.assertEqual(len(self.entries(payment)), 1)

	def test_another_cards_decline_found_by_reference_tells_a_person(self):
		"""Review of 047, I1: the earlier card's call won the reference while the new card's was sent."""
		self.card_on_file()

		def duplicate(payload):
			raise PaystackError(400, "Duplicate Transaction Reference")

		def verify(_payload):
			(sent,) = self.api.to("POST", "/transaction/charge_authorization")
			return self.charge_data(  # made with another card: charge_data's authorization is new
				reference=sent["reference"],
				amount=int(sent["amount"]),
				status="failed",
				metadata={"purpose": "invoice", "invoice": self.invoice},
			)

		self.api.routes[("POST", "/transaction/charge_authorization")] = duplicate
		self.api.routes[("GET", "/transaction/verify/")] = verify
		with patch("frappe.log_error") as log:
			billing.charge_invoice(self.invoice)
		titles = [c.kwargs.get("title") for c in log.call_args_list]
		self.assertIn("Clinic billing: a new card wasn't charged", titles)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)  # its decline is still applied

	def test_the_webhook_arriving_before_the_answer_books_once(self):
		self.card_on_file()

		def charge(payload):
			data = self.charge_data(
				reference=payload["reference"],
				amount=int(payload["amount"]),
				metadata=json.loads(payload["metadata"]),
			)
			self.assertEqual(self.deliver(data), "Applied")  # the webhook wins the race
			return data

		self.api.routes[("POST", "/transaction/charge_authorization")] = charge
		payment = billing.charge_invoice(self.invoice)
		self.assertEqual(len(self.entries(payment)), 1)
		self.assertEqual(
			frappe.db.count("Clinic Billing Event", {"company": self.one, "event_type": "payment.succeeded"}),
			1,
		)

	def test_a_transaction_found_by_reference_must_be_this_invoices(self):
		self.card_on_file()

		def duplicate(payload):
			raise PaystackError(400, "Duplicate Transaction Reference")

		def verify(_payload):
			(sent,) = self.api.to("POST", "/transaction/charge_authorization")
			return self.charge_data(  # another site's invoice of the same name, say
				reference=sent["reference"],
				amount=int(sent["amount"]),
				metadata={"purpose": "invoice", "invoice": "ACC-SINV-OTHER"},
			)

		self.api.routes[("POST", "/transaction/charge_authorization")] = duplicate
		self.api.routes[("GET", "/transaction/verify/")] = verify
		with self.assertRaises(PaystackError):
			billing.charge_invoice(self.invoice)
		self.assertFalse(frappe.db.exists("Clinic Billing Event", {"invoice": self.invoice}))

	def test_references_differ_between_sites(self):
		key = "invoice:ACC-SINV-1:attempt-0"
		here = paystack.transaction_reference(key)
		self.assertEqual(paystack.transaction_reference(key), here)
		with patch("clinic_network.crypto.derived_key", return_value=b"another site's master key"):
			self.assertNotEqual(paystack.transaction_reference(key), here)
		self.assertTrue(re.fullmatch(r"[A-Za-z0-9.=-]+", here))

	def test_an_answer_the_database_turns_away_is_applied_again(self):
		self.card_on_file()
		self.answer("failed")
		changed = Exception(1020, "Record has changed since last read")
		apply = billing.apply_event
		calls = []

		def flaky(event, gateway_name):
			calls.append(event.id)
			if len(calls) == 1:
				raise changed
			return apply(event, gateway_name)

		with patch.object(billing, "apply_event", side_effect=flaky), patch("frappe.db.rollback"):
			billing.charge_invoice(self.invoice)
		self.assertEqual(len(calls), 2)
		self.assertEqual(status(self.one), lifecycle.PAST_DUE)

	def test_an_answer_that_cant_be_applied_is_left_to_a_person(self):
		self.card_on_file()
		self.answer("failed")
		with (
			patch.object(billing, "apply_event", side_effect=ValueError("boom")),
			patch("frappe.db.rollback"),
			patch("frappe.log_error") as log,
			self.assertRaises(ValueError),
		):
			billing.charge_invoice(self.invoice)
		self.assertIn("needs a person", log.call_args.kwargs["title"])
		self.assertIn(self.invoice, log.call_args.kwargs["message"])
		self.assertTrue(log.call_args.kwargs["defer_insert"])  # survives the job's rollback

	def test_the_saved_card_never_appears_in_a_traceback(self):
		card = self.card_on_file()
		code = card["authorization"]["authorization_code"]

		def down(_payload):
			raise PaystackError(500, "Service unavailable")

		self.api.routes[("POST", "/transaction/charge_authorization")] = down
		with patch.dict(frappe.local.conf, {"developer_mode": 1}):  # tracebacks with variables
			try:
				billing.charge_invoice(self.invoice)
			except PaystackError:
				trace = frappe.get_traceback(with_context=True)
		# the app's own frames (the test's and the mock's hold the card by design)
		frames = [f for f in trace.split('  File "')[1:] if "/clinic_network/billing/" in f.split('"')[0]]
		self.assertEqual(len(frames), 2)  # charge_invoice, PaystackGateway.charge
		for frame in frames:
			self.assertNotIn(code, frame)
		event = GatewayEvent(id="e", type="t", created=1, customer="c", payment_method=json.dumps(card))
		self.assertNotIn(code, repr(event))

	def test_a_pending_answer_waits_for_the_webhook(self):
		self.card_on_file()
		self.answer("ongoing")
		payment = billing.charge_invoice(self.invoice)
		self.assertTrue(payment)
		self.assertEqual(self.entries(payment), [])
		self.assertEqual(status(self.one), lifecycle.ACTIVE)

	def setUp(self):
		super().setUp()
		self.outstanding_cents_at_start = self.outstanding_cents()


class TestCustomersAndRows(PaystackCase):
	def test_a_customer_needs_an_email(self):
		self.api.routes[("POST", "/customer")] = {"customer_code": "CUS_new"}
		adapter = PaystackGateway()
		self.assertEqual(
			adapter.create_customer(reference="Co", name="Co", email="a@b.example", idempotency_key="k"),
			"CUS_new",
		)
		(sent,) = self.api.to("POST", "/customer")
		self.assertEqual(sent["email"], "a@b.example")
		with self.assertRaises(frappe.ValidationError):
			adapter.create_customer(reference="Co", name="Co", email=None, idempotency_key="k")

	def test_a_gateway_customer_already_anothers_is_left_to_a_person(self):
		other = self.f.A.company
		with patch("frappe.enqueue"):
			billing.setup_clinic(other)
		frappe.db.set_value(
			"Clinic Billing Profile", other, {"gateway": "Paystack", "gateway_customer": "CUS_shared"}
		)
		frappe.db.set_value("Clinic Billing Profile", self.one, "gateway_customer", None)
		with (
			patch.object(PaystackGateway, "create_customer", return_value="CUS_shared"),
			patch("frappe.log_error") as log,
		):
			billing.ensure_gateway_customer(self.one)
		self.assertIn("another clinic", log.call_args.kwargs["title"])
		self.assertFalse(frappe.db.get_value("Clinic Billing Profile", self.one, "gateway_customer"))

	def test_a_paid_row_on_the_test_gateway_is_refused_in_production(self):
		doc = frappe.get_doc("Clinic Billing Settings")
		doc.gateway = "Paystack"
		for row in doc.plans:
			row.gateway = "Paystack"
		with patch.object(gateway, "test_gateway_allowed", return_value=False):
			doc.validate_enabling()  # all on Paystack: fine
			next(r for r in doc.plans if r.plan_code == "Clinic").gateway = "Test"
			with self.assertRaises(frappe.ValidationError):
				doc.validate_enabling()

	def test_a_provider_error_isnt_shown_to_the_clinic(self):
		refusal = PaystackError(None, "no secret key in site config")
		with (
			patch.object(PaystackGateway, "payment_method_url", side_effect=refusal),
			patch.object(portal, "_clinic_for_admin", return_value=self.one),
			patch("frappe.log_error") as log,
			self.assertRaises(frappe.ValidationError) as caught,
		):
			portal.payment_method_url()
		self.assertNotIn("secret", str(caught.exception))
		log.assert_called_once()

	def test_a_new_clinic_takes_its_gateway_from_its_plan_row(self):
		frappe.db.delete("Clinic Billing Profile", {"company": self.one})
		with patch("frappe.enqueue"):
			billing.setup_clinic(self.one)
		self.assertEqual(profile(self.one).gateway, "Paystack")

	def test_without_a_secret_key_nothing_is_sent(self):
		self.api_patch.stop()
		frappe.local.conf.pop("paystack_secret_key")
		with patch("requests.request") as http, self.assertRaises(PaystackError):
			PaystackGateway()._request("GET", "/customer/x")
		http.assert_not_called()
		self.api_patch.start()

	def test_an_api_refusal_is_an_error_without_the_key(self):
		self.api_patch.stop()
		response = type(
			"R", (), {"status_code": 401, "json": lambda self: {"status": False, "message": "Invalid key"}}
		)()
		with (
			patch("requests.request", return_value=response) as http,
			self.assertRaises(PaystackError) as caught,
		):
			PaystackGateway()._request("GET", "/customer/x")
		self.api_patch.start()
		self.assertNotIn(SECRET_KEY, str(caught.exception))
		self.assertEqual(http.call_args.kwargs["headers"]["Authorization"], f"Bearer {SECRET_KEY}")
		self.assertTrue(http.call_args.args[1].startswith("https://api.paystack.co/"))
		self.assertTrue(http.call_args.kwargs["timeout"])

	def test_the_portal_link_passes_the_clinics_currency(self):
		with patch.object(PaystackGateway, "payment_method_url", return_value="https://x") as url:
			with patch.object(portal, "_clinic_for_admin", return_value=self.one):
				portal.payment_method_url()
		self.assertEqual(url.call_args.kwargs["currency"], "USD")
		self.assertEqual(url.call_args.kwargs["customer"], self.customer)

	def test_the_billing_page_shows_the_cards_label_never_the_authorization(self):
		data = self.charge_data(
			reference="cn-chk-" + secrets.token_hex(6), amount=200, metadata={"purpose": CARD_CHECK}
		)
		with patch("frappe.enqueue"):
			self.deliver(data)
		with patch.object(portal, "_clinic_for_admin", return_value=self.one):
			result = portal.overview()
		self.assertEqual(result["payment_method_label"], "visa 4081")
		self.assertNotIn(data["authorization"]["authorization_code"], json.dumps(result, default=str))


class TestGatewayChoice(PaystackCase):
	def test_webhooks_go_to_the_adapter_whose_header_they_carry(self):
		names = {"Test", "Paystack"}
		self.assertIsInstance(gateway.for_webhook({"Paystack-Signature": "t=1"}, names), PaystackGateway)
		self.assertIsInstance(
			gateway.for_webhook({"Clinic-Billing-Signature": "t=1"}, names), gateway.TestGateway
		)
		for headers in ({}, {"Paystack-Signature": "a", "Clinic-Billing-Signature": "b"}):
			with self.assertRaises(WebhookRejected):
				gateway.for_webhook(headers, names)
		with self.assertRaises(WebhookRejected):  # not a gateway the settings use
			gateway.for_webhook({"Paystack-Signature": "t=1"}, {"Test"})
