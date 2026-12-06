"""A8: a clinic's portal clients sign in with a 6-digit code sent to them (specs/050-code-sign-in;
change spec Change 7).

Security tests first (workflow §1). A code that waits readable somewhere is a way to sign in as the
client: Frappe's email-link sign-in was switched off for some clients because a System Manager reads
every Email Queue row. So no code may be readable by staff anywhere in Frappe: Email Queue, Clinic
Message Log, Error Log, the request log, the cache, the code's own record.
"""

import hashlib
import json
import re
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, get_datetime, now_datetime, time_diff_in_seconds

from clinic_network import messaging, tenancy
from clinic_network.auth import code as sign_in
from clinic_network.messaging import providers
from clinic_network.messaging.providers import mock
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.test_tenancy import EndToEndCase

AUTH_CODE = "Clinic Auth Code"
LOG = messaging.LOG
CLIENT_MOBILE = "+15550143001"  # synthetic
OUTGOING = "Code Sign-in Test Outgoing"
REQUEST = "/api/method/clinic_network.auth.code.request_code"
VERIFY = "/api/method/clinic_network.auth.code.verify_code"
CODE = re.compile(r"\b(\d{6})\b")


def _outgoing_account():
	"""Frappe neither connects to the mail server in tests nor sends: the queue row says Sent."""
	if not frappe.db.exists("Email Account", OUTGOING):
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": OUTGOING,
				"email_id": "noreply-codes@platform.test",
				"enable_outgoing": 1,
				"default_outgoing": 1,
				"smtp_server": "localhost",
				"no_smtp_authentication": 1,
			}
		).insert()


def _codes(mocks) -> list[str]:
	return [CODE.search(m["text"]).group(1) for m in mocks["email"].sent]


def _plant(doc: dict) -> None:
	"""An automation row as an admin could leave it, without its form's own checks."""
	planted = frappe.get_doc(doc)
	planted.name = f"Code test {doc['doctype']} {frappe.generate_hash(length=6)}"
	planted.db_insert()


class CodeCase(IntegrationTestCase):
	"""Each test is undone on its own (Frappe rolls back once per class); outside real requests
	nothing commits, as in MessagingCase."""

	REQUESTS = False

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.A, cls.B = cls.f.A.company, cls.f.B.company
		messaging.ensure_setup()

	def setUp(self):
		super().setUp()
		if not self.REQUESTS:
			commit = patch.object(frappe.db, "commit")
			commit.start()
			self.addCleanup(commit.stop)
			frappe.db.savepoint("code_test")
			self.addCleanup(frappe.db.rollback, save_point="code_test")
			# Undone with the test: the request classes commit, and an outgoing account or a mobile
			# left on the site would change other apps' tests.
			_outgoing_account()
			frappe.db.set_value("Patient", self.f.A.portal_patient, "mobile", CLIENT_MOBILE)
		frappe.db.delete(AUTH_CODE)
		for company in (self.A, self.B):
			frappe.db.set_value("Clinic Account", company, "status", "Active")
			frappe.clear_document_cache("Clinic Account", company)

	def ask(self, identifier, clinic=None, address=None):
		"""Each ask from a fresh address unless one is given (one address may ask 2 codes an hour)."""
		if address is None:
			address = f"198.51.100.{frappe.generate_hash(length=6)}"  # synthetic
		sign_in.send_code(clinic or self.A, identifier, address)

	def check(self, identifier, code, clinic=None):
		return sign_in.check_code(clinic or self.A, identifier, code)

	@contextmanager
	def mocked(self):
		"""The Mock email provider, in this process and in the requests it makes (a request runs
		with its own `frappe.local`, which `mock.use` alone doesn't reach)."""
		with mock.use("email") as mocks:
			real = providers.get
			with patch.object(providers, "get", lambda channel: mocks.get(channel) or real(channel)):
				yield mocks

	def code_for(self, identifier=None, clinic=None) -> str:
		with self.mocked() as m:
			self.ask(identifier or self.f.A.client, clinic)
		codes = _codes(m)
		self.assertEqual(len(codes), 1)
		return codes[0]


# --- security: no code readable anywhere -----------------------------------------------------------


