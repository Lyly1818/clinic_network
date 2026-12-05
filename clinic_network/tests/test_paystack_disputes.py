"""Paystack disputes (specs/044-paystack-disputes; spec 3.5, spec 8 "Platform billing"). Dispute
webhooks are signed like every Paystack webhook; the HTTP API is the recording double of
test_paystack (no network call). Who is told and what a dispute does were decided by a person."""

import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import frappe

from clinic_network import billing, lifecycle
from clinic_network.billing.gateway import WebhookRejected
from clinic_network.billing.paystack import PaystackGateway
from clinic_network.tests.fixtures import give_role_past_guards, make_user
from clinic_network.tests.test_billing import BillingTestCase, deliver, event, status
from clinic_network.tests.test_paystack import PaystackCase

DISPUTE = "Clinic Billing Dispute"
BILLING_USER = "dispute-billing@platform.test"
ADMIN_USER = "dispute-admin@platform.test"
OTHER_USER = "dispute-bystander@platform.test"
DISABLED_USER = "dispute-disabled@platform.test"


def iso(moment: datetime) -> str:
	return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class DisputeCase(PaystackCase):
	def setUp(self):
		super().setUp()
		make_user(BILLING_USER, ["Platform Billing"])
		make_user(ADMIN_USER, ["Platform Admin"])
		make_user(OTHER_USER, [])
		self.cents = self.outstanding_cents()
		self.paid = self.charge_data(
			reference="cn-" + secrets.token_hex(8),
			amount=self.cents,
			metadata={"purpose": "invoice", "invoice": self.invoice},
		)
		self.assertEqual(self.deliver(self.paid), "Applied")  # the charge now disputed
		self.dispute_id = 10_000 + secrets.randbelow(10**6)
		self.mail = patch("frappe.sendmail")
		self.sent = self.mail.start()
		self.addCleanup(self.mail.stop)

	def dispute(self, *, status="awaiting-merchant-feedback", resolution=None, customer=None, **extra):
		return {
			"id": self.dispute_id,
			"refund_amount": self.cents,
			"currency": "USD",
			"status": status,
			"resolution": resolution,
			"domain": "test",
			"category": "fraud",
			"bin": "408408",
			"last4": "4081",
			"dueAt": iso(datetime.now(UTC) + timedelta(hours=16)),
			"resolvedAt": iso(datetime.now(UTC)) if resolution else None,
			"createdAt": iso(datetime.now(UTC)),
			"transaction": {
				"id": self.paid["id"],
				"reference": self.paid["reference"],
				"amount": self.cents,
				"currency": "USD",
				"metadata": self.paid["metadata"],
			},
			"customer": {
				"customer_code": customer or self.customer,
				"email": self.email,
				"first_name": "Card",
				"last_name": "Holder",
			},
			**extra,
		}

	def send(self, data, event="charge.dispute.create", timestamp=None):
		return self.deliver(data, event=event, timestamp=timestamp)

	def row(self):
		return frappe.get_doc(DISPUTE, f"Paystack:{self.dispute_id}")

	def alerts(self, user=None):
		filters = {"document_type": DISPUTE, "document_name": f"Paystack:{self.dispute_id}"}
		if user:
			filters["for_user"] = user
		return frappe.get_all(
			"Notification Log", filters=filters, fields=["for_user", "subject", "email_content"]
		)

	def mailed_to(self):
		return [set(c.kwargs["recipients"]) for c in self.sent.call_args_list]


