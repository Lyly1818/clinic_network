"""A3c: the WhatsApp webhook, statuses and inbound messages (specs/036-messaging, spec-a3c.md;
contract §1 "late failure", §4, §7).

Synthetic data only. The receiver is called in process with a built request (the test's
transaction is the request's); one test goes through Frappe's HTTP layer for the route itself.
"""

import hashlib
import hmac
import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import set_user
from frappe.tests.test_api import FrappeAPITestCase, make_request
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from clinic_network import messaging, scope
from clinic_network.messaging import inbound, webhook, whatsapp
from clinic_network.tests.fixtures import grant_clinic, make_user
from clinic_network.tests.test_messaging import MARKER, MOBILE, consent
from clinic_network.tests.test_whatsapp import WhatsAppCase, graph

LOG = "Clinic Message Log"
INBOUND = "Clinic Inbound Message"
SETTINGS = "Clinic Messaging Settings"
SECRET = "synthetic-app-secret"
TOKEN = "synthetic-verify-token"
ROUTE = "/api/method/clinic_network.messaging.webhook.receive"
HOOK_ANSWERS: list = []
HOOK_CALLS: list = []


def answering_hook(company, event):
	HOOK_CALLS.append((company, dict(event)))
	answer = HOOK_ANSWERS.pop(0) if HOOK_ANSWERS else False
	if callable(answer):
		return answer()
	if isinstance(answer, Exception):
		frappe.get_doc({"doctype": "ToDo", "description": "written by a failing hook"}).insert()
		raise answer
	return answer


@contextmanager
def inbound_hooks(*answers):
	"""Register `answering_hook` as the only clinic_messaging_inbound hook, answering `answers` in
	order (True, False, an exception to raise, or a function whose result it returns), then False."""
	original = frappe.get_hooks
	HOOK_ANSWERS[:] = list(answers)
	HOOK_CALLS.clear()

	def get_hooks(hook=None, *args, **kwargs):
		if hook == inbound.HOOK:
			return [f"{__name__}.answering_hook"]
		return original(hook, *args, **kwargs)

	with patch("frappe.get_hooks", side_effect=get_hooks):
		yield HOOK_CALLS


@contextmanager
def no_full_rollback():
	"""process() ends a failed attempt with a full rollback, which would end the test's own
	transaction: savepoint rollbacks still run."""
	real = frappe.db.rollback

	def rollback(*, save_point=None, chain=False):
		if save_point:
			real(save_point=save_point)

	with patch.object(frappe.db, "rollback", side_effect=rollback):
		yield


def signature(body: bytes, secret: str = SECRET) -> str:
	return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def call(method="POST", body: bytes = b"", headers=None, query=None):
	"""The receiver, in this process, for a built request."""
	environ = EnvironBuilder(
		path=ROUTE, method=method, data=body, headers=headers or {}, query_string=query
	).get_environ()
	previous = getattr(frappe.local, "request", None)
	frappe.local.request = Request(environ)
	try:
		return webhook.receive()
	finally:
		frappe.local.request = previous


def post(payload, secret: str | None = SECRET, header: str | None = None):
	body = json.dumps(payload).encode()
	if header is None and secret is not None:
		header = signature(body, secret)
	headers = {"Content-Type": "application/json"}
	if header is not None:
		headers["X-Hub-Signature-256"] = header
	return call("POST", body, headers)


def change(account, field="messages", **value):
	return {
		"id": account.business_id,
		"changes": [
			{
				"field": field,
				"value": {
					"messaging_product": "whatsapp",
					"metadata": {"display_phone_number": "15550009999", "phone_number_id": account.phone_id},
					**value,
				},
			}
		],
	}


def payload(*entries):
	return {"object": "whatsapp_business_account", "entry": list(entries)}


def status(wamid, state, timestamp="1765000000", errors=None):
	row = {"id": wamid, "status": state, "timestamp": timestamp, "recipient_id": MOBILE.lstrip("+")}
	if errors:
		row["errors"] = errors
	return row


def text_message(wamid, text, number=MOBILE, reply_to=None):
	message = {"from": number.lstrip("+"), "id": wamid, "timestamp": "1765000000", "type": "text"}
	message["text"] = {"body": text}
	if reply_to:
		message["context"] = {"from": "15550009999", "id": reply_to}
	return message


def button_message(wamid, label, reply_to, number=MOBILE):
	return {
		"from": number.lstrip("+"),
		"id": wamid,
		"timestamp": "1765000000",
		"type": "button",
		"button": {"payload": label, "text": label},
		"context": {"from": "15550009999", "id": reply_to},
	}