class TestNoCodeReadable(CodeCase):
	"""Every code the real Email provider sends, wherever Frappe could keep it."""

	def sent_code(self, identifier=None) -> str:
		captured = []
		real = sign_in._new_code

		def spy():
			captured.append(real())
			return captured[-1]

		with patch.object(sign_in, "_new_code", spy):
			self.ask(identifier or self.f.A.client)
		self.assertEqual(len(captured), 1)
		return captured[0]

	def assert_nowhere(self, code: str):
		for doctype, fields in (
			("Email Queue", ["message", "error"]),
			(LOG, ["*"]),
			("Error Log", ["error", "method", "metadata"]),
			(AUTH_CODE, ["*"]),
			("Communication", ["content", "subject"]),
		):
			rows = frappe.get_all(doctype, fields=fields, limit=0)
			with self.subTest(doctype=doctype):
				self.assertNotIn(code, json.dumps(rows, default=str))

	def test_a_sent_code_is_in_no_record(self):
		code = self.sent_code()
		queue = frappe.get_all(
			"Email Queue",
			filters={"reference_doctype": LOG},
			fields=["status", "message"],
			order_by="creation desc",
		)
		self.assertEqual(queue[0].status, "Sent")
		self.assertNotIn(code, queue[0].message)  # redacted once sent
		self.assert_nowhere(code)

	def test_an_email_that_failed_leaves_no_code(self):
		import smtplib

		from frappe.email.doctype.email_queue.email_queue import EmailQueue

		error = smtplib.SMTPDataError(550, b"mailbox unavailable")
		with patch.object(EmailQueue, "send", side_effect=error):
			code = self.sent_code()
		self.assert_nowhere(code)

	def test_the_record_holds_no_identifier_and_no_plain_hash(self):
		code = self.sent_code()
		row = json.dumps(frappe.get_all(AUTH_CODE, fields=["*"]), default=str).lower()
		for secret in (code, self.f.A.client, CLIENT_MOBILE):
			with self.subTest(secret=secret):
				self.assertNotIn(secret.lower(), row)
				self.assertNotIn(hashlib.sha256(secret.encode()).hexdigest(), row)

	def test_no_code_is_cached(self):
		code = self.sent_code()
		cache = frappe.cache
		for key in cache.scan_iter(match=f"{frappe.conf.db_name}|*".encode()):
			kind = cache.type(key)
			if kind == b"string":
				values = [cache.get(key) or b""]
			elif kind == b"hash":
				values = [v for pair in cache.hgetall(key).items() for v in pair]
			else:
				continue
			for value in values:
				with self.subTest(key=key):
					self.assertNotIn(code.encode(), value)

	def test_no_job_carries_a_code(self):
		with patch("frappe.enqueue") as enqueued:
			code = self.sent_code()
		self.assertNotIn(code, repr(enqueued.call_args_list))

	def test_a_code_the_email_would_leave_readable_is_never_made(self):
		"""As for reset links: sending suspended or muted, an Always BCC copy, an automation on
		Email Queue. Nothing is made, nothing is queued."""
		cases = {
			"suspended": lambda: frappe.db.set_default("suspend_email_queue", 1),
			"muted": lambda: setattr(frappe.flags, "mute_emails", True),
			"always_bcc": lambda: frappe.db.set_value(
				"Email Account", OUTGOING, "always_bcc", "copy@platform.test"
			),
			"webhook": lambda: _plant(
				{
					"doctype": "Webhook",
					"webhook_doctype": "Email Queue",
					"webhook_docevent": "after_insert",
					"request_url": "https://hooks.example.test/x",
					"enabled": 1,
				}
			),
			"notification": lambda: _plant(
				{
					"doctype": "Notification",
					"document_type": "Email Queue",
					"event": "Value Change",
					"channel": "System Notification",
					"subject": "queued",
					"enabled": 1,
				}
			),
			"server_script": lambda: _plant(
				{
					"doctype": "Server Script",
					"script_type": "DocType Event",
					"reference_doctype": "Email Queue",
					"doctype_event": "After Insert",
					"script": "pass",
					"disabled": 0,
				}
			),
			# review L1: copies the review found the first list missed
			"sent_folder": lambda: frappe.db.set_value(
				"Email Account",
				OUTGOING,
				{"append_emails_to_sent_folder": 1, "enable_incoming": 1, "use_imap": 1},
			),
			"override_email_send": lambda: stack.enter_context(
				patch(
					"frappe.get_hooks",
					side_effect=lambda hook=None, *a, _real=frappe.get_hooks, **k: (
						["other_app.mail.send"] if hook == "override_email_send" else _real(hook, *a, **k)
					),
				)
			),
		}
		if frappe.db.table_exists("Flow Trigger"):
			cases["flow_trigger"] = lambda: _plant(
				{"doctype": "Flow Trigger", "target_doctype": "Email Queue", "enabled": 1}
			)
		for case, apply in cases.items():
			with self.subTest(case=case), ExitStack() as stack:
				savepoint = f"sp_{case}"
				frappe.db.savepoint(savepoint)
				queued = frappe.db.count("Email Queue")
				try:
					apply()
					with patch.object(sign_in, "_new_code", side_effect=AssertionError("a code was made")):
						self.ask(self.f.A.client)
					self.assertEqual(frappe.db.count("Email Queue"), queued)
					self.assertFalse(frappe.db.exists(AUTH_CODE))
				finally:
					frappe.flags.mute_emails = False
					frappe.db.rollback(save_point=savepoint)
					# A rollback leaves the cached defaults as they were before it.
					frappe.defaults.clear_defaults_cache("__default")

	def test_clinic_staff_cant_read_the_codes(self):
		self.sent_code()
		for user in (self.f.A.staff, self.f.A.client):
			with self.subTest(user=user):
				self.assertFalse(frappe.has_permission(AUTH_CODE, "read", user=user))


