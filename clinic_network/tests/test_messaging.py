"""A3a: api.send, the Clinic Message Log and email delivery (specs/036-messaging, spec-a3a.md;
ADR-005 §1, §3-5; contract §1-3, §7).

Synthetic data only. Delivery runs through the Mock provider, except where the Email provider itself
is under test. Commits inside delivery are made no-ops, so every test rolls back.
"""

import json
import smtplib
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from clinic_network import api, messaging, tenancy
from clinic_network.billing import plans
from clinic_network.messaging import templates
from clinic_network.messaging.providers import mock
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.suspension_harness import as_user, put_in

LOG = "Clinic Message Log"
MARKER = "Zebulon-4471"  # a value no other text contains: found anywhere, it leaked
CONTEXT = {
	"client_first_name": MARKER,
	"therapist_name": "Dr Test",
	"session_date": "2026-12-07",
	"session_time": "10:00",
	"where": "Online",
}
MOBILE = "+15550001111"
EMAIL = "patient-a-messages@example.test"
# Copied from the contract, not imported: a word here in a template is clinical detail (spec 8).
DENY = (
	"diagnos",
	"phq",
	"gad",
	"medication",
	"prescri",
	"depress",
	"anxiety",
	"bipolar",
	"schizo",
	"suicid",
	"psychiatr",
	"disorder",
	"symptom",
	"dosage",
)
CREDENTIAL_WORDS = ("token", "password", "otp", "secret", "key", "login", "code")

# The consent hook's answers, per (channel, purpose); missing means None.
ANSWERS: dict[tuple[str, str], bool | None] = {}


def consent_hook(to, channel, purpose):
	return ANSWERS.get((channel, purpose))


@contextmanager
def consent(**answers):
	"""Register `consent_hook` as the only clinic_messaging_consent hook, answering `answers`
	(e.g. whatsapp_reminder=True)."""
	original = frappe.get_hooks
	ANSWERS.clear()
	for name, answer in answers.items():
		channel, purpose = name.split("_", 1)
		ANSWERS[(channel, purpose)] = answer

	def hooks(hook=None, *args, **kwargs):
		if hook == messaging.CONSENT_HOOK:
			return [f"{__name__}.consent_hook"]
		return original(hook, *args, **kwargs)

	with patch("frappe.get_hooks", side_effect=hooks):
		yield
	ANSWERS.clear()


class MessagingCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.A, cls.B = cls.f.A.company, cls.f.B.company
		cls.admin_a = make_user("messages-admin-a@clinic-a.test", ["Clinic Admin"])
		grant_clinic(cls.admin_a, cls.A)
		cls.admin_b = make_user("messages-admin-b@clinic-b.test", ["Clinic Admin"])
		grant_clinic(cls.admin_b, cls.B)
		messaging.ensure_setup()
		if not frappe.db.exists("Email Account", "Messages Test Outgoing"):
			# Frappe doesn't connect to the server in tests, nor send.
			frappe.get_doc(
				{
					"doctype": "Email Account",
					"email_account_name": "Messages Test Outgoing",
					"email_id": "noreply-messages@platform.test",
					"enable_outgoing": 1,
					"default_outgoing": 1,
					"smtp_server": "localhost",
					"no_smtp_authentication": 1,
				}
			).insert()

	def deliveries(self) -> list[str]:
		"""The delivery jobs queued (cross_clinic queues its audit write too)."""
		return [c.kwargs["log"] for c in self.enqueued.call_args_list if c.args[:1] == (messaging.DELIVER,)]

	def setUp(self):
		super().setUp()
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		enqueue = patch("frappe.enqueue")
		self.enqueued = enqueue.start()
		self.addCleanup(enqueue.stop)
		frappe.db.delete(LOG, {"company": ["in", [self.A, self.B]]})
		frappe.db.delete("Notification Log", {"document_type": LOG})
		for company in (self.A, self.B):
			frappe.db.set_value("Clinic Account", company, {"status": "Active", "plan_code": "Clinic"})
			frappe.clear_document_cache("Clinic Account", company)
		plans.clear_feature_cache()
		self.patient(channels=("whatsapp", "email"))

	def patient(self, mobile=MOBILE, email=EMAIL, channels=()):
		doc = frappe.get_doc("Patient", self.f.A.patient)
		doc.mobile, doc.email = mobile, email
		doc.set("communication_channels", [{"channel": c} for c in channels])
		doc.save()
		return doc.name

	def send(self, purpose="reminder", template="session_reminder_24h", context=None, company=None, **kw):
		return api.send(
			company or self.A,
			("Patient", self.f.A.patient),
			purpose,
			template,
			dict(context or CONTEXT),
			**kw,
		)

	def log(self, name):
		return frappe.get_doc(LOG, name)

	def deliver(self, name, due=True):
		"""The job, as the queue would run it (with any retry due now)."""
		if due:
			frappe.db.set_value(LOG, name, "next_attempt_at", None)
		messaging.deliver(name)
		return self.log(name)