class InboundCase(WhatsAppCase):
	def setUp(self):
		super().setUp()
		settings = frappe.get_single(SETTINGS)
		settings.verify_token, settings.app_secret = TOKEN, SECRET
		settings.save()
		frappe.db.delete(INBOUND)
		frappe.db.delete("Notification Log", {"subject": ["like", "New WhatsApp message%"]})
		frappe.db.delete("ToDo", {"description": "written by a failing hook"})
		# a test gives the portal patient the same number; the class shares its writes
		frappe.db.set_value(
			"Patient", self.f.A.portal_patient, {"mobile": None, messaging.MOBILE_FIELD: None}
		)

	def sent(self, company=None, wamid="wamid.OUT-A", **send):
		"""A Sent WhatsApp log of the clinic, through the real provider (only the Graph POST patched)."""
		company = company or self.A
		if not whatsapp.active_account(company):
			self.approved(company)
		if company != self.A:
			# the clinic's own patient, with a number and both channels
			doc = frappe.get_doc("Patient", self.f.B.patient)
			doc.mobile = "+15550002222"
			doc.set("communication_channels", [{"channel": "whatsapp"}, {"channel": "email"}])
			doc.save()
		to = ("Patient", self.f.A.patient if company == self.A else self.f.B.patient)
		from clinic_network import api
		from clinic_network.tests.test_messaging import CONTEXT

		with (
			graph(messages=lambda *a, **k: {"messages": [{"id": wamid}]}),
			whatsapp.allow_http_in_tests(),
			consent(whatsapp_reminder=True, email_reminder=True),
		):
			name = api.send(company, to, "reminder", "session_reminder_24h", dict(CONTEXT), **send)
			log = self.deliver(name)
		self.assertEqual((log.status, log.channel, log.provider_message_id), ("Sent", "whatsapp", wamid))
		self.enqueued.reset_mock()
		return log

	def account_of(self, company=None):
		return frappe.get_doc(whatsapp.ACCOUNT, whatsapp.active_account(company or self.A))

	def stored(self):
		return frappe.get_all(INBOUND, fields=["*"], order_by="creation")

	def jobs(self) -> list[str]:
		return [c.kwargs["message"] for c in self.enqueued.call_args_list if c.args[:1] == (inbound.PROCESS,)]


# --- verification and signatures --------------------------------------------------------------------


class TestVerification(InboundCase):
	def test_the_right_token_gets_the_challenge_as_text(self):
		query = {"hub.mode": "subscribe", "hub.verify_token": TOKEN, "hub.challenge": "1158201444"}
		response = call("GET", query=query)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.get_data(as_text=True), "1158201444")
		self.assertTrue(response.mimetype.startswith("text/plain"))

	def test_anything_else_is_refused(self):
		for query in (
			{"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "1"},
			{"hub.mode": "subscribe", "hub.challenge": "1"},
			{"hub.mode": "unsubscribe", "hub.verify_token": TOKEN, "hub.challenge": "1"},
			{"hub.mode": "subscribe", "hub.verify_token": TOKEN, "hub.challenge": "<script>"},
		):
			with self.subTest(query=query):
				self.assertEqual(call("GET", query=query).status_code, 403)

	def test_no_token_set_refuses_every_verification(self):
		frappe.db.set_single_value(SETTINGS, "verify_token", None)
		query = {"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"}
		self.assertEqual(call("GET", query=query).status_code, 403)


class TestSignature(InboundCase):
	def test_unsigned_or_wrongly_signed_posts_store_nothing(self):
		account = self.approved()
		event = payload(change(account, messages=[text_message("wamid.IN-1", MARKER)]))
		for kwargs in (
			{"secret": None},
			{"secret": "another-secret"},
			{"header": "sha1=" + "0" * 40},
			{"header": "sha256=not-hex"},
		):
			with self.subTest(kwargs=kwargs):
				self.assertEqual(post(event, **kwargs).status_code, 403)
		self.assertEqual(self.stored(), [])
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, {"type": "Incoming"}))

	def test_no_app_secret_refuses_every_post(self):
		account = self.approved()
		frappe.db.set_single_value(SETTINGS, "app_secret", None)
		event = payload(change(account, messages=[text_message("wamid.IN-1", "hello")]))
		self.assertEqual(post(event, secret="").status_code, 403)
		self.assertEqual(self.stored(), [])

	def test_the_signature_covers_the_raw_body(self):
		"""Reformatting the JSON (same data, other bytes) breaks the signature."""
		account = self.approved()
		event = payload(change(account, messages=[text_message("wamid.IN-1", "hello")]))
		body = json.dumps(event).encode()
		other = json.dumps(event, indent=1).encode()
		headers = {"Content-Type": "application/json", "X-Hub-Signature-256": signature(body)}
		self.assertEqual(call("POST", other, headers).status_code, 403)
		self.assertEqual(call("POST", body, headers).status_code, 200)