class TestNoCodeInRequests(CodeCase, EndToEndCase):
	"""Real requests: the code travels in a POST body only, and Frappe's request records (the API
	Request Log, an Error Log's request metadata) never hold it."""

	REQUESTS = True

	def setUp(self):
		super().setUp()
		frappe.cache.delete_keys("rl:")
		frappe.db.set_single_value("System Settings", "log_api_requests", 1)
		self.addCleanup(frappe.db.set_single_value, "System Settings", "log_api_requests", 0)
		frappe.db.commit()

	def tearDown(self):
		frappe.db.delete(AUTH_CODE)
		frappe.db.commit()
		super().tearDown()

	def test_get_is_refused(self):
		"""Frappe refuses a method's other HTTP methods with a PermissionError."""
		for path in (REQUEST, VERIFY):
			with self.subTest(path=path):
				response = self.request(
					"get",
					path,
					self.f.A.domain,
					query_string={"identifier": self.f.A.client, "code": "123456"},
				)
				self.assertEqual(response.status_code, 403)

	def test_the_values_are_gone_before_the_rate_limiter_runs(self):
		"""Review L3: the rate limiter runs before the method and can fail with an Error Log, which
		records the request's form data."""
		seen = []

		def counted(*args, **kwargs):
			seen.append(dict(frappe.form_dict))
			return 1

		with patch.object(frappe.cache, "incrby", side_effect=counted):
			for path in (REQUEST, VERIFY):
				self.request(
					"post", path, self.f.A.domain, json={"identifier": self.f.A.client, "code": "123456"}
				)
		self.assertEqual(len(seen), 2)
		for form in seen:
			self.assertNotIn("identifier", form)
			self.assertNotIn("code", form)

	def test_an_error_during_sign_in_logs_no_code(self):
		code = self.code_for()
		frappe.db.commit()

		def boom(*args, **kwargs):
			frappe.log_error(title="code sign-in test")
			raise frappe.ValidationError("boom")

		with patch("clinic_network.tenancy.check_login", side_effect=boom):
			response = self.request(
				"post", VERIFY, self.f.A.domain, json={"identifier": self.f.A.client, "code": code}
			)
		self.assertNotEqual(response.status_code, 200)
		frappe.db.rollback()
		rows = frappe.get_all("Error Log", fields=["error", "metadata"], limit=0)
		self.assertNotIn(code, json.dumps(rows, default=str))
		logged = frappe.get_all("API Request Log", fields=["path", "method"], limit=0)
		self.assertNotIn(code, json.dumps(logged, default=str))