class TestDisputes(DisputeCase):
	def test_a_dispute_is_recorded_and_platform_billing_and_admins_told(self):
		self.assertEqual(self.send(self.dispute()), "Applied")
		row = self.row()
		self.assertEqual(
			(row.company, row.invoice, row.payment, row.amount, row.currency, row.status),
			(self.one, self.invoice, self.paid["reference"], self.cents, "USD", "Open"),
		)
		self.assertEqual((row.category, row.gateway_status), ("fraud", "awaiting-merchant-feedback"))
		self.assertTrue(row.respond_by and row.opened_at)
		told = {a.for_user for a in self.alerts()}
		self.assertTrue({BILLING_USER, ADMIN_USER} <= told)
		self.assertNotIn(OTHER_USER, told)
		(mailed,) = self.mailed_to()
		self.assertTrue({BILLING_USER, ADMIN_USER} <= mailed)
		self.assertNotIn(OTHER_USER, mailed)
		event = frappe.get_all(
			"Clinic Billing Event", {"company": self.one, "event_type": "dispute.opened"}, ["outcome"]
		)
		self.assertEqual([e.outcome for e in event], ["Applied"])

	def test_nothing_else_changes(self):
		entries = self.entries(self.paid["reference"])
		self.send(self.dispute())
		self.send(self.dispute(status="resolved", resolution="merchant-accepted"), "charge.dispute.resolve")
		self.assertEqual(self.entries(self.paid["reference"]), entries)
		self.assertEqual(frappe.db.get_value("Payment Entry", entries[0], "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Sales Invoice", self.invoice, "outstanding_amount"), 0)
		self.assertEqual(status(self.one), lifecycle.ACTIVE)
		self.assertFalse(self.api.calls, "no Paystack call")

	def test_a_resent_dispute_tells_no_one_again(self):
		data = self.dispute()
		self.send(data)
		count = len(self.alerts())
		self.assertEqual(self.send(data), "Duplicate")
		self.assertEqual(len(self.alerts()), count)
		self.assertEqual(len(self.sent.call_args_list), 1)

	def test_a_reminder_tells_again_once_a_day(self):
		self.send(self.dispute())
		now = int(time.time())
		self.assertEqual(self.send(self.dispute(), "charge.dispute.remind", now), "Applied")
		self.assertEqual(self.send(self.dispute(), "charge.dispute.remind", now), "Duplicate")  # a retry
		self.assertEqual(len(self.sent.call_args_list), 2)
		with patch("time.time", return_value=now + 86400):
			self.assertEqual(self.send(self.dispute(), "charge.dispute.remind", now + 86400), "Applied")
		self.assertEqual(len(self.sent.call_args_list), 3)
		self.assertIn("Reminder", self.alerts(BILLING_USER)[0].subject)
		self.assertEqual(self.row().status, "Open")

	def test_a_resolve_marks_it_resolved_and_tells(self):
		self.send(self.dispute())
		resolved = self.dispute(status="resolved", resolution="merchant-accepted")
		self.assertEqual(self.send(resolved, "charge.dispute.resolve"), "Applied")
		row = self.row()
		self.assertEqual((row.status, row.resolution), ("Resolved", "merchant-accepted"))
		self.assertTrue(row.resolved_at)
		subjects = [a.subject for a in self.alerts(BILLING_USER)]
		self.assertTrue(any("merchant-accepted" in s for s in subjects), subjects)
		# a late reminder doesn't open it again
		self.send(self.dispute(), "charge.dispute.remind")
		self.assertEqual(self.row().status, "Resolved")

	def test_a_dispute_first_heard_of_by_its_resolve_is_recorded(self):
		self.send(self.dispute(status="resolved", resolution="declined"), "charge.dispute.resolve")
		row = self.row()
		self.assertEqual((row.company, row.status, row.resolution), (self.one, "Resolved", "declined"))

	def test_a_dispute_for_an_unknown_customer_of_our_charge_is_recorded_and_told(self):
		# the clinic and the invoice come from this site's own record of the charge
		self.assertEqual(self.send(self.dispute(customer="CUS_nobody_" + secrets.token_hex(4))), "Applied")
		row = self.row()
		self.assertEqual((row.company, row.invoice), (self.one, self.invoice))
		self.assertTrue({BILLING_USER, ADMIN_USER} <= {a.for_user for a in self.alerts()})

	def test_a_charge_this_site_didnt_make_names_no_clinic_and_no_invoice(self):
		# another site on the same Paystack account; the customer (one per email) is ours
		data = self.dispute()
		data["transaction"]["reference"] = "cn-" + secrets.token_hex(8)
		self.assertEqual(self.send(data), "Applied")
		row = self.row()
		self.assertEqual((row.company, row.invoice), (None, None))
		self.assertEqual(row.payment, data["transaction"]["reference"])
		(alert,) = self.alerts(BILLING_USER)
		self.assertIn("no record of this charge", alert.email_content)
		self.assertNotIn(self.invoice, alert.email_content)
		recorded = frappe.get_all(
			"Clinic Billing Event",
			{"event_type": "dispute.opened", "payment": row.payment},
			["company", "detail"],
		)
		self.assertEqual(recorded[0].company, None)
		self.assertIn("not a charge this site made", recorded[0].detail)

	def test_the_invoice_named_is_ours_not_the_payloads(self):
		data = self.dispute()
		data["transaction"]["metadata"] = json.dumps({"purpose": "invoice", "invoice": "ACC-SINV-OTHER-1"})
		self.send(data)
		self.assertEqual(self.row().invoice, self.invoice)

	def test_a_charge_known_by_its_attempt_names_its_clinic(self):
		# a success whose answer was lost (043): no Payment Entry yet, only the charge attempt
		reference = "cn-" + secrets.token_hex(8)
		frappe.get_doc(
			{
				"doctype": billing.ATTEMPT,
				"gateway": "Paystack",
				"idempotency_key": f"invoice:{self.invoice}:attempt-9",
				"status": billing.STARTED,
				"company": self.one,
				"invoice": self.invoice,
				"gateway_customer": self.customer,
				"payment": reference,
				"started_at": frappe.utils.now_datetime(),
			}
		).insert()
		data = self.dispute()
		data["transaction"]["reference"] = reference
		self.send(data)
		self.assertEqual((self.row().company, self.row().invoice), (self.one, self.invoice))

	def test_create_after_resolve_keeps_it_resolved_and_tells_no_one(self):
		self.send(self.dispute(status="resolved", resolution="merchant-accepted"), "charge.dispute.resolve")
		count, mails = len(self.alerts()), len(self.sent.call_args_list)
		self.assertEqual(self.send(self.dispute()), "Applied")
		row = self.row()
		self.assertEqual((row.status, row.gateway_status), ("Resolved", "resolved"))
		self.assertEqual((len(self.alerts()), len(self.sent.call_args_list)), (count, mails))

	def test_two_events_of_one_dispute_at_once_are_both_applied(self):
		# the row is inserted by a concurrent event between this one's locking read and its insert
		self.send(self.dispute())
		original, calls = billing._dispute_row, []

		def stale(gateway, dispute):
			calls.append(dispute)
			if len(calls) == 1:
				return frappe.get_doc({"doctype": DISPUTE, "gateway": gateway, "dispute_id": dispute})
			return original(gateway, dispute)

		resolved = self.dispute(status="resolved", resolution="declined")
		with patch("clinic_network.billing._dispute_row", side_effect=stale):
			self.assertEqual(self.send(resolved, "charge.dispute.resolve"), "Applied")
		self.assertEqual(len(calls), 2)
		self.assertEqual((self.row().status, self.row().resolution), ("Resolved", "declined"))
		self.assertTrue(
			frappe.db.exists("Clinic Billing Event", {"event_type": "dispute.resolved", "outcome": "Applied"})
		)

	def test_only_enabled_platform_staff_are_told(self):
		member = self.f.A.staff  # a clinic member holding Platform Billing anyway (past the guards)
		give_role_past_guards(member, "Platform Billing")
		make_user(DISABLED_USER, ["Platform Billing"])
		frappe.db.set_value("User", DISABLED_USER, "enabled", 0)
		self.send(self.dispute())
		told = {a.for_user for a in self.alerts()}
		(mailed,) = self.mailed_to()
		for user in (member, DISABLED_USER, OTHER_USER):
			self.assertNotIn(user, told)
			self.assertNotIn(user, mailed)
		self.assertEqual(told, mailed)

	def test_a_clinic_name_is_escaped_in_the_alert(self):
		frappe.db.set_value("Clinic Account", self.one, "clinic_name", "<img src=x onerror=alert(1)>")
		self.send(self.dispute())
		(alert,) = self.alerts(BILLING_USER)
		self.assertNotIn("<img", alert.subject + alert.email_content)
		self.assertIn("&lt;img", alert.email_content)

	def test_an_event_undone_tells_no_one(self):
		with (
			patch("clinic_network.billing._record", side_effect=RuntimeError("after the alert")),
			self.assertRaises(RuntimeError),
		):
			self.send(self.dispute())
		self.assertEqual(self.alerts(), [])
		self.assertFalse(frappe.db.exists(DISPUTE, f"Paystack:{self.dispute_id}"))

	def test_a_mail_that_fails_leaves_the_record_and_the_alert(self):
		self.sent.side_effect = OSError("no outgoing email account")
		with patch("frappe.log_error") as log:
			self.assertEqual(self.send(self.dispute()), "Applied")
		self.assertIn("mail not sent", log.call_args.kwargs["title"])
		self.assertEqual(log.call_args.kwargs["reference_name"], f"Paystack:{self.dispute_id}")
		self.assertTrue(self.alerts(BILLING_USER))
		self.assertEqual(self.row().status, "Open")

	def test_an_amount_that_cant_be_read_is_not_given(self):
		self.assertEqual(self.send(self.dispute(refund_amount="12.50")), "Applied")
		self.assertIn("Amount in dispute: not given", self.alerts(BILLING_USER)[0].email_content)

	def test_with_no_one_to_tell_an_error_log_is_written(self):
		with (
			patch("clinic_network.tenancy.platform_staff", return_value=[]),
			patch("frappe.log_error") as log,
		):
			self.assertEqual(self.send(self.dispute()), "Applied")
		self.assertIn("dispute", log.call_args.kwargs["title"].lower())
		self.assertEqual(self.alerts(), [])
		self.assertTrue(frappe.db.exists(DISPUTE, f"Paystack:{self.dispute_id}"))

	def test_the_alert_names_no_card_and_no_card_holder(self):
		self.send(self.dispute())
		texts = [a.subject + (a.email_content or "") for a in self.alerts()]
		texts += [c.kwargs["subject"] + c.kwargs["message"] for c in self.sent.call_args_list]
		for text in texts:
			for secret in (self.email, "Holder", "408408", "4081"):
				self.assertNotIn(secret, text)
		self.assertIn(self.invoice, texts[0])

	def test_a_forged_or_stale_dispute_is_rejected(self):
		payload = {"event": "charge.dispute.create", "data": self.dispute()}
		from clinic_network.billing import webhook

		body, headers = PaystackGateway.signed(payload, "whsec_" + secrets.token_hex(24))
		with self.assertRaises(WebhookRejected):
			webhook.process(body, headers)
		body, headers = PaystackGateway.signed(
			payload, frappe.conf["paystack_webhook_secret"], int(time.time()) - 301
		)
		with self.assertRaises(WebhookRejected):
			webhook.process(body, headers)
		self.assertFalse(frappe.db.exists(DISPUTE, f"Paystack:{self.dispute_id}"))
		self.assertEqual(self.alerts(), [])

	def test_platform_staff_only_read_disputes(self):
		from frappe.tests.classes.context_managers import set_user

		self.send(self.dispute())
		with set_user(BILLING_USER):
			self.assertTrue(frappe.has_permission(DISPUTE, "read", f"Paystack:{self.dispute_id}"))
			doc = frappe.get_doc(DISPUTE, f"Paystack:{self.dispute_id}")
			doc.status = "Resolved"
			with self.assertRaises(frappe.PermissionError):
				doc.save()
			with self.assertRaises(frappe.PermissionError):
				frappe.delete_doc(DISPUTE, doc.name)