class TestRoute(FrappeAPITestCase):
	def test_a_guest_reaches_the_receiver_and_an_unsigned_post_is_refused(self):
		response = make_request(
			target=self.TEST_CLIENT.post,
			args=(ROUTE,),
			kwargs={"json": {"object": "whatsapp_business_account"}},
		)
		self.assertEqual(response.status_code, 403)
		# upstream's name stays closed (spec-a3c, difference 1)
		upstream = make_request(
			target=self.TEST_CLIENT.post, args=("/api/method/frappe_whatsapp.utils.webhook.webhook",)
		)
		self.assertEqual(upstream.status_code, 403)


# --- statuses ---------------------------------------------------------------------------------------


class TestStatuses(InboundCase):
	def test_delivered_then_read(self):
		log = self.sent()
		account = self.account_of()
		self.assertTrue(log.values_encrypted)
		response = post(payload(change(account, statuses=[status(log.provider_message_id, "delivered")])))
		self.assertEqual(response.status_code, 200)
		log.reload()
		self.assertEqual(log.status, "Delivered")
		self.assertTrue(log.delivered_at)
		self.assertFalse(log.values_encrypted)  # final: the values go (contract §1)
		post(payload(change(account, statuses=[status(log.provider_message_id, "read", "1765000100")])))
		log.reload()
		self.assertEqual(log.status, "Read")
		self.assertTrue(log.read_at)
		message = frappe.get_doc(whatsapp.MESSAGE, {"message_id": log.provider_message_id})
		self.assertEqual(message.status, "read")

	def test_an_older_status_changes_nothing(self):
		log = self.sent()
		account = self.account_of()
		post(payload(change(account, statuses=[status(log.provider_message_id, "read")])))
		for state in ("delivered", "sent"):
			post(payload(change(account, statuses=[status(log.provider_message_id, state)])))
		log.reload()
		self.assertEqual(log.status, "Read")

	def test_one_post_for_two_clinics_updates_each(self):
		log_a = self.sent(self.A, "wamid.OUT-A")
		log_b = self.sent(self.B, "wamid.OUT-B")
		event = payload(
			change(self.account_of(self.A), statuses=[status("wamid.OUT-A", "delivered")]),
			change(self.account_of(self.B), statuses=[status("wamid.OUT-B", "delivered")]),
		)
		self.assertEqual(post(event).status_code, 200)
		self.assertEqual(self.log(log_a.name).status, "Delivered")
		self.assertEqual(self.log(log_b.name).status, "Delivered")

	def test_every_status_of_a_change_is_read(self):
		log = self.sent()
		event = payload(
			change(
				self.account_of(),
				statuses=[status("wamid.unknown", "delivered"), status(log.provider_message_id, "delivered")],
			)
		)
		self.assertEqual(post(event).status_code, 200)
		self.assertEqual(self.log(log.name).status, "Delivered")

	def test_another_clinics_log_or_business_changes_nothing(self):
		log_a = self.sent(self.A, "wamid.OUT-A")
		self.sent(self.B, "wamid.OUT-B")
		# B's account reporting A's message
		post(payload(change(self.account_of(self.B), statuses=[status("wamid.OUT-A", "read")])))
		self.assertEqual(self.log(log_a.name).status, "Sent")
		# A's phone number under another business account
		forged = change(self.account_of(self.A), statuses=[status("wamid.OUT-A", "read")])
		forged["id"] = self.account_of(self.B).business_id
		post(payload(forged))
		self.assertEqual(self.log(log_a.name).status, "Sent")
		# a number no Active account has
		unknown = change(self.account_of(self.A), statuses=[status("wamid.OUT-A", "read")])
		unknown["changes"][0]["value"]["metadata"]["phone_number_id"] = "phone-nobody"
		self.assertEqual(post(payload(unknown)).status_code, 200)
		self.assertEqual(self.log(log_a.name).status, "Sent")

	def test_dropped_events_are_counted_without_the_payload(self):
		self.approved()
		before = frappe.db.count("Error Log", {"method": "WhatsApp webhook: events dropped"})
		unknown = change(self.account_of(), statuses=[status("wamid.unknown", "read")])
		unknown["changes"][0]["value"]["metadata"]["phone_number_id"] = "phone-nobody"
		post(payload(unknown))
		title = "WhatsApp webhook: events dropped"
		logs = frappe.get_all(
			"Error Log", filters={"method": title}, fields=["error"], order_by="creation desc"
		)
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), before + 1)
		self.assertIn("no_clinic", logs[0].error)
		self.assertNotIn("wamid.unknown", logs[0].error)
		self.assertNotIn(MOBILE.lstrip("+"), logs[0].error)

	def test_a_status_before_its_wamid_is_committed_asks_meta_to_retry(self):
		"""A log in flight: its wamid lands a moment after Meta's answer (spec-a3c, difference 2)."""
		log = self.sent()
		frappe.db.set_value(LOG, log.name, {"status": "Queued", "in_flight": 1, "provider_message_id": None})
		other = self.sent(wamid="wamid.OUT-A2", key="second")
		event = payload(
			change(
				self.account_of(),
				statuses=[status(other.provider_message_id, "delivered"), status("wamid.OUT-A", "failed")],
			)
		)
		self.assertEqual(post(event).status_code, 503)
		self.assertEqual(self.log(other.name).status, "Sent")  # rolled back with the rest
		frappe.db.set_value(LOG, log.name, "in_flight", 0)
		self.assertEqual(post(event).status_code, 200)  # none in flight: dropped
		self.assertEqual(self.log(other.name).status, "Delivered")

	def test_a_send_in_flight_to_another_number_holds_nothing_up(self):
		"""Review M1: only a WhatsApp send to the status's own number."""
		log = self.sent()
		frappe.db.set_value(
			LOG,
			log.name,
			{
				"status": "Queued",
				"in_flight": 1,
				"provider_message_id": None,
				"recipient_number": "+15550009999",
			},
		)
		other = self.sent(wamid="wamid.OUT-A2", key="second")
		event = payload(
			change(
				self.account_of(),
				statuses=[status(other.provider_message_id, "delivered"), status("wamid.OUT-A", "failed")],
			)
		)
		self.assertEqual(post(event).status_code, 200)
		self.assertEqual(self.log(other.name).status, "Delivered")

	def test_a_transient_error_asks_meta_to_retry_and_keeps_nothing(self):
		log = self.sent()
		event = payload(change(self.account_of(), statuses=[status(log.provider_message_id, "delivered")]))
		with patch.object(webhook, "_status", side_effect=frappe.QueryDeadlockError("deadlock")):
			self.assertEqual(post(event).status_code, 503)
		self.assertEqual(self.log(log.name).status, "Sent")

	def test_a_late_failure_goes_by_email_from_the_same_log(self):
		"""contract §7: one email, no second WhatsApp, and the same send again sends nothing."""
		from clinic_network.messaging.providers import mock

		log = self.sent(key="appt-1:24h")
		errors = [{"code": 131026, "title": "Message undeliverable"}]
		post(
			payload(
				change(self.account_of(), statuses=[status(log.provider_message_id, "failed", errors=errors)])
			)
		)
		log.reload()
		self.assertEqual((log.status, log.channel, log.fell_back), ("Queued", "email", 1))
		self.assertEqual(self.deliveries(), [log.name])
		with mock.use() as m, consent(whatsapp_reminder=True, email_reminder=True):
			log = self.deliver(log.name)
			from clinic_network import api
			from clinic_network.tests.test_messaging import CONTEXT

			again = api.send(
				self.A,
				("Patient", self.f.A.patient),
				"reminder",
				"session_reminder_24h",
				dict(CONTEXT),
				key="appt-1:24h",
			)
		self.assertEqual((log.status, log.channel), ("Sent", "email"))
		self.assertEqual(len(m["email"].sent), 1)
		self.assertEqual(m["whatsapp"].sent, [])
		self.assertEqual(again, log.name)
		self.assertEqual(frappe.db.count(LOG, {"company": self.A}), 1)

	def test_a_late_failure_without_a_fallback_is_failed_and_told(self):
		for send, consents in (
			({"channel": "whatsapp"}, {"email_reminder": True}),
			({}, {"email_reminder": False}),
		):
			with self.subTest(send=send):
				frappe.db.delete(LOG, {"company": self.A})
				log = self.sent(key=f"k-{len(send)}", **send)
				errors = [{"code": 131026, "title": "Message undeliverable"}]
				with consent(whatsapp_reminder=True, **consents):
					post(
						payload(
							change(
								self.account_of(),
								statuses=[status(log.provider_message_id, "failed", errors=errors)],
							)
						)
					)
				log.reload()
				self.assertEqual((log.status, log.reason), ("Failed", "provider_error"))
				self.assertIn("131026", log.error)
				self.assertFalse(log.values_encrypted)
				self.assertTrue(
					frappe.db.exists("Notification Log", {"document_type": LOG, "document_name": log.name})
				)

	def test_a_failure_after_delivered_is_ignored(self):
		log = self.sent()
		account = self.account_of()
		post(payload(change(account, statuses=[status(log.provider_message_id, "delivered")])))
		post(payload(change(account, statuses=[status(log.provider_message_id, "failed")])))
		self.assertEqual(self.log(log.name).status, "Delivered")

	def test_a_log_that_went_to_email_ignores_its_old_whatsapp_statuses(self):
		log = self.sent()
		frappe.db.set_value(LOG, log.name, {"channel": "email", "fell_back": 1})
		post(payload(change(self.account_of(), statuses=[status(log.provider_message_id, "read")])))
		self.assertEqual(self.log(log.name).status, "Sent")