# --- who gets a code, and where it works -----------------------------------------------------------


class TestWhoGetsACode(CodeCase):
	def test_the_clinics_portal_client_by_email_or_mobile(self):
		for identifier in (
			self.f.A.client,
			f"  {self.f.A.client.upper()} ",
			CLIENT_MOBILE,
			"+1 555 014 3001",
		):
			with self.subTest(identifier=identifier), self.mocked() as m:
				self.ask(identifier)
				self.assertEqual([s["to"] for s in m["email"].sent], [self.f.A.client])

	def test_the_log_names_the_client_and_no_value(self):
		with self.mocked():
			self.ask(self.f.A.client)
		log = frappe.get_all(LOG, filters={"purpose": "account"}, fields=["*"], order_by="creation desc")[0]
		self.assertEqual((log.company, log.template, log.status), (self.A, sign_in.TEMPLATE, "Sent"))

	def test_nobody_else_gets_one_and_the_answer_is_the_same(self):
		staff_patient = make_user(
			f"staff-patient-{frappe.generate_hash(length=6)}@clinic-a.test", ["Physician"]
		)
		grant_clinic(staff_patient, self.A)
		linked = frappe.get_doc(
			{"doctype": "Patient", "first_name": "Staff Patient", "sex": "Female", "company": self.A}
		).insert()
		# Tenancy refuses this link today; a site from before that check may still hold one.
		frappe.db.set_value("Patient", linked.name, "user_id", staff_patient)
		disabled = make_user(f"disabled-{frappe.generate_hash(length=6)}@example.test", [], "Website User")
		frappe.get_doc(
			{
				"doctype": "Patient",
				"first_name": "Disabled",
				"sex": "Female",
				"company": self.A,
				"user_id": disabled,
			}
		).insert()
		frappe.db.set_value("User", disabled, "enabled", 0)
		for who, clinic in (
			(self.f.B.client, self.A),  # another clinic's client
			(self.f.A.client, self.B),  # A's client on B's address
			(self.f.A.client, None),  # the platform's address
			(self.f.A.staff, self.A),  # staff
			(staff_patient, self.A),  # staff who are also a patient
			(self.f.platform, self.A),
			("Administrator", self.A),
			(disabled, self.A),
			("nobody@example.test", self.A),
			("", self.A),
		):
			with self.subTest(who=who, clinic=clinic), self.mocked() as m:
				sign_in.send_code(clinic, who)
				self.assertEqual(m["email"].sent, [])
		self.assertFalse(frappe.db.exists(AUTH_CODE))

	def test_an_archived_clinic_sends_none(self):
		frappe.db.set_value("Clinic Account", self.A, "status", "Archived")
		frappe.clear_document_cache("Clinic Account", self.A)
		with self.mocked() as m:
			self.ask(self.f.A.client)
		self.assertEqual(m["email"].sent, [])

	def test_at_most_five_codes_an_hour_per_client(self):
		with self.mocked() as m:
			for _ in range(sign_in.CODES_PER_HOUR + 2):
				self.ask(self.f.A.client)
		self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_HOUR)

	def test_the_limit_counts_the_client_whatever_they_typed(self):
		"""Review M1: by email and by mobile, one budget and one live code."""
		with self.mocked() as m:
			for _ in range(sign_in.CODES_PER_HOUR):
				self.ask(self.f.A.client)
				self.ask(CLIENT_MOBILE)
		self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_HOUR)
		self.assertEqual(frappe.db.count(AUTH_CODE, {"status": "Active"}), 1)

	def test_a_code_by_mobile_replaces_the_code_by_email(self):
		by_email = self.code_for()
		by_mobile = self.code_for(CLIENT_MOBILE)
		if by_email != by_mobile:
			self.assertIsNone(self.check(self.f.A.client, by_email))
		self.assertEqual(self.check(CLIENT_MOBILE, by_mobile), self.f.A.client)

	def test_at_most_ten_codes_a_day_per_client(self):
		"""Review M1: guesses don't renew without end. Reaching the day's limit is logged once,
		naming nobody."""
		title = "Code sign-in: a client reached the day's code limit"
		frappe.db.delete("Error Log", {"method": title})
		with self.mocked() as m:
			for _ in range(2):
				for _ in range(sign_in.CODES_PER_HOUR):
					self.ask(self.f.A.client)
				earlier = add_to_date(now_datetime(), hours=-2)
				frappe.db.set_value(AUTH_CODE, {"company": self.A}, "creation", earlier)
			self.ask(self.f.A.client)
		self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_DAY)
		logs = frappe.get_all("Error Log", filters={"method": title}, pluck="error")
		self.assertEqual(len(logs), 1)
		self.assertNotIn(self.f.A.client, logs[0])

	def test_one_address_cant_spend_a_clients_hourly_budget(self):
		"""Review M2: one address asks 2 codes an hour for a client; the client still gets theirs."""
		with self.mocked() as m:
			for _ in range(sign_in.CODES_PER_HOUR):
				self.ask(self.f.A.client, address="203.0.113.7")
			self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_ADDRESS)
			self.ask(self.f.A.client, address="192.0.2.10")
		self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_ADDRESS + 1)

	def test_one_address_cant_spend_a_clients_day(self):
		"""Review re-check: 2 an hour from one address would reach the day's 10 in five hours."""
		with self.mocked() as m:
			for _ in range(3):
				for _ in range(sign_in.CODES_PER_ADDRESS):
					self.ask(self.f.A.client, address="203.0.113.8")
				frappe.db.set_value(
					AUTH_CODE, {"company": self.A}, "creation", add_to_date(now_datetime(), hours=-2)
				)
		self.assertEqual(len(m["email"].sent), sign_in.CODES_PER_ADDRESS_DAY)