class TestDisputeEvents(DisputeCase):
	def test_dispute_events_map_to_billings_types(self):
		adapter = PaystackGateway()
		for name, expected in (
			("charge.dispute.create", "dispute.opened"),
			("charge.dispute.remind", "dispute.reminder"),
			("charge.dispute.resolve", "dispute.resolved"),
		):
			body, headers = PaystackGateway.signed(
				{"event": name, "data": self.dispute()}, frappe.conf["paystack_webhook_secret"]
			)
			event = adapter.parse_webhook(body, headers)
			self.assertEqual(event.type, expected)
			self.assertEqual((event.customer, event.invoice), (self.customer, self.invoice))
			self.assertEqual((event.payment, event.amount), (self.paid["reference"], self.cents))
			self.assertEqual(event.dispute, str(self.dispute_id))
			self.assertTrue(event.respond_by)

	def test_metadata_as_an_object_is_read_too(self):
		data = self.dispute()
		data["transaction"]["metadata"] = json.loads(self.paid["metadata"])
		self.assertEqual(self.send(data), "Applied")
		self.assertEqual(self.row().invoice, self.invoice)


class TestDisputeWithoutId(BillingTestCase):
	def test_a_dispute_event_without_a_dispute_id_is_ignored(self):
		# the Test gateway passes any type through; a dispute needs its id (review of 044, L3)
		self.assertEqual(deliver(event("dispute.opened", self.one, invoice=self.invoice)), "Ignored")
		recorded = frappe.get_all(
			"Clinic Billing Event", {"company": None, "event_type": "dispute.opened"}, ["detail"]
		)
		self.assertIn("No dispute id", [r.detail for r in recorded])