class TestTemplateStatuses(InboundCase):
	def template_event(self, account, row, event="REJECTED"):
		return payload(
			{
				"id": account.business_id,
				"changes": [
					{
						"field": "message_template_status_update",
						"value": {
							"event": event,
							"message_template_id": int(row.id) if str(row.id).isdigit() else row.id,
							"message_template_name": row.template_name,
							"message_template_language": row.language,
							"reason": "NONE",
						},
					}
				],
			}
		)

	def copy(self, company=None):
		return frappe.get_doc(
			whatsapp.TEMPLATES,
			frappe.get_all(whatsapp.TEMPLATES, filters={"company": company or self.A}, pluck="name")[0],
		)

	def test_the_copys_status_is_set_without_saving_it(self):
		account = self.approved()
		row = self.copy()
		with graph() as (_messages, template_posts):
			self.assertEqual(post(self.template_event(account, row)).status_code, 200)
		template_posts.assert_not_called()  # not saved: upstream's validate would post it again
		self.assertEqual(frappe.db.get_value(whatsapp.TEMPLATES, row.name, "status"), "REJECTED")

	def test_a_mismatch_is_kept_and_another_business_changes_nothing(self):
		account = self.approved()
		row = self.copy()
		frappe.db.set_value(whatsapp.TEMPLATES, row.name, "status", whatsapp.MISMATCH)
		post(self.template_event(account, row, "APPROVED"))
		self.assertEqual(frappe.db.get_value(whatsapp.TEMPLATES, row.name, "status"), whatsapp.MISMATCH)
		frappe.db.set_value(whatsapp.TEMPLATES, row.name, "status", "PENDING")
		other = self.account(self.B)
		post(self.template_event(other, row, "APPROVED"))
		self.assertEqual(frappe.db.get_value(whatsapp.TEMPLATES, row.name, "status"), "PENDING")