class TestTheCode(CodeCase):
	def test_the_right_code_signs_in_once(self):
		code = self.code_for()
		self.assertEqual(self.check(self.f.A.client, code), self.f.A.client)
		self.assertIsNone(self.check(self.f.A.client, code))

	def test_by_mobile_too(self):
		code = self.code_for(CLIENT_MOBILE)
		self.assertEqual(self.check("+1 (555) 014-3001", code), self.f.A.client)

	def test_only_on_the_clients_own_clinic(self):
		code = self.code_for()
		self.assertIsNone(self.check(self.f.A.client, code, clinic=self.B))
		self.assertIsNone(sign_in.check_code(None, self.f.A.client, code))
		self.assertEqual(self.check(self.f.A.client, code), self.f.A.client)

	def test_it_expires_after_ten_minutes(self):
		code = self.code_for()
		later = add_to_date(now_datetime(), minutes=sign_in.CODE_MINUTES, seconds=1)
		with patch.object(sign_in, "now_datetime", return_value=later):
			self.assertIsNone(self.check(self.f.A.client, code))

	def test_three_wrong_codes_lock_it_until_a_new_one(self):
		code = self.code_for()
		wrong = f"{(int(code) + 1) % 1000000:06d}"
		for _ in range(sign_in.WRONG_CODES):
			self.assertIsNone(self.check(self.f.A.client, wrong))
		self.assertIsNone(self.check(self.f.A.client, code))  # locked
		new = self.code_for()
		self.assertEqual(self.check(self.f.A.client, new), self.f.A.client)

	def test_a_new_code_replaces_the_old_one(self):
		old = self.code_for()
		new = self.code_for()
		if old != new:
			self.assertIsNone(self.check(self.f.A.client, old))
		self.assertEqual(self.check(self.f.A.client, new), self.f.A.client)

	def test_a_code_signs_in_only_the_client_it_was_sent_to(self):
		"""Review L2: the mobile names another client by the time the code is checked."""
		code = self.code_for(CLIENT_MOBILE)
		other = make_user(f"other-client-{frappe.generate_hash(length=6)}@example.test", [], "Website User")
		frappe.db.set_value("Patient", self.f.A.portal_patient, "user_id", other)
		tenancy.clear_membership_cache()  # a new request would start without it
		self.assertEqual(sign_in._client(self.A, CLIENT_MOBILE), other)  # a portal client of A now
		self.assertIsNone(self.check(CLIENT_MOBILE, code))

	def test_a_client_who_stopped_being_one_cant_use_their_code(self):
		code = self.code_for()
		frappe.db.set_value("User", self.f.A.client, "enabled", 0)
		self.assertIsNone(self.check(self.f.A.client, code))

	def test_codes_are_six_digits_from_a_secure_source(self):
		with patch("secrets.randbelow", return_value=42) as drawn:
			self.assertEqual(sign_in._new_code(), "000042")
		drawn.assert_called_once_with(1000000)