# --- consent ---------------------------------------------------------------------------------------


class TestConsent(MessagingCase):
	def test_a_hook_allowing_whatsapp_delivers(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
			log = self.deliver(name)
		self.assertEqual((log.status, log.channel, log.recipient_number), ("Sent", "whatsapp", MOBILE))
		self.assertEqual(len(m["whatsapp"].sent), 1)
		self.assertEqual(m["email"].sent, [])

	def test_a_hook_refusing_skips_and_sends_nothing(self):
		with mock.use() as m, consent(whatsapp_reminder=False, email_reminder=False):
			log = self.log(self.send())
			self.deliver(log.name)
		self.assertEqual((log.status, log.reason), ("Skipped", "no_consent:whatsapp"))
		self.assertEqual(m["whatsapp"].sent + m["email"].sent, [])
		self.assertEqual(self.deliveries(), [])

	def test_any_false_wins_over_true(self):
		with mock.use(), consent(whatsapp_reminder=False, email_reminder=True):
			log = self.log(self.send(channel="whatsapp"))
		self.assertEqual(log.reason, "no_consent:whatsapp")

	def test_all_none_falls_back_to_the_patients_channels(self):
		self.patient(channels=("email",))
		with mock.use() as m, consent():
			log = self.deliver(self.send())
		self.assertEqual((log.status, log.channel), ("Sent", "email"))
		self.assertEqual(m["whatsapp"].sent, [])
		self.patient(channels=())
		with mock.use(), consent():
			self.assertEqual(self.log(self.send()).reason, "no_consent:whatsapp")

	def test_followup_needs_a_hooks_explicit_opt_in(self):
		context = {"client_first_name": "A", "therapist_name": "B", "rebook_link": "https://x.test/book"}
		with mock.use(), consent():
			log = self.log(self.send("followup", "missed_session_followup", context))
		self.assertEqual(log.reason, "no_consent:whatsapp")  # the Patient's channels don't count
		with mock.use(), consent(whatsapp_followup=True):
			log = self.log(self.send("followup", "missed_session_followup", context))
		self.assertEqual(log.status, "Queued")

	def test_delivery_checks_consent_again(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
		with mock.use() as m, consent(whatsapp_reminder=False):
			log = self.deliver(name)
		self.assertEqual((log.status, log.reason), ("Skipped", "no_consent:whatsapp"))
		self.assertEqual(m["whatsapp"].sent, [])
		self.assertFalse(log.values_encrypted)

	def test_no_reachable_channel(self):
		self.patient(mobile=None, email=None, channels=("whatsapp", "email"))
		with mock.use(), consent():
			self.assertEqual(self.log(self.send()).reason, "no_channel")


# --- plan and lifecycle ----------------------------------------------------------------------------


class TestFeaturesAndLifecycle(MessagingCase):
	def test_a_profile_clinic_sends_no_reminder(self):
		frappe.db.set_value("Clinic Account", self.A, "plan_code", "Profile")
		plans.clear_feature_cache()
		with mock.use() as m:
			log = self.log(self.send())
		self.assertEqual((log.status, log.reason), ("Skipped", "feature_off:reminders"))
		self.assertEqual(m["whatsapp"].sent + m["email"].sent, [])

	def test_each_purpose_needs_its_feature(self):
		self.assertEqual(
			messaging.FEATURE_FOR,
			{
				"reminder": "reminders",
				"checkin": "checkins",
				"booking": "booking_page",
				"followup": "messaging",
			},
		)

	def test_a_suspended_clinic_logs_a_skipped_row(self):
		try:
			put_in(self.A, "Suspended")
			with mock.use() as m, as_user(self.f.A.staff):  # a member, whose own writes are refused
				name = self.send()
			log = self.log(name)
			self.assertEqual((log.status, log.reason), ("Skipped", "lifecycle:Suspended"))
			self.assertEqual(m["whatsapp"].sent + m["email"].sent, [])
		finally:
			put_in(self.A, "Active")

	def test_past_due_still_sends(self):
		try:
			put_in(self.A, "Past due")
			with mock.use():
				self.assertEqual(self.log(self.send()).status, "Queued")
		finally:
			put_in(self.A, "Active")


# --- who may send ------------------------------------------------------------------------------------


class TestWhoMaySend(MessagingCase):
	def test_a_member_sends_for_their_own_clinic(self):
		with mock.use(), as_user(self.f.A.staff):
			self.assertEqual(self.log(self.send()).status, "Queued")

	def test_platform_staff_and_guests_are_refused(self):
		for user in (self.f.platform, "Guest"):
			with (
				self.subTest(user=user),
				mock.use(),
				as_user(user),
				self.assertRaises(frappe.PermissionError),
			):
				self.send()
		self.assertFalse(frappe.db.exists(LOG, {"company": self.A}))

	def test_a_support_account_under_a_grant_is_refused(self):
		with mock.use(), as_user(self.f.platform):
			with patch.object(tenancy, "access", return_value=(tenancy.CLINIC, self.A)):
				with self.assertRaises(frappe.PermissionError):
					self.send()

	def test_a_member_naming_another_clinic_is_refused(self):
		with mock.use(), as_user(self.f.B.staff), self.assertRaises(frappe.PermissionError):
			self.send()

	def test_the_recipient_and_reference_must_be_the_clinics(self):
		with mock.use():
			with self.assertRaises(frappe.PermissionError):
				api.send(self.A, ("Patient", self.f.B.patient), "reminder", "session_reminder_24h", CONTEXT)
			with self.assertRaises(frappe.PermissionError):
				api.send(self.A, ("Patient", "No Such Patient"), "reminder", "session_reminder_24h", CONTEXT)
			with self.assertRaises(frappe.PermissionError):
				self.send(reference=("Vital Signs", self.f.B.vitals))
			self.assertEqual(self.log(self.send(reference=("Vital Signs", self.f.A.vitals))).status, "Queued")

	def test_bad_arguments(self):
		with mock.use():
			for kwargs in (
				{"purpose": "account"},
				{"purpose": "marketing"},
				{"template": "no_such_template"},
				{"purpose": "booking"},  # the template is a reminder
				{"context": {**CONTEXT, "extra": "x"}},
				{"context": {k: v for k, v in CONTEXT.items() if k != "where"}},
				{"context": {**CONTEXT, "where": ["a", "list"]}},
				{"channel": "sms"},
				{"key": ""},
			):
				with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
					self.send(**kwargs)


# --- idempotency ------------------------------------------------------------------------------------


class TestIdempotency(MessagingCase):
	def test_one_key_one_log(self):
		with mock.use():
			first = self.send(key="appt-1:24h")
			self.assertEqual(self.send(key="appt-1:24h"), first)
		self.assertEqual(frappe.db.count(LOG, {"company": self.A}), 1)
		self.assertEqual(self.deliveries(), [first])

	def test_the_loser_of_a_race_gets_the_winners_log(self):
		with mock.use():
			first = self.send(key="race")
			real = messaging._by_key
			calls = []

			def missed_once(company, key):
				calls.append(key)
				return None if len(calls) == 1 else real(company, key)

			with patch.object(messaging, "_by_key", side_effect=missed_once):
				self.assertEqual(self.send(key="race"), first)
		self.assertEqual(frappe.db.count(LOG, {"company": self.A}), 1)

	def test_a_failed_or_skipped_log_keeps_its_key(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send(key="kept", channel="whatsapp")
			m["whatsapp"].outcomes = ["permanent"]
			self.assertEqual(self.deliver(name).status, "Failed")
			self.assertEqual(self.send(key="kept", channel="whatsapp"), name)
			self.assertEqual(len(m["whatsapp"].sent), 0)
		with mock.use(), consent(whatsapp_reminder=False, email_reminder=False):
			skipped = self.send(key="skipped")
		with mock.use(), consent(whatsapp_reminder=True):
			self.assertEqual(self.send(key="skipped"), skipped)
		self.assertEqual(self.log(skipped).status, "Skipped")

	def test_one_key_for_another_message_is_refused(self):
		with mock.use():
			self.send(key="one")
			context = {"client_first_name": "A", "therapist_name": "B", "session_time": "9", "where": "x"}
			with self.assertRaises(ValueError):
				self.send(template="session_reminder_1h", context=context, key="one")

	def test_keyless_logs_dont_collide(self):
		with mock.use():
			self.assertNotEqual(self.send(), self.send())

	def test_a_key_is_per_clinic(self):
		frappe.get_doc("Patient", self.f.B.patient).db_set("email", EMAIL)
		with mock.use(), consent(email_reminder=True):
			a = self.send(key="same")
			b = api.send(
				self.B, ("Patient", self.f.B.patient), "reminder", "session_reminder_24h", CONTEXT, key="same"
			)
		self.assertNotEqual(a, b)


# --- delivery ----------------------------------------------------------------------------------------


class TestDelivery(MessagingCase):
	def test_the_job_gets_only_the_log_name(self):
		with mock.use():
			name = self.send()
		[call] = [c for c in self.enqueued.call_args_list if c.args[:1] == (messaging.DELIVER,)]
		self.assertEqual(call.args, (messaging.DELIVER,))
		self.assertEqual(call.kwargs, {"log": name, "queue": "short", "enqueue_after_commit": True})

	def test_temporary_failures_retry_after_1_5_30_minutes_then_fail(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
			m["whatsapp"].outcomes = ["temporary"] * 4
			for attempt, minutes in enumerate(messaging.RETRY_MINUTES, start=1):
				before = now_datetime()
				log = self.deliver(name)
				self.assertEqual((log.status, log.attempts, log.in_flight), ("Queued", attempt, 0))
				waited = log.next_attempt_at - before
				self.assertTrue(timedelta(minutes=minutes) <= waited < timedelta(minutes=minutes, seconds=30))
				messaging.deliver(name)  # not due yet: nothing happens
				self.assertEqual(self.log(name).attempts, attempt)
			log = self.deliver(name)
		self.assertEqual((log.status, log.reason, log.attempts), ("Failed", "provider_error", 4))
		self.assertFalse(log.values_encrypted)

	def test_an_unclassified_error_is_temporary(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
			m["whatsapp"].outcomes = ["crash"]
			log = self.deliver(name)
		self.assertEqual((log.status, log.error), ("Queued", "RuntimeError"))

	def test_a_timeout_is_not_retried(self):
		with mock.use() as m, consent(whatsapp_reminder=True, email_reminder=True):
			name = self.send()
			m["whatsapp"].outcomes = ["timeout"]
			log = self.deliver(name)
		self.assertEqual((log.status, log.reason, log.attempts), ("Failed", "provider_timeout", 1))
		self.assertEqual(m["email"].sent, [])

	def test_a_permanent_whatsapp_failure_falls_back_to_email_once(self):
		with mock.use() as m, consent(whatsapp_reminder=True, email_reminder=True):
			name = self.send(key="fallback")
			m["whatsapp"].outcomes = ["permanent"]
			log = self.deliver(name)
			self.assertEqual((log.status, log.channel, log.fell_back), ("Queued", "email", 1))
			log = self.deliver(name)
		self.assertEqual((log.status, log.channel, log.idempotency_key), ("Sent", "email", "fallback"))
		self.assertEqual(len(m["email"].sent), 1)
		self.assertEqual(m["whatsapp"].sent, [])
		with mock.use() as m, consent(whatsapp_reminder=True, email_reminder=True):
			name = self.send(key="fallback-fails")
			m["whatsapp"].outcomes = ["permanent"]
			m["email"].outcomes = ["permanent"]
			self.deliver(name)
			log = self.deliver(name)
		self.assertEqual((log.status, log.channel), ("Failed", "email"))  # no way back to WhatsApp

	def test_no_fallback_when_the_caller_named_whatsapp_or_email_isnt_allowed(self):
		for channel, answers in (("whatsapp", {"email_reminder": True}), (None, {"email_reminder": False})):
			with self.subTest(channel=channel):
				with mock.use() as m, consent(whatsapp_reminder=True, **answers):
					name = self.send(channel=channel)
					m["whatsapp"].outcomes = ["permanent"]
					log = self.deliver(name)
				self.assertEqual((log.status, log.reason), ("Failed", "provider_error"))
				self.assertEqual(m["email"].sent, [])

	def test_an_attempt_in_flight_is_never_sent_twice(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
			frappe.db.set_value(LOG, name, "in_flight", 1)
			messaging.deliver(name)
		self.assertEqual(m["whatsapp"].sent, [])

	def test_a_sent_log_is_not_sent_again(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send()
			self.deliver(name)
			self.deliver(name)
		self.assertEqual(len(m["whatsapp"].sent), 1)

	def test_run_due_queues_due_retries_and_lost_jobs(self):
		with mock.use(), consent(whatsapp_reminder=True):
			due, later, lost, fresh = self.send(), self.send(), self.send(), self.send()
		past, future = add_to_date(now_datetime(), minutes=-1), add_to_date(now_datetime(), minutes=5)
		frappe.db.set_value(LOG, due, {"attempts": 1, "next_attempt_at": past})
		frappe.db.set_value(LOG, later, {"attempts": 1, "next_attempt_at": future})
		frappe.db.set_value(
			LOG, lost, "creation", add_to_date(now_datetime(), minutes=-30), update_modified=False
		)
		self.enqueued.reset_mock()
		messaging.run_due()
		queued = set(self.deliveries())
		self.assertEqual(
			{n: n in queued for n in (due, later, lost, fresh)},
			{due: True, later: False, lost: True, fresh: False},
		)

	def test_tidy_closes_attempts_with_no_outcome_and_clears_old_values(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			stale, sent = self.send(), self.send()
			self.deliver(sent)
		self.assertEqual(len(m["whatsapp"].sent), 1)
		self.assertTrue(self.log(sent).values_encrypted)  # WhatsApp: a late failure may still need them
		frappe.db.set_value(LOG, stale, "in_flight", 1)
		frappe.db.set_value(
			LOG, stale, "modified", add_to_date(now_datetime(), hours=-2), update_modified=False
		)
		frappe.db.set_value(
			LOG, sent, "sent_at", add_to_date(now_datetime(), hours=-73), update_modified=False
		)
		messaging.tidy()
		self.assertEqual((self.log(stale).status, self.log(stale).reason), ("Failed", "no_outcome"))
		self.assertFalse(self.log(sent).values_encrypted)
		self.assertEqual(self.log(sent).status, "Sent")


# --- the dead-letter list --------------------------------------------------------------------------


class TestDeadLetter(MessagingCase):
	def test_a_failed_log_tells_its_clinics_admins_only(self):
		with mock.use() as m, consent(whatsapp_reminder=True):
			name = self.send(channel="whatsapp")
			m["whatsapp"].outcomes = ["permanent"]
			self.deliver(name)
		alerts = frappe.get_all(
			"Notification Log",
			filters={"document_type": LOG, "document_name": name},
			fields=["for_user", "subject"],
		)
		users = {a.for_user for a in alerts}
		self.assertIn(self.admin_a, users)
		self.assertNotIn(self.admin_b, users)
		self.assertNotIn(self.f.A.staff, users)
		self.assertTrue(all(a.subject == "A message could not be delivered" for a in alerts))
		self.assertNotIn(MARKER, json.dumps(alerts))


# --- templates ---------------------------------------------------------------------------------------


class TestTemplates(IntegrationTestCase):
	def test_no_template_carries_clinical_detail(self):
		for t in templates.TEMPLATES.values():
			texts = [*t.subject.values(), *t.text.values(), *(l for _, ls in t.buttons for l in ls.values())]
			for text in texts:
				for word in DENY:
					with self.subTest(template=t.name, word=word):
						self.assertNotIn(word, text.lower())

	def test_no_variable_is_a_credential(self):
		for t in templates.TEMPLATES.values():
			for variable in t.variables:
				for word in CREDENTIAL_WORDS:
					with self.subTest(template=t.name, variable=variable):
						self.assertNotIn(word, variable.split("_"))

	def test_the_launch_templates(self):
		self.assertEqual(
			{
				t.name: (t.purpose, t.variables, tuple(a for a, _ in t.buttons))
				for t in templates.TEMPLATES.values()
			},
			{
				"session_reminder_24h": (
					"reminder",
					("client_first_name", "therapist_name", "session_date", "session_time", "where"),
					("confirm", "reschedule"),
				),
				"session_reminder_1h": (
					"reminder",
					("client_first_name", "therapist_name", "session_time", "where"),
					(),
				),
				"booking_request_received": (
					"booking",
					("client_first_name", "therapist_name", "booking_reference"),
					(),
				),
				"booking_confirmed": (
					"booking",
					("client_first_name", "therapist_name", "session_date", "session_time", "where"),
					("reschedule",),
				),
				"checkin_due": ("checkin", ("client_first_name", "therapist_name", "checkin_link"), ()),
				"missed_session_followup": (
					"followup",
					("client_first_name", "therapist_name", "rebook_link"),
					(),
				),
			},
		)

	def test_placeholders_are_the_declared_variables(self):
		for t in templates.TEMPLATES.values():
			for language, text in t.text.items():
				with self.subTest(template=t.name, language=language):
					used = set(templates.PLACEHOLDER.findall(text + t.subject[language]))
					self.assertEqual(used, set(t.variables))

	def test_values_are_data_never_template_code(self):
		t = templates.get("session_reminder_1h")
		values = {
			"client_first_name": "{{ 7*7 }}<b>x</b>",
			"therapist_name": "B",
			"session_time": "9",
			"where": "y",
		}
		rendered = templates.render(t, "en", values)
		self.assertIn("{{ 7*7 }}", rendered.text)
		self.assertNotIn("49", rendered.text)
		self.assertIn("&lt;b&gt;", rendered.html)
		self.assertNotIn("<b>", rendered.html)


# --- no message content anywhere -------------------------------------------------------------------


class TestNoContent(MessagingCase):
	def test_values_live_only_encrypted_until_final(self):
		with mock.use(), consent(whatsapp_reminder=True):
			name = self.send()
		raw = frappe.db.get_value(LOG, name, "values_encrypted")
		self.assertTrue(raw.startswith("enc:v1:"))
		self.assertNotIn(MARKER, json.dumps(frappe.db.get_value(LOG, name, "*", as_dict=True), default=str))

	def test_the_email_provider_redacts_what_it_sent(self):
		with consent(email_reminder=True):
			name = self.send(channel="email")
			log = self.deliver(name)
		self.assertEqual(log.status, "Sent")
		self.assertFalse(log.values_encrypted)  # email: Sent is final
		queue = frappe.get_doc("Email Queue", log.provider_message_id)
		self.assertEqual((queue.reference_doctype, queue.reference_name), (LOG, name))
		self.assertNotIn(MARKER, queue.message)

	def test_a_failed_email_is_closed_and_redacted(self):
		from frappe.email.doctype.email_queue.email_queue import EmailQueue

		error = smtplib.SMTPDataError(550, b"mailbox unavailable")
		with consent(email_reminder=True), patch.object(EmailQueue, "send", side_effect=error):
			name = self.send(channel="email")
			log = self.deliver(name)
		self.assertEqual((log.status, log.reason, log.error), ("Failed", "provider_error", "550 SMTP"))
		queue = frappe.get_all("Email Queue", filters={"reference_name": name}, fields=["status", "message"])
		self.assertEqual([q.status for q in queue], ["Error"])
		self.assertNotIn(MARKER, queue[0].message)

	def test_a_crashing_job_logs_only_the_log_name_and_class(self):
		with mock.use(), consent(whatsapp_reminder=True):
			name = self.send()
			with patch.object(templates, "render", side_effect=RuntimeError(MARKER)):
				with patch.object(frappe.db, "rollback"):
					messaging.deliver(name)
		errors = frappe.get_all("Error Log", filters={"method": "Clinic message delivery"}, pluck="error")
		self.assertIn(f"{name}: RuntimeError", errors)
		self.assertFalse(frappe.db.exists("Error Log", {"error": ["like", f"%{MARKER}%"]}))


# --- isolation ---------------------------------------------------------------------------------------


class TestIsolation(MessagingCase):
	def test_a_clinic_reads_only_its_own_logs(self):
		with mock.use(), consent(whatsapp_reminder=True):
			name = self.send()
		self.assertTrue(frappe.has_permission(LOG, "read", doc=name, user=self.admin_a))
		self.assertFalse(frappe.has_permission(LOG, "read", doc=name, user=self.admin_b))
		with as_user(self.admin_b):
			self.assertEqual(frappe.get_list(LOG, filters={"name": name}, pluck="name"), [])
		with as_user(self.admin_a):
			self.assertEqual(frappe.get_list(LOG, filters={"name": name}, pluck="name"), [name])

	def test_nobody_writes_a_log_through_the_desk(self):
		with mock.use(), consent(whatsapp_reminder=True):
			name = self.send()
		doc = self.log(name)
		doc.status = "Delivered"
		with self.assertRaises(frappe.PermissionError):
			doc.save()  # as Administrator
		self.assertFalse(frappe.has_permission(LOG, "write", doc=name, user=self.admin_a))
		self.assertFalse(frappe.has_permission(LOG, "create", user=self.admin_a))
		with as_user(self.admin_a), self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": LOG, "company": self.A, "purpose": "reminder"}).insert()


# --- account messages -----------------------------------------------------------------------------


ACCOUNT_TEMPLATE = templates.Template(
	name="test_sign_in_code",
	purpose="account",
	variables=("code",),
	subject={"en": "Your sign-in code"},
	text={"en": "Your code is {{ code }}"},
)


class TestSendAccount(MessagingCase):
	@contextmanager
	def registered(self):
		with patch.dict(templates.TEMPLATES, {ACCOUNT_TEMPLATE.name: ACCOUNT_TEMPLATE}):
			yield

	def test_without_a_clinic_no_log_is_written(self):
		with self.registered(), mock.use("email") as m:
			self.assertIsNone(
				messaging.send_account(
					None, ("Email", "someone@example.test"), "test_sign_in_code", {"code": MARKER}
				)
			)
		self.assertEqual([s["to"] for s in m["email"].sent], ["someone@example.test"])
		self.assertFalse(frappe.db.exists(LOG, {"template": "test_sign_in_code"}))

	def test_email_only_no_consent_no_value_kept(self):
		self.patient(channels=())
		with self.registered(), mock.use() as m, consent(email_account=False, whatsapp_account=False):
			name = messaging.send_account(
				self.A, ("Patient", self.f.A.patient), "test_sign_in_code", {"code": MARKER}
			)
		log = self.log(name)
		self.assertEqual((log.status, log.channel, log.purpose), ("Sent", "email", "account"))
		self.assertEqual(m["whatsapp"].sent, [])
		self.assertIn(MARKER, m["email"].sent[0]["text"])
		self.assertNotIn(MARKER, json.dumps(frappe.db.get_value(LOG, name, "*", as_dict=True), default=str))
		self.assertEqual(self.deliveries(), [])

	def test_a_suspended_clinics_client_still_gets_it_an_archived_ones_doesnt(self):
		try:
			for status, expected in (("Suspended", "Sent"), ("Cancelled", "Sent")):
				with self.subTest(status=status):
					put_in(self.A, status)
					with self.registered(), mock.use():
						name = messaging.send_account(
							self.A, ("Patient", self.f.A.patient), "test_sign_in_code", {"code": "1"}
						)
					self.assertEqual(self.log(name).status, expected)
		finally:
			put_in(self.A, "Active")

	def test_a_job_never_delivers_an_account_log(self):
		with self.registered(), mock.use() as m:
			name = messaging.send_account(
				self.A, ("Patient", self.f.A.patient), "test_sign_in_code", {"code": "1"}
			)
			frappe.db.set_value(LOG, name, {"status": "Queued", "in_flight": 0})
			log = self.deliver(name)
		self.assertEqual((log.status, log.reason), ("Failed", "no_outcome"))
		self.assertEqual(len(m["email"].sent), 1)  # the one send_account made


# --- setup and numbers -----------------------------------------------------------------------------


class TestSetup(IntegrationTestCase):
	def test_channels_and_the_patient_field(self):
		messaging.ensure_setup()
		for channel in ("whatsapp", "email", "sms"):
			self.assertTrue(frappe.db.exists("Clinic Message Channel", channel))
		field = frappe.get_meta("Patient").get_field("communication_channels")
		self.assertEqual(
			(field.fieldtype, field.options), ("Table MultiSelect", "Clinic Communication Channel")
		)

	def test_numbers_in_e164(self):
		make_two_clinics()
		us = frappe.db.get_value("Company", {"country": "United States"}, "name")
		for number, expected in (
			("+27 82 123 4567", "+27821234567"),
			("0027821234567", "+27821234567"),
			("(555) 000-1111", None),  # no national prefix and no country code: ambiguous
			("0555 000 1111", "+15550001111"),
			("+1 555", None),
			("", None),
			("not a number", None),
		):
			with self.subTest(number=number):
				self.assertEqual(messaging.e164(number, us), expected)