# --- inbound messages -------------------------------------------------------------------------------


class TestInbound(InboundCase):
	def test_a_text_is_stored_encrypted_with_a_bare_whatsapp_row(self):
		account = self.approved()
		self.assertEqual(
			post(payload(change(account, messages=[text_message("wamid.IN-1", MARKER)]))).status_code, 200
		)
		[row] = self.stored()
		self.assertEqual(
			(row.company, row.wamid, row.from_number, row.kind, row.patient, row.log),
			(self.A, "wamid.IN-1", MOBILE, "text", self.f.A.patient, None),
		)
		self.assertNotIn(MARKER, json.dumps(row, default=str))
		self.assertEqual(inbound.text_of(row), MARKER)
		message = frappe.get_doc(whatsapp.MESSAGE, {"message_id": "wamid.IN-1"})
		self.assertEqual(
			(message.type, message.company, message.clinic_inbound_message), ("Incoming", self.A, row.name)
		)
		self.assertFalse(message.message)
		self.assertFalse(message.profile_name)
		self.assertEqual(self.jobs(), [row.name])
		# no raw payload, profile name or text anywhere
		for doctype in (whatsapp.MESSAGE, "WhatsApp Notification Log", "Error Log", "WhatsApp Profiles"):
			with self.subTest(doctype=doctype):
				self.assertNotIn(MARKER, json.dumps(frappe.get_all(doctype, fields=["*"]), default=str))

	def test_every_message_of_every_entry_is_stored(self):
		account_a, account_b = self.approved(self.A), self.approved(self.B)
		event = payload(
			change(
				account_a, messages=[text_message("wamid.IN-1", "one"), text_message("wamid.IN-2", "two")]
			),
			change(account_b, messages=[text_message("wamid.IN-3", "three", number="+15550002222")]),
		)
		post(event)
		self.assertEqual(
			sorted((r.company, r.wamid) for r in self.stored()),
			[(self.A, "wamid.IN-1"), (self.A, "wamid.IN-2"), (self.B, "wamid.IN-3")],
		)

	def test_redelivery_stores_one_and_runs_the_hooks_once(self):
		account = self.approved()
		event = payload(change(account, messages=[text_message("wamid.IN-1", "hello")]))
		post(event)
		post(event)
		[row] = self.stored()
		self.assertEqual(frappe.db.count(whatsapp.MESSAGE, {"message_id": "wamid.IN-1"}), 1)
		with inbound_hooks(True) as calls:
			for name in self.jobs():
				inbound.process(name)
		self.assertEqual(len(calls), 1)
		self.assertTrue(frappe.db.get_value(INBOUND, row.name, "handled"))

	def test_a_racing_redelivery_finds_the_stored_row(self):
		"""Concurrent deliveries: the unique (company, wamid) index decides; the loser's insert fails
		with a duplicate entry and is skipped."""
		account = self.approved()
		event = payload(change(account, messages=[text_message("wamid.IN-1", "hello")]))
		with patch.object(inbound, "already_stored", side_effect=[False, False]):
			post(event)
			self.assertEqual(post(event).status_code, 200)
		self.assertEqual(len(self.stored()), 1)
		self.assertEqual(frappe.db.count(whatsapp.MESSAGE, {"message_id": "wamid.IN-1"}), 1)

	def test_a_reply_binds_to_its_log_and_maps_its_button(self):
		log = self.sent()
		account = self.account_of()
		post(
			payload(
				change(account, messages=[button_message("wamid.IN-1", "Confirm", log.provider_message_id)])
			)
		)
		[row] = self.stored()
		self.assertEqual(
			(row.kind, row.action, row.log, row.reply_to),
			("button", "confirm", log.name, log.provider_message_id),
		)
		with inbound_hooks(True) as calls:
			inbound.process(row.name)
		company, event = calls[0]
		self.assertEqual(company, self.A)
		self.assertEqual(
			{k: event[k] for k in ("kind", "action", "log", "patient", "from_number", "message")},
			{
				"kind": "button",
				"action": "confirm",
				"log": log.name,
				"patient": self.f.A.patient,
				"from_number": MOBILE,
				"message": row.name,
			},
		)
		self.assertEqual(event["reference"], None)

	def test_a_reply_from_another_number_or_clinic_binds_nothing(self):
		log = self.sent()
		self.approved(self.B)
		post(
			payload(
				change(
					self.account_of(),
					messages=[
						button_message(
							"wamid.IN-1", "Confirm", log.provider_message_id, number="+15550003333"
						)
					],
				)
			)
		)
		post(
			payload(
				change(
					self.account_of(self.B),
					messages=[button_message("wamid.IN-2", "Confirm", log.provider_message_id)],
				)
			)
		)
		for row in self.stored():
			with self.subTest(company=row.company):
				self.assertEqual((row.log, row.action), (None, None))

	def test_a_booking_reference_in_the_text_is_passed_on(self):
		account = self.approved()
		post(payload(change(account, messages=[text_message("wamid.IN-1", "hi, about lm-0a1b2c please")])))
		[row] = self.stored()
		with inbound_hooks(True) as calls:
			inbound.process(row.name)
		self.assertEqual(calls[0][1]["booking_reference"], "LM-0A1B2C")

	def test_a_number_of_several_patients_names_none(self):
		doc = frappe.get_doc("Patient", self.f.A.portal_patient)
		doc.mobile = MOBILE
		doc.save()
		account = self.approved()
		post(payload(change(account, messages=[text_message("wamid.IN-1", "hello")])))
		self.assertIsNone(self.stored()[0].patient)

	def test_media_is_recorded_by_type_only(self):
		account = self.approved()
		image = {
			"from": MOBILE.lstrip("+"),
			"id": "wamid.IN-1",
			"type": "image",
			"image": {"id": "media-1", "caption": MARKER},
		}
		post(payload(change(account, messages=[image])))
		[row] = self.stored()
		self.assertEqual((row.kind, row.content_type, row.text_encrypted), ("other", "image", None))
		self.assertNotIn(MARKER, json.dumps(frappe.get_all(whatsapp.MESSAGE, fields=["*"]), default=str))

	def test_a_cancelled_clinic_gets_nothing(self):
		account = self.approved()
		frappe.db.set_value("Clinic Account", self.A, "status", "Cancelled")
		frappe.clear_document_cache("Clinic Account", self.A)
		post(payload(change(account, messages=[text_message("wamid.IN-1", "hello")])))
		self.assertEqual(self.stored(), [])