# --- signing in over HTTP: the session and the shared device --------------------------------------


def _sid(response) -> tuple[str, str]:
	cookie = next(c for c in response.headers.getlist("Set-Cookie") if c.startswith("sid="))
	return cookie.split("=", 1)[1].split(";", 1)[0], cookie


class TestSignInRequests(CodeCase, EndToEndCase):
	REQUESTS = True

	def setUp(self):
		super().setUp()
		frappe.cache.delete_keys("rl:")
		frappe.db.commit()

	def tearDown(self):
		frappe.db.delete(AUTH_CODE)
		frappe.db.commit()
		super().tearDown()

	def post(self, path, host, **data):
		return self.request("post", path, host, json=data)

	def signed_in(self, shared=False, host=None):
		with self.mocked() as m:
			response = self.post(REQUEST, host or self.f.A.domain, identifier=self.f.A.client)
		self.assertEqual(response.status_code, 200)
		code = _codes(m)[0]
		frappe.db.commit()
		return self.post(
			VERIFY, host or self.f.A.domain, identifier=self.f.A.client, code=code, shared_device=int(shared)
		)

	def whoami(self, sid, host=None):
		response = self.whoami_response(sid, host)
		return response.json.get("message") if response.status_code == 200 else None

	def whoami_response(self, sid, host=None):
		"""Buffered: the response is closed in the request's own thread, so Frappe's after-response
		work (writing the session's last request back) runs as it does for a real request."""
		return self.request(
			"get",
			"/api/method/frappe.auth.get_logged_user",
			host or self.f.A.domain,
			headers={"Cookie": f"sid={sid}"},
			buffered=True,
		)

	def test_the_same_answer_for_anyone(self):
		answers = set()
		for who in (self.f.A.client, self.f.B.client, self.f.A.staff, "nobody@example.test"):
			with self.mocked():
				response = self.post(REQUEST, self.f.A.domain, identifier=who)
			answers.add((response.status_code, json.dumps(response.json, sort_keys=True)))
		self.assertEqual(len(answers), 1)

	def test_a_code_signs_in_on_the_clinics_address(self):
		response = self.signed_in()
		self.assertEqual(response.status_code, 200)
		sid, cookie = _sid(response)
		self.assertIn("Max-Age", cookie)  # remembered, as Frappe's own sign-in
		later = self.whoami_response(sid)
		self.assertEqual(later.json.get("message"), self.f.A.client)
		self.assertIn("Max-Age", _sid(later)[1])
		self.assertIsNone(self.whoami(sid, self.f.B.domain))

	def test_the_work_runs_after_the_response(self):
		"""Review T6: nothing is looked up or sent before the answer goes."""
		callbacks = []
		with (
			self.mocked() as m,
			patch.object(sign_in, "commit_after_response", side_effect=callbacks.append),
		):
			response = self.post(REQUEST, self.f.A.domain, identifier=self.f.A.client)
			self.assertEqual(response.status_code, 200)
			self.assertEqual((m["email"].sent, frappe.db.count(AUTH_CODE)), ([], 0))
			self.assertEqual(len(callbacks), 1)
			callbacks[0]()
		self.assertEqual(len(m["email"].sent), 1)

	def test_checks_are_rate_limited_by_address(self):
		"""Review T8."""
		statuses = [
			self.post(VERIFY, self.f.A.domain, identifier="nobody@example.test", code="000000").status_code
			for _ in range(sign_in.VERIFIES_PER_IP + 1)
		]
		self.assertEqual(statuses[-1], 429)
		self.assertNotIn(429, statuses[:-1])

	def test_a_wrong_code_is_refused_with_one_answer(self):
		with self.mocked():
			self.post(REQUEST, self.f.A.domain, identifier=self.f.A.client)
		answers = set()
		for who in (self.f.A.client, "nobody@example.test"):
			response = self.post(VERIFY, self.f.A.domain, identifier=who, code="000000")
			answers.add((response.status_code, json.dumps(response.json.get("exception"), sort_keys=True)))
		self.assertEqual(len(answers), 1)
		self.assertEqual(next(iter(answers))[0], 401)

	def test_a_wrong_code_is_counted_despite_the_refusal(self):
		with self.mocked():
			self.post(REQUEST, self.f.A.domain, identifier=self.f.A.client)
		self.post(VERIFY, self.f.A.domain, identifier=self.f.A.client, code="000000")
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value(AUTH_CODE, {"company": self.A}, "wrong_codes"), 1)

	def test_a_shared_device_gets_a_session_cookie_and_a_fifteen_minute_idle_sign_out(self):
		response = self.signed_in(shared=True)
		self.assertEqual(response.status_code, 200)
		sid, cookie = _sid(response)
		self.assertNotIn("Max-Age", cookie)
		self.assertNotIn("Expires", cookie)
		later = self.whoami_response(sid)
		self.assertEqual(later.json.get("message"), self.f.A.client)
		# review H1: Frappe sets the cookie again on every request; it stays a session cookie
		self.assertNotIn("Max-Age", _sid(later)[1])
		self.assertNotIn("Expires", _sid(later)[1])
		self._idle(sid, minutes=sign_in.SHARED_IDLE_MINUTES + 1)
		self.assertIsNone(self.whoami(sid))

	def test_a_shared_device_session_stays_while_used(self):
		"""Review T3, N3: each request writes the last request back, in the cache and in the table,
		also for a session found in the cache (Frappe writes that one at most every 10 minutes)."""
		sid, _ = _sid(self.signed_in(shared=True))
		for from_table in (True, False):
			with self.subTest(from_table=from_table):
				self._idle(sid, minutes=sign_in.SHARED_IDLE_MINUTES - 7, from_table=from_table)
				self.assertEqual(self.whoami(sid), self.f.A.client)
				for stored in self._last_updated(sid):
					self.assertLess(abs(time_diff_in_seconds(now_datetime(), stored)), 60)

	def test_an_ordinary_session_isnt_ended_after_fifteen_minutes(self):
		sid, _ = _sid(self.signed_in())
		self._idle(sid, minutes=sign_in.SHARED_IDLE_MINUTES + 1)
		self.assertEqual(self.whoami(sid), self.f.A.client)

	def _last_updated(self, sid) -> list:
		"""The session's last request, as the cache and the table hold it."""
		from frappe.utils.data import sha256_hash

		key = sha256_hash(sid)
		table = frappe.qb.DocType("Sessions")
		frappe.db.rollback()  # see the request's commits
		frappe.local.cache.pop(frappe.cache.make_key("session"), None)  # and its writes to Redis
		row = frappe.qb.from_(table).select(table.sessiondata).where(table.sid == key).run()
		return [
			get_datetime(frappe.cache.hget("session", key)["last_updated"]),
			get_datetime(frappe.parse_json(row[0][0])["last_updated"]),
		]

	def _idle(self, sid, minutes, from_table=True):
		"""Move the session's last request `minutes` back in the table, and drop it from the cache:
		read back from the table, only `end_idle_shared_session` ends it (Frappe's own expiry check
		covers the cache only; review T2). Or, `from_table=False`, move it back in the cache too."""
		from frappe.utils.data import sha256_hash

		then = add_to_date(now_datetime(), minutes=-minutes)
		key = sha256_hash(sid)
		if from_table:
			frappe.cache.hdel("session", key)
		else:
			data = frappe.cache.hget("session", key)
			data["last_updated"] = then
			frappe.cache.hset("session", key, data)
		table = frappe.qb.DocType("Sessions")  # a table with no DocType
		row = frappe.qb.from_(table).select(table.sessiondata).where(table.sid == key).run()
		stored = frappe.parse_json(row[0][0])
		stored["last_updated"] = str(then)
		frappe.qb.update(table).set(table.sessiondata, json.dumps(stored, default=str)).set(
			table.lastupdate, then
		).where(table.sid == key).run()
		frappe.db.commit()

	def test_requests_are_rate_limited_by_address(self):
		statuses = []
		with self.mocked():
			for _ in range(sign_in.REQUESTS_PER_IP + 1):
				statuses.append(
					self.post(REQUEST, self.f.A.domain, identifier="nobody@example.test").status_code
				)
		self.assertEqual(statuses[-1], 429)
		self.assertNotIn(429, statuses[:-1])


class TestCleanUp(CodeCase):
	def test_codes_older_than_a_day_are_deleted(self):
		self.code_for()
		name = frappe.get_all(AUTH_CODE, pluck="name")[0]
		sign_in.clean_up()
		self.assertTrue(frappe.db.exists(AUTH_CODE, name))
		frappe.db.set_value(AUTH_CODE, name, "creation", add_to_date(now_datetime(), hours=-25))
		sign_in.clean_up()
		self.assertFalse(frappe.db.exists(AUTH_CODE, name))

	def test_a_send_that_never_finished_is_closed_and_redacted(self):
		"""A worker that died mid-send leaves the row "Sending" with the code in it."""
		from frappe.email.doctype.email_queue.email_queue import EmailQueue

		with (
			patch.object(EmailQueue, "send", lambda queue, *a, **k: None),
			patch("clinic_network.messaging.providers.email._close"),  # as if the worker died
			patch.object(sign_in, "_new_code", return_value="246813"),
		):
			self.ask(self.f.A.client)
		log = frappe.get_all(LOG, filters={"purpose": "account"}, pluck="name", order_by="creation desc")[0]
		queue = frappe.get_all("Email Queue", filters={"reference_name": log}, pluck="name")
		self.assertIn("246813", frappe.db.get_value("Email Queue", queue[0], "message"))
		frappe.db.set_value("Email Queue", queue[0], "status", "Sending")
		earlier = add_to_date(now_datetime(), minutes=-(sign_in.CODE_MINUTES + 1))
		frappe.db.set_value(LOG, log, "creation", earlier)
		sign_in.clean_up()
		row = frappe.db.get_value("Email Queue", queue[0], ["status", "message"], as_dict=True)
		self.assertEqual(row.status, "Error")
		self.assertNotIn("246813", row.message)

	def stuck(self, code: str) -> tuple[str, str]:
		"""A code email whose row kept its body: the log and the Email Queue row."""
		from frappe.email.doctype.email_queue.email_queue import EmailQueue

		with (
			patch.object(EmailQueue, "send", lambda queue, *a, **k: None),
			patch("clinic_network.messaging.providers.email._close"),
			patch.object(sign_in, "_new_code", return_value=code),
		):
			self.ask(self.f.A.client)
		log = frappe.get_all(LOG, filters={"purpose": "account"}, pluck="name", order_by="creation desc")[0]
		return log, frappe.get_all("Email Queue", filters={"reference_name": log}, pluck="name")[0]

	def test_a_sent_email_whose_redaction_failed_is_redacted(self):
		"""Review L6: Frappe only logs a failed redaction; the row is Sent with the code in it."""
		log, queue = self.stuck("135792")
		frappe.db.set_value("Email Queue", queue, "status", "Sent")
		frappe.db.set_value(
			LOG, log, "creation", add_to_date(now_datetime(), minutes=-(sign_in.CODE_MINUTES + 1))
		)
		sign_in.clean_up()
		row = frappe.db.get_value("Email Queue", queue, ["status", "message"], as_dict=True)
		self.assertEqual(row.status, "Sent")
		self.assertNotIn("135792", row.message)

	def test_a_send_in_progress_and_other_emails_are_left_alone(self):
		"""Review T5: a code email under 10 minutes old, and an email that isn't a code's."""
		_, queue = self.stuck("975318")
		frappe.db.set_value("Email Queue", queue, "status", "Sending")
		other = frappe.sendmail(
			recipients=["someone@example.test"], subject="Not a code", message="Hello 864213", now=False
		)
		frappe.db.set_value(
			"Email Queue",
			other.name,
			"creation",
			add_to_date(now_datetime(), hours=-1),
			update_modified=False,
		)
		sign_in.clean_up()
		row = frappe.db.get_value("Email Queue", queue, ["status", "message"], as_dict=True)
		self.assertEqual(row.status, "Sending")
		self.assertIn("975318", row.message)
		self.assertIn("864213", frappe.db.get_value("Email Queue", other.name, "message"))