class TestHandOff(InboundCase):
	def stored_one(self, text="hello"):
		post(payload(change(self.approved(), messages=[text_message("wamid.IN-1", text)])))
		return self.stored()[0].name

	def test_a_failing_hook_is_retried_and_its_writes_undone(self):
		name = self.stored_one()
		with inbound_hooks(RuntimeError("boom"), True) as calls, no_full_rollback():
			inbound.process(name)
			row = frappe.get_doc(INBOUND, name)
			self.assertEqual((row.processed, row.handled, row.attempts), (0, 0, 1))
			self.assertTrue(row.next_attempt_at)
			self.assertFalse(frappe.db.exists("ToDo", {"description": "written by a failing hook"}))
			frappe.db.set_value(INBOUND, name, "next_attempt_at", None)
			inbound.process(name)
		row.reload()
		self.assertEqual((row.processed, row.handled), (1, 1))
		self.assertEqual(len(calls), 2)

	def test_after_the_last_attempt_the_message_is_unhandled(self):
		name = self.stored_one()
		with inbound_hooks(*[RuntimeError("boom")] * inbound.MAX_ATTEMPTS), no_full_rollback():
			for _ in range(inbound.MAX_ATTEMPTS):
				frappe.db.set_value(INBOUND, name, "next_attempt_at", None)
				inbound.process(name)
		row = frappe.get_doc(INBOUND, name)
		self.assertEqual((row.processed, row.handled), (1, 0))
		self.assertTrue(frappe.db.exists("Notification Log", {"subject": ["like", "New WhatsApp message%"]}))

	def test_a_failure_outside_the_hooks_counts_an_attempt_too(self):
		"""Review M2: not run every minute forever."""
		name = self.stored_one()
		with (
			inbound_hooks(True) as calls,
			no_full_rollback(),
			patch.object(inbound, "_event", side_effect=RuntimeError("boom")),
		):
			for attempt in range(1, inbound.MAX_ATTEMPTS + 1):
				frappe.db.set_value(INBOUND, name, "next_attempt_at", None)
				inbound.process(name)
				self.assertEqual(frappe.db.get_value(INBOUND, name, "attempts"), attempt)
		row = frappe.get_doc(INBOUND, name)
		self.assertEqual((row.processed, row.handled, len(calls)), (1, 0, 0))

	def test_a_last_attempt_that_never_finished_leaves_it_unhandled(self):
		"""A job killed after counting its attempt (a timeout): the next run doesn't run the hooks."""
		name = self.stored_one()
		frappe.db.set_value(INBOUND, name, {"attempts": inbound.MAX_ATTEMPTS, "next_attempt_at": None})
		with inbound_hooks(True) as calls:
			inbound.process(name)
		row = frappe.get_doc(INBOUND, name)
		self.assertEqual((row.processed, row.handled, len(calls)), (1, 0, 0))
		self.assertTrue(frappe.db.exists("Notification Log", {"subject": ["like", "New WhatsApp message%"]}))

	def test_an_attempt_is_scheduled_before_the_hooks_run(self):
		name = self.stored_one()
		seen = []

		def answer():
			seen.append(frappe.db.get_value(INBOUND, name, ["attempts", "next_attempt_at"]))
			return True

		with inbound_hooks(answer):
			inbound.process(name)
		self.assertEqual(seen[0][0], 1)
		self.assertTrue(seen[0][1])
		self.assertEqual(frappe.db.get_value(INBOUND, name, ["processed", "next_attempt_at"]), (1, None))

	def test_unhandled_messages_notify_the_clinics_practitioners_and_admins(self):
		name = self.stored_one()
		with inbound_hooks(False):
			inbound.process(name)
		told = set(
			frappe.get_all(
				"Notification Log", filters={"subject": ["like", "New WhatsApp message%"]}, pluck="for_user"
			)
		)
		self.assertLessEqual({self.f.A.staff, self.admin_a}, told)
		self.assertFalse(told & {self.f.B.staff, self.admin_b, self.f.A.client})
		self.assertEqual(told, set(inbound.readers(self.A)))
		alert = frappe.get_all(
			"Notification Log",
			filters={"for_user": self.admin_a, "subject": ["like", "New WhatsApp%"]},
			fields=["link", "subject"],
		)[0]
		self.assertEqual(alert.link, f"/clinic-inbound-message?name={name}")
		self.assertNotIn("hello", alert.subject)

	def test_hooks_run_until_one_handles_it(self):
		name = self.stored_one()
		with inbound_hooks(True) as calls:
			inbound.process(name)
			inbound.process(name)  # a second job: already processed
		self.assertEqual(len(calls), 1)
		self.assertFalse(frappe.db.exists("Notification Log", {"subject": ["like", "New WhatsApp message%"]}))

	def test_the_minute_job_queues_due_and_lost_messages(self):
		name = self.stored_one()
		self.enqueued.reset_mock()
		frappe.db.set_value(
			INBOUND, name, "creation", frappe.utils.add_to_date(None, minutes=-15), update_modified=False
		)
		inbound.run_due()
		self.assertEqual(self.jobs(), [name])


class TestPage(InboundCase):
	def test_the_clinics_practitioners_and_admins_read_it(self):
		post(payload(change(self.approved(), messages=[text_message("wamid.IN-1", MARKER)])))
		name = self.stored()[0].name
		for user in (self.f.A.staff, self.admin_a):
			with self.subTest(user=user), set_user(user):
				context = inbound.page_context(name)
				self.assertEqual(context["text"], MARKER)
				self.assertEqual(context["from_number"], MOBILE)

	def test_everyone_else_is_refused(self):
		post(payload(change(self.approved(), messages=[text_message("wamid.IN-1", MARKER)])))
		name = self.stored()[0].name
		billing = make_user("inbound-page-billing@clinic-a.test", ["Accounts User"])
		grant_clinic(billing, self.A)
		for user in (
			self.f.B.staff,
			self.admin_b,
			billing,
			"Guest",
			self.platform,
			self.f.A.client,
		):
			with self.subTest(user=user), set_user(user), self.assertRaises(frappe.PermissionError):
				inbound.page_context(name)

	def test_the_page_escapes_the_clients_text(self):
		from frappe.website.serve import get_response_content

		post(
			payload(
				change(
					self.approved(), messages=[text_message("wamid.IN-1", "<b>hi</b><script>x()</script>")]
				)
			)
		)
		name = self.stored()[0].name
		with set_user(self.admin_a):
			path = "/clinic-inbound-message"
			frappe.local.request = Request(
				EnvironBuilder(path=path, query_string={"name": name}).get_environ()
			)
			frappe.local.form_dict = frappe._dict(name=name)
			try:
				html = get_response_content(path.lstrip("/"))
			finally:
				frappe.local.request = None
		self.assertIn("&lt;script&gt;x()&lt;/script&gt;", html)
		self.assertNotIn("<script>x()", html)

	def test_no_clinic_role_reads_it_or_its_whatsapp_row(self):
		post(payload(change(self.approved(), messages=[text_message("wamid.IN-1", MARKER)])))
		name = self.stored()[0].name
		message = frappe.get_all(whatsapp.MESSAGE, filters={"message_id": "wamid.IN-1"}, pluck="name")[0]
		with set_user(self.f.A.staff):
			self.assertFalse(frappe.has_permission(INBOUND, "read", doc=name))
			self.assertFalse(frappe.has_permission(whatsapp.MESSAGE, "read", doc=message))
		with set_user(self.admin_b):
			self.assertFalse(frappe.has_permission(INBOUND, "read", doc=name))


class TestRecords(InboundCase):
	def test_classified_and_written_by_the_platform_only(self):
		self.assertEqual(scope.scope_of(INBOUND), scope.DIRECT)
		self.assertEqual(scope.scope_of(SETTINGS), "platform")
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": INBOUND, "company": self.A, "wamid": "x"}).insert(
				ignore_permissions=True
			)

	def test_deleting_it_deletes_its_whatsapp_row(self):
		post(payload(change(self.approved(), messages=[text_message("wamid.IN-1", "hello")])))
		name = self.stored()[0].name
		frappe.delete_doc(INBOUND, name, ignore_permissions=True)
		self.assertFalse(frappe.db.exists(whatsapp.MESSAGE, {"message_id": "wamid.IN-1"}))

	def test_deleting_a_log_unbinds_its_replies(self):
		"""Review M3: a bound reply doesn't keep its log (an erasure, a purge)."""
		log = self.sent()
		reply = button_message("wamid.IN-1", "Confirm", log.provider_message_id)
		post(payload(change(self.account_of(), messages=[reply])))
		[row] = self.stored()
		self.assertEqual(row.log, log.name)
		frappe.delete_doc(LOG, log.name, ignore_permissions=True)
		self.assertFalse(frappe.db.exists(LOG, log.name))
		self.assertIsNone(frappe.db.get_value(INBOUND, row.name, "log"))

	def test_the_settings_are_the_platforms(self):
		for user in (self.admin_a, self.f.A.staff, self.platform):
			with self.subTest(user=user), set_user(user):
				self.assertFalse(frappe.has_permission(SETTINGS, "read"))
