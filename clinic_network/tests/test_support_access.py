"""Support access grants (spec 3.5, 5.1, 7; specs/008-support-access). Real requests with Host headers.

The card's cases: no grant, pending, approved, expired, revoked, wrong clinic, forged approval; plus
where a grant works (the clinic's platform subdomain only), what it may never give (platform
powers, platform records, realtime rooms, two clinics), the audit trail the clinic can read and the
lifecycle limits. Each test commits (the test client runs on its own connection) and starts from no
grants.
"""

from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe import _
from frappe.core.doctype.user.user import generate_keys
from frappe.tests.classes.context_managers import freeze_time, set_user
from frappe.tests.test_api import FrappeAPITestCase, make_request
from frappe.utils import add_to_date, get_test_client, now_datetime
from frappe.utils.password import check_password, update_password

from clinic_network import audit, sessions, support_access, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user, whitelisted_for_test
from clinic_network.tests.suspension_harness import make_clinic_s, put_in

PASSWORD = "Synthetic-Pass-4-Tests!"
NEW_PASSWORD = "Another-Synthetic-Pass-7!"
PLATFORM_HOST = "platform.test"  # the platform's own host, and the platform domain in these tests
# Each clinic's platform subdomain (provisioning creates it); a grant works only there.
SUBDOMAIN = {"A": "a.platform.test", "B": "b.platform.test", "S": "s.platform.test"}
SUPPORT = "support-desk@platform.test"
SUPPORT_ROLE = "Platform Support"
# A dedicated support account: the support role, plus what they may do inside a clinic (FR-007).
SUPPORT_ROLES = [SUPPORT_ROLE, "Physician"]
NOT_FOR_SUPPORT = ("Platform Admin", "Platform Billing", "Clinic Admin", "System Manager")
GRANT = "Support Access Grant"
M = "/api/method/clinic_network.support_access."
UPDATE_PASSWORD = "/api/method/frappe.core.doctype.user.user.update_password"


def _ensure_role(role: str):
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()


def tearDownModule():
	for domain in SUBDOMAIN.values():
		frappe.delete_doc_if_exists("Clinic Domain", domain)
	# Leave no rows behind that point at deleted grants (or, from frozen-time tests, lie in the
	# future); sealed rows stay, or the clinic's seal chain would break.
	frappe.db.delete("Clinic Audit Log", {"reference_doctype": GRANT, "sealed_on": ["is", "not set"]})
	frappe.db.delete(GRANT)
	frappe.db.commit()


class SupportAccessCase(FrappeAPITestCase):
	TEST_CLIENT = get_test_client(use_cookies=False)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.s = make_clinic_s()
		cls.company = {"A": cls.f.A.company, "B": cls.f.B.company, "S": cls.s.company}
		cls.own = {"A": cls.f.A.domain, "B": cls.f.B.domain, "S": cls.s.domain}  # the clinic's own domain
		for key, domain in SUBDOMAIN.items():
			if not frappe.db.exists("Clinic Domain", domain):
				values = {"domain": domain, "company": cls.company[key], "dns_verified": 1}
				frappe.get_doc({"doctype": "Clinic Domain", **values}).insert()
		for role in ("Clinic Admin", SUPPORT_ROLE):
			_ensure_role(role)
		cls.admin = {}
		for key in ("A", "B", "S"):
			admin = make_user(f"admin-{key.lower()}@clinic-{key.lower()}.test", ["Clinic Admin"])
			grant_clinic(admin, cls.company[key])
			cls.admin[key] = admin
		cls.auditor = {}
		for key in ("A", "B"):
			auditor = make_user(f"auditor-{key.lower()}@clinic-{key.lower()}.test", ["Clinic Auditor"])
			grant_clinic(auditor, cls.company[key])
			cls.auditor[key] = auditor
		cls.support = make_user(SUPPORT, SUPPORT_ROLES)
		frappe.get_doc("User", cls.support).remove_roles(*NOT_FOR_SUPPORT)
		cls.tokens = {}
		for user in (cls.support, cls.f.platform, cls.f.A.staff, *cls.admin.values()):
			update_password(user, PASSWORD)
			secret = generate_keys(user)["api_secret"]
			cls.tokens[user] = f"token {frappe.db.get_value('User', user, 'api_key')}:{secret}"
		tenancy.clear_membership_cache()
		frappe.db.commit()

	def setUp(self):
		patcher = patch("clinic_network.domains.platform_domain", return_value=PLATFORM_HOST)
		patcher.start()
		self.addCleanup(patcher.stop)
		super().setUp()
		frappe.db.delete(GRANT)
		self.new_support_token()  # an ended grant clears the account's API key
		frappe.cache.delete_keys("rl:")

	def new_support_token(self):
		secret = generate_keys(self.support)["api_secret"]
		self.tokens[self.support] = f"token {frappe.db.get_value('User', self.support, 'api_key')}:{secret}"
		frappe.db.commit()

	def set_roles(self, *add, remove=()):
		user = frappe.get_doc("User", self.support)
		if add:
			user.add_roles(*add)
		if remove:
			user.remove_roles(*remove)
		frappe.db.commit()

	def is_support(self, response) -> bool:
		return response.status_code == 200 and response.json.get("message") == self.support

	# --- requests ---------------------------------------------------------------------------------

	def request(self, method, path, host, **kwargs):
		headers = {"Host": host, "X-Frappe-Site-Name": frappe.local.site, **kwargs.pop("headers", {})}
		target = getattr(self.TEST_CLIENT, method)
		return make_request(target=target, args=(path,), kwargs={"headers": headers, **kwargs})

	def as_(self, user, method, path, host, **kwargs):
		headers = {"Authorization": self.tokens[user], **kwargs.pop("headers", {})}
		return self.request(method, path, host, headers=headers, **kwargs)

	def login(self, user, host):
		return self.request("post", "/api/method/login", host, json={"usr": user, "pwd": PASSWORD})

	def session(self, user, host) -> dict:
		response = self.login(user, host)
		self.assertEqual(response.status_code, 200, response.data)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		return {"Cookie": f"sid={sid}"}

	def whoami(self, host, **kwargs):
		return self.request("get", "/api/method/frappe.auth.get_logged_user", host, **kwargs)

	def support_on(self, host):
		"""Status of a support-user API-key request on `host`."""
		return self.as_(self.support, "get", "/api/method/frappe.auth.get_logged_user", host).status_code

	# --- grants -----------------------------------------------------------------------------------

	def request_grant(self, company, user=SUPPORT, hours=2, expect=200) -> str | None:
		expires_on = str(add_to_date(now_datetime(), hours=hours))
		response = self.as_(
			self.f.platform,
			"post",
			M + "request_grant",
			PLATFORM_HOST,
			json={
				"company": company,
				"platform_user": user,
				"reason": "Synthetic ticket",
				"expires_on": expires_on,
			},
		)
		self.assertEqual(response.status_code, expect, response.data)
		return response.json["message"] if expect == 200 else None

	def approve(self, grant, key="A", host=None, expect=200, user=None):
		host = host or self.own[key]  # admins approve on any of their clinic's addresses
		response = self.as_(user or self.admin[key], "post", M + "approve", host, json={"grant": grant})
		self.assertEqual(response.status_code, expect, response.data)
		return response

	def live_grant(self, key="A", hours=2) -> str:
		grant = self.request_grant(self.company[key], hours=hours)
		self.approve(grant, key)
		return grant

	def status_of(self, grant) -> str:
		frappe.db.commit()  # see what the requests committed since this connection last read
		return frappe.db.get_value(GRANT, grant, "status")

	@contextmanager
	def audit_queue(self, grant):
		"""Audit entries queued for `grant`, captured at the queue: in production the worker writes
		them after the request, so a refused (rolled-back) request keeps its row; in tests the queue
		runs inside the request."""
		queued, real_enqueue = [], frappe.enqueue

		def capture(*args, **kwargs):
			entries = kwargs.get("entries") or [{}]
			if (
				args[:1] == ("clinic_network.audit.write_entries",)
				and entries[0].get("reference_name") == grant
			):
				queued.extend(entries)
				return None
			return real_enqueue(*args, **kwargs)

		with patch("frappe.enqueue", side_effect=capture):
			yield queued


class TestNoStandingAccess(SupportAccessCase):
	def test_no_grant(self):
		self.assertEqual(self.login(self.support, SUBDOMAIN["A"]).status_code, 401)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		self.assertEqual(self.support_on(PLATFORM_HOST), 403)  # a support account has no platform access

	def test_pending_grant(self):
		grant = self.request_grant(self.f.A.company)
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertEqual(self.login(self.support, SUBDOMAIN["A"]).status_code, 401)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)

	def test_a_grant_does_not_apply_outside_the_support_users_own_requests(self):
		self.live_grant("A")
		self.assertEqual(tenancy.access(self.support)[0], tenancy.NOBODY)  # no request: a job, console
		with set_user(self.f.A.staff):
			self.assertEqual(tenancy.access(self.support)[0], tenancy.NOBODY)


class TestApprovedGrant(SupportAccessCase):
	def test_the_test_write_route_is_no_endpoint(self):
		"""The read-only tests' write route is whitelisted only while they run."""
		path = "/api/method/clinic_network.tests.test_support_access.write_without_checks"
		body = {"patient": "Synthetic Missing Patient"}  # nothing to change, even if it ran
		response = self.as_(self.f.platform, "post", path, PLATFORM_HOST, json=body)
		self.assertEqual(response.status_code, 403, response.data)
		self.assertNotIn(write_without_checks, frappe.whitelisted)

	def test_approved_grant_opens_that_clinic_and_only_its_records(self):
		grant = self.live_grant("A")
		self.assertEqual(self.status_of(grant), "Approved")
		self.assertEqual(self.login(self.support, SUBDOMAIN["A"]).status_code, 200)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)

		listed = self.as_(
			self.support,
			"get",
			"/api/resource/Patient",
			SUBDOMAIN["A"],
			query_string={"limit_page_length": 0},
		)
		self.assertEqual(listed.status_code, 200, listed.data)
		names = {row["name"] for row in listed.json["data"]}
		self.assertIn(self.f.A.patient, names)
		self.assertNotIn(self.f.B.patient, names)
		own = self.as_(self.support, "get", f"/api/resource/Patient/{self.f.A.patient}", SUBDOMAIN["A"])
		self.assertEqual(own.status_code, 200)
		other = self.as_(self.support, "get", f"/api/resource/Patient/{self.f.B.patient}", SUBDOMAIN["A"])
		self.assertEqual(other.status_code, 403)

	def test_the_platform_address_gives_nothing(self):
		self.live_grant("A")
		self.assertEqual(self.login(self.support, PLATFORM_HOST).status_code, 401)
		listed = self.as_(self.support, "get", "/api/resource/Patient", PLATFORM_HOST)
		self.assertEqual(listed.status_code, 403, listed.data)

	def test_wrong_clinic(self):
		self.live_grant("A")
		for host in (SUBDOMAIN["B"], self.own["B"]):
			self.assertEqual(self.login(self.support, host).status_code, 401)
			self.assertEqual(self.support_on(host), 403)
		# naming another clinic's record on the granted clinic's address (Wave 1's argument guard)
		path = "/api/method/healthcare.healthcare.doctype.patient.patient.get_patient_detail"
		response = self.as_(
			self.support, "get", path, SUBDOMAIN["A"], query_string={"patient": self.f.B.patient}
		)
		self.assertEqual(response.status_code, 403)

	def test_another_clinics_admin_cannot_approve(self):
		grant = self.request_grant(self.f.A.company)
		self.approve(grant, "B", expect=403)  # B's admin, on B's address
		self.approve(grant, "A", host=self.own["B"], user=self.admin["B"], expect=403)
		self.approve("SAG-99999", "A", expect=403)  # a missing grant looks like another clinic's
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)

	def test_a_clinic_admin_lists_only_its_own_grants(self):
		a = self.request_grant(self.f.A.company)
		b = self.request_grant(self.f.B.company)
		path = M + "clinic_grants"
		listed = self.as_(self.admin["A"], "get", path, self.own["A"])
		self.assertEqual(listed.status_code, 200, listed.data)
		names = [g["name"] for g in listed.json["message"]]
		self.assertIn(a, names)
		self.assertNotIn(b, names)
		self.assertNotIn("signature", listed.json["message"][0])
		self.assertEqual(listed.json["message"][0]["requested_by"], self.f.platform)
		self.assertEqual(self.as_(self.f.A.staff, "get", path, self.own["A"]).status_code, 403)


class TestOnlyOnThePlatformSubdomain(SupportAccessCase):
	"""Whoever controls a clinic's own domain's DNS could point it at their own server and collect
	the support person's password, API key or second factor: a grant works only on the platform's
	subdomain for that clinic."""

	def test_a_grant_is_refused_on_the_clinics_own_domain(self):
		self.live_grant("A")
		self.assertEqual(self.login(self.support, self.own["A"]).status_code, 401)
		self.assertEqual(self.support_on(self.own["A"]), 403)
		cookie = self.session(self.support, SUBDOMAIN["A"])
		self.assertEqual(self.whoami(SUBDOMAIN["A"], headers=cookie).status_code, 200)
		self.assertEqual(self.whoami(self.own["A"], headers=cookie).status_code, 403)

	def test_a_grant_cannot_be_approved_for_a_clinic_without_a_platform_subdomain(self):
		# It could not be used, and would start working unasked the day the clinic gets one (when
		# its only domain is withdrawn and every member has just been signed out).
		grant = self.request_grant(self.company["A"])
		with patch("clinic_network.passwords.platform_subdomain", return_value=None):
			self.approve(grant, "A", expect=417)
		self.assertEqual(self.status_of(grant), "Pending")
		self.approve(grant, "A")

	def test_no_grant_works_without_a_platform_domain(self):
		self.live_grant("A")
		with patch("clinic_network.domains.platform_domain", return_value=""):
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)

	def test_a_reset_key_works_only_on_the_platform_subdomain_under_a_grant(self):
		link = frappe.get_doc("User", self.support)._reset_password()
		key = parse_qs(urlsplit(link).query)["key"][0]
		frappe.db.commit()
		self.addCleanup(lambda: (update_password(self.support, PASSWORD), frappe.db.commit()))

		def reset(host):
			body = {"new_password": NEW_PASSWORD, "key": key, "logout_all_sessions": 1}
			return self.request("post", UPDATE_PASSWORD, host, json=body)

		self.assertEqual(reset(SUBDOMAIN["A"]).status_code, 410)  # no grant
		self.live_grant("A")
		self.assertEqual(reset(self.own["A"]).status_code, 410)
		self.assertEqual(reset(SUBDOMAIN["B"]).status_code, 410)
		frappe.db.commit()
		check_password(self.support, PASSWORD)  # unchanged
		self.assertEqual(reset(SUBDOMAIN["A"]).status_code, 200)
		frappe.db.commit()
		check_password(self.support, NEW_PASSWORD)


class TestNoPlatformPowers(SupportAccessCase):
	def test_the_support_role_signs_in_with_a_second_factor(self):
		frappe.db.set_value("Role", "Platform Support", "two_factor_auth", 0)
		support_access.ensure_role()
		self.assertEqual(frappe.db.get_value("Role", "Platform Support", "two_factor_auth"), 1)

	def test_support_users_are_dedicated_accounts(self):
		for i, roles in enumerate([[role] for role in NOT_FOR_SUPPORT] + [[]]):
			with self.subTest(roles=roles):
				user = make_user(
					f"support-{i}@platform.test", [*roles, SUPPORT_ROLE] if roles else ["Physician"]
				)
				frappe.db.commit()
				self.request_grant(self.f.A.company, user=user, expect=403)
		self.request_grant(self.f.A.company, user=self.f.A.staff, expect=403)
		self.request_grant(self.f.A.company, user=self.f.A.client, expect=403)
		self.request_grant(self.f.A.company, user="Administrator", expect=403)
		self.request_grant(self.f.A.company, user=self.f.platform, expect=403)

	def test_a_grant_ends_when_its_user_gains_a_platform_or_admin_role(self):
		self.live_grant("A")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		for role in NOT_FOR_SUPPORT:
			with self.subTest(role=role):
				frappe.get_doc("User", self.support).add_roles(role)
				frappe.db.commit()
				try:
					self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
				finally:
					frappe.get_doc("User", self.support).remove_roles(role)
					frappe.db.commit()
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)

	def test_platform_and_clinic_admin_methods_are_refused_under_a_grant(self):
		self.live_grant("A")
		status = frappe.db.get_value("Clinic Account", self.f.A.company, "status")
		tls = frappe.db.get_value("Clinic Domain", self.own["B"], "tls_status")
		calls = [
			("post", "clinic_network.lifecycle.change_status", {"company": self.f.A.company, "status": "Suspended", "reason": "x", "expected_from": status}),
			("post", "clinic_network.domains.set_tls_status", {"domain": self.own["B"], "status": "Failed"}),
			("post", "clinic_network.provisioning.retry", {"signup": "x"}),
			("post", "clinic_network.provisioning.release", {"signup": "x"}),
			("post", "clinic_network.provisioning.release_held", {}),
			("post", "clinic_network.provisioning.resend_activation", {"signup": "x"}),
			("get", "clinic_network.billing.portal.overview", None),
			("post", "clinic_network.billing.portal.payment_method_url", {}),
			("post", "clinic_network.billing.portal.cancel_subscription", {"acknowledge_export_window": 1}),
			("get", "clinic_network.domains.list_domains", None),
			("get", M[len("/api/method/") :] + "clinic_grants", None),
		]  # fmt: skip
		for method, function, body in calls:
			with self.subTest(function=function):
				kwargs = {"json": body} if body is not None else {}
				response = self.as_(self.support, method, f"/api/method/{function}", SUBDOMAIN["A"], **kwargs)
				self.assertEqual(response.status_code, 403, response.data)
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("Clinic Account", self.f.A.company, "status"), status)
		self.assertEqual(frappe.db.get_value("Clinic Domain", self.own["B"], "tls_status"), tls)

	def test_no_realtime_rooms_under_a_grant(self):
		"""Upstream publishes comment text and email bodies to a record's room; a socket that joined
		during a grant would keep receiving them after it ends."""
		self.live_grant("A")
		path = "/api/method/frappe.realtime.has_permission"
		args = {"doctype": "Patient", "name": self.f.A.patient}
		staff = self.as_(self.f.A.staff, "get", path, SUBDOMAIN["A"], query_string=args)
		self.assertEqual(staff.status_code, 200, staff.data)  # the room check itself works
		support = self.as_(self.support, "get", path, SUBDOMAIN["A"], query_string=args)
		self.assertEqual(support.status_code, 403, support.data)


class TestEndOfGrant(SupportAccessCase):
	def test_a_sign_in_that_outlived_its_grant_ends_at_the_next_approval(self):
		grant = self.live_grant("A")
		cookie = self.session(self.support, SUBDOMAIN["A"])
		# the race: a sign-in made just before the revocation survives its clear-out
		with patch.object(support_access, "_end_sign_ins"):
			self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.live_grant("A")
		self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))

	def test_expired(self):
		grant = self.live_grant("A", hours=1)
		cookie = self.session(self.support, SUBDOMAIN["A"])
		self.assertEqual(self.whoami(SUBDOMAIN["A"], headers=cookie).status_code, 200)
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.assertEqual(self.whoami(SUBDOMAIN["A"], headers=cookie).status_code, 403)
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
			self.assertEqual(self.login(self.support, SUBDOMAIN["A"]).status_code, 401)
		self.assertEqual(self.status_of(grant), "Approved")  # display only: access ended at expires_on
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			support_access.expire_grants()
		self.assertEqual(self.status_of(grant), "Expired")
		# its session and API key ended with it: neither works under a new grant
		self.live_grant("A")
		self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))
		self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))

	def test_a_new_grant_never_revives_an_old_sign_in(self):
		"""The expiry job hasn't run yet: approving the next grant ends the last one's sign-ins."""
		grant = self.live_grant("A", hours=1)
		cookie = self.session(self.support, SUBDOMAIN["A"])
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.approve(self.request_grant(self.f.A.company, hours=1))
			self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))
			self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))
		self.assertEqual(self.status_of(grant), "Approved")  # until the hourly job marks it

	def test_approval_after_the_end_time_is_refused(self):
		grant = self.request_grant(self.f.A.company, hours=1)
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.approve(grant, expect=417)

	def test_revoked_by_the_clinic(self):
		grant = self.live_grant("A")
		cookie = self.session(self.support, SUBDOMAIN["A"])
		self.assertEqual(self.whoami(SUBDOMAIN["A"], headers=cookie).status_code, 200)
		response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(grant), "Revoked")
		self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))
		self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))
		# the session and API key ended with the grant: not valid again under a new one
		self.live_grant("A")
		self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))
		self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))

	def test_revoked_by_the_platform_or_the_support_user(self):
		grant = self.live_grant("A")
		response = self.as_(self.f.platform, "post", M + "revoke", PLATFORM_HOST, json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))

		grant = self.live_grant("A")
		self.new_support_token()  # the platform issues a new key for the new grant
		response = self.as_(self.support, "post", M + "revoke", SUBDOMAIN["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertIn(self.support_on(SUBDOMAIN["A"]), (401, 403))

	def test_others_cannot_revoke(self):
		grant = self.live_grant("A")
		for user, host in ((self.admin["B"], self.own["B"]), (self.f.A.staff, self.own["A"])):
			response = self.as_(user, "post", M + "revoke", host, json={"grant": grant})
			self.assertEqual(response.status_code, 403, (user, response.data))
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)

	def test_denied(self):
		grant = self.request_grant(self.f.A.company)
		response = self.as_(self.admin["A"], "post", M + "deny", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(grant), "Denied")
		self.approve(grant, expect=417)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)


class TestApprovedRoles(SupportAccessCase):
	"""The clinic approves a person with given roles: only clinic working roles are allowed, and the
	roles are recorded on the grant, shown to the approving admin and signed."""

	def tearDown(self):
		self.set_roles(remove=("Nursing User", "Website Manager", "Clinic Auditor"))
		super().tearDown()

	def test_the_clinic_sees_the_roles_it_approves(self):
		self.request_grant(self.f.A.company)
		listed = self.as_(self.admin["A"], "get", M + "clinic_grants", self.own["A"])
		self.assertEqual(listed.status_code, 200, listed.data)
		self.assertEqual(listed.json["message"][0]["roles"], "Physician")

	def test_a_role_gained_during_a_grant_ends_it(self):
		self.live_grant("A")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		self.set_roles("Nursing User")  # an allowed role, but not the one the clinic approved
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		self.set_roles(remove=("Nursing User",))
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)

	def test_roles_changed_before_approval_refuse_it(self):
		grant = self.request_grant(self.f.A.company)
		self.set_roles("Nursing User")
		self.approve(grant, expect=417)
		self.set_roles(remove=("Nursing User",))
		self.approve(grant)

	def test_only_clinic_working_roles(self):
		for role in ("Website Manager", "Clinic Auditor"):
			self.set_roles(role)
			self.request_grant(self.f.A.company, expect=403)
			self.set_roles(remove=(role,))
		self.live_grant("A")
		self.set_roles("Website Manager")  # gained during a grant: site-wide pages, so nothing
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)


class TestSignInsEndInOneTransaction(SupportAccessCase):
	"""Frappe's clear_sessions commits after each session it deletes, which would make half of an
	approval or an end permanent. Here a failure after the sign-ins are ended rolls everything back:
	the grant, its audit step, the sessions and the API key stay as they were."""

	def session_rows(self) -> int:
		frappe.db.commit()  # see what the requests committed
		return frappe.db.count("Sessions", {"user": self.support})

	def signed_in_twice(self):
		self.session(self.support, SUBDOMAIN["A"])
		self.cookie = self.session(self.support, SUBDOMAIN["A"])
		self.assertGreaterEqual(self.session_rows(), 2)

	def test_a_failed_approval_leaves_the_grant_pending_and_the_sessions_alone(self):
		old = self.live_grant("A")
		self.signed_in_twice()
		# the sign-ins outlive their grant (as when the last end failed or raced)
		with patch.object(support_access, "_end_sign_ins"):
			self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": old})
		grant = self.request_grant(self.f.A.company)
		with patch.object(support_access, "_log_step", side_effect=RuntimeError("injected")):
			self.approve(grant, expect=500)
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertGreaterEqual(self.session_rows(), 2)

	def test_a_failed_revocation_leaves_the_grant_its_status_sessions_and_key(self):
		grant = self.live_grant("A")
		self.signed_in_twice()
		database = type(frappe.local.db)  # the request runs on its own connection: patch the class
		real_get_value = database.get_value

		def fail_at_the_key(db, *args, **kwargs):  # right after the sessions are ended
			if args[:3] == ("User", self.support, "api_key"):
				raise RuntimeError("injected")
			return real_get_value(db, *args, **kwargs)

		with patch.object(database, "get_value", fail_at_the_key):
			response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 500, response.data)
		self.assertEqual(self.status_of(grant), "Approved")
		self.assertGreaterEqual(self.session_rows(), 2)
		self.assertTrue(frappe.db.get_value("User", self.support, "api_key"))
		self.assertTrue(self.is_support(self.whoami(SUBDOMAIN["A"], headers=self.cookie)))
		# and when it succeeds, all of it ends together
		response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(grant), "Revoked")
		self.assertEqual(self.session_rows(), 0)
		self.assertFalse(frappe.db.get_value("User", self.support, "api_key"))

	def test_ended_sessions_leave_the_cache_after_the_commit_too(self):
		grant = self.live_grant("A")
		self.signed_in_twice()
		table = frappe.qb.DocType("Sessions")
		stored = frappe.qb.from_(table).select(table.sid).where(table.user == self.support).run(pluck=True)
		response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		for sid_hash in stored:
			self.assertIsNone(frappe.cache.hget("session", sid_hash))

	def test_a_cached_session_with_no_row_is_dropped_too(self):
		"""Frappe's after-response session update can cache a session whose row is gone."""
		frappe.cache.hset("session", "synthetic-orphan-sid", {"user": self.support})
		frappe.cache.hset("session", "synthetic-other-sid", {"user": self.f.A.staff})
		sessions.end_sessions([self.support])
		frappe.db.rollback()
		self.assertIsNone(frappe.cache.hget("session", "synthetic-orphan-sid"))
		self.assertIsNotNone(frappe.cache.hget("session", "synthetic-other-sid"))  # only theirs
		frappe.cache.hdel("session", "synthetic-other-sid")

	def test_a_support_user_who_ends_their_own_grant_keeps_no_session(self):
		"""Frappe updates a session after the response (`Session.update`), once ten minutes have
		passed since the last update: it writes the session to the cache even when its row is gone.
		That write is reproduced here (the test client never runs after-response callbacks); the
		next grant must not revive the session."""
		grant = self.live_grant("A")
		cookie = self.session(self.support, SUBDOMAIN["A"])
		table = frappe.qb.DocType("Sessions")
		frappe.db.commit()
		(sid_hash,) = (
			frappe.qb.from_(table).select(table.sid).where(table.user == self.support).run(pluck=True)
		)
		cached = frappe.cache.hget("session", sid_hash)
		self.assertTrue(cached)
		ended = self.request("post", M + "revoke", SUBDOMAIN["A"], headers=cookie, json={"grant": grant})
		self.assertEqual(ended.status_code, 200, ended.data)
		frappe.cache.hset("session", sid_hash, cached)  # the after-response update, once its row is gone
		self.live_grant("A")
		self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=cookie)))
		frappe.cache.hdel("session", sid_hash)

	def test_a_cache_outage_doesnt_stop_a_revocation(self):
		"""The rows are what end the sessions; a scan of the cache that fails is logged, not raised,
		and the sessions already known by their rows still leave the cache: Frappe trusts the cache
		first, so a cached copy would keep the session alive into the next grant."""
		import redis

		grant = self.live_grant("A")
		self.signed_in_twice()
		table = frappe.qb.DocType("Sessions")
		stored = frappe.qb.from_(table).select(table.sid).where(table.user == self.support).run(pluck=True)
		cache_class = type(frappe.cache)
		down = redis.exceptions.ConnectionError("synthetic outage")
		with patch.object(cache_class, "hscan_iter", side_effect=down):  # every scan fails, the next too
			response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
			self.assertEqual(response.status_code, 200, response.data)
			self.assertEqual(self.status_of(grant), "Revoked")
			self.assertEqual(self.session_rows(), 0)
			for sid_hash in stored:
				self.assertIsNone(frappe.cache.hget("session", sid_hash))
			self.live_grant("A")
			self.assertFalse(self.is_support(self.whoami(SUBDOMAIN["A"], headers=self.cookie)))
		ended = [r.reason for r in TestAudit.rows(self, grant, prefix="Support access ended")]
		self.assertEqual(len(ended), 1, ended)

	def test_the_requests_own_ended_session_is_not_written_back(self):
		with set_user(self.support), patch("frappe.auth.clear_cookies"):
			frappe.local.session_obj = sentinel = object()
			try:
				sessions.end_sessions([self.support])
				self.assertIsNone(frappe.local.session_obj)
				frappe.local.session_obj = sentinel
				sessions.end_sessions([self.f.A.staff])  # someone else's: this request's is kept
				self.assertIs(frappe.local.session_obj, sentinel)
			finally:
				frappe.local.session_obj = None
				frappe.db.rollback()

	def test_the_cache_is_dropped_again_after_the_commit(self):
		"""A request between the delete and the commit may write a session back to the cache."""
		self.live_grant("A")
		self.signed_in_twice()
		table = frappe.qb.DocType("Sessions")
		stored = frappe.qb.from_(table).select(table.sid).where(table.user == self.support).run(pluck=True)
		with patch.object(frappe.db, "after_commit") as after_commit:
			sessions.end_sessions([self.support])
		frappe.db.rollback()
		callbacks = [c.args[0] for c in after_commit.add.call_args_list]
		drop_cached = next(fn for fn in callbacks if fn.__name__ == "drop_cached")  # others: Activity Log
		frappe.cache.hset("session", stored[0], {"user": self.support})  # written back by a racing request
		drop_cached()
		self.assertIsNone(frappe.cache.hget("session", stored[0]))


class TestForgedApproval(SupportAccessCase):
	def test_roles_edited_in_the_database_give_nothing(self):
		grant = self.live_grant("A")
		try:
			frappe.db.set_value(GRANT, grant, "roles", "Nursing User\nPhysician")
			self.set_roles("Nursing User")
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)  # the signature covers the roles
		finally:
			self.set_roles(remove=("Nursing User",))

	def test_saving_approval_fields_through_the_api(self):
		grant = self.request_grant(self.f.A.company)
		forged = {"status": "Approved", "approved_by": self.admin["A"], "approved_on": str(now_datetime())}
		for user in (self.f.platform, self.support):
			response = self.as_(user, "put", f"/api/resource/{GRANT}/{grant}", PLATFORM_HOST, json=forged)
			self.assertIn(response.status_code, (403, 417), response.data)
		created = self.as_(
			self.f.platform,
			"post",
			f"/api/resource/{GRANT}",
			PLATFORM_HOST,
			json={
				"company": self.f.A.company,
				"platform_user": self.support,
				"reason": "x",
				"expires_on": str(add_to_date(now_datetime(), hours=1)),
				**forged,
			},
		)
		self.assertIn(created.status_code, (403, 417), created.data)
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)

	def test_a_non_admin_or_the_support_user_cannot_approve(self):
		grant = self.request_grant(self.f.A.company)
		self.approve(grant, user=self.f.A.staff, expect=403)
		self.approve(grant, host=SUBDOMAIN["A"], user=self.support, expect=403)
		self.approve(grant, host=PLATFORM_HOST, user=self.f.platform, expect=403)
		self.assertEqual(self.status_of(grant), "Pending")

	def test_a_grant_changed_in_the_database_gives_nothing(self):
		grant = self.request_grant(self.f.A.company)
		frappe.db.set_value(
			GRANT,
			grant,
			{"status": "Approved", "approved_by": self.admin["A"], "approved_on": now_datetime()},
		)
		frappe.db.commit()
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		frappe.db.delete(GRANT)
		frappe.db.commit()

		grant = self.live_grant("A", hours=1)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		frappe.db.set_value(GRANT, grant, "expires_on", add_to_date(now_datetime(), days=30))
		frappe.db.commit()
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)

	def test_a_revoked_grant_set_back_in_the_database_gives_nothing(self):
		"""The revocation is in the clinic's sealed audit log, which a database edit can't undo
		unnoticed."""
		grant = self.live_grant("A")
		response = self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		frappe.db.commit()
		frappe.db.set_value(GRANT, grant, {"status": "Approved", "ended_by": None, "ended_on": None})
		self.new_support_token()  # the revocation removed the key; a valid one must still get nothing
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)

	def test_the_approver_must_still_be_a_clinic_admin(self):
		self.live_grant("A")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		frappe.get_doc("User", self.admin["A"]).remove_roles("Clinic Admin")
		frappe.db.commit()
		try:
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		finally:
			frappe.get_doc("User", self.admin["A"]).add_roles("Clinic Admin")
			frappe.db.commit()

	def test_grants_cannot_be_deleted(self):
		grant = self.request_grant(self.f.A.company)
		response = self.as_(self.f.platform, "delete", f"/api/resource/{GRANT}/{grant}", PLATFORM_HOST)
		self.assertEqual(response.status_code, 403, response.data)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(GRANT, grant)


class TestWhatAGrantNeverGives(SupportAccessCase):
	def test_no_platform_records_on_the_clinic_address(self):
		self.live_grant("A")
		account = self.as_(
			self.support, "get", f"/api/resource/Clinic Account/{self.f.A.company}", SUBDOMAIN["A"]
		)
		self.assertEqual(account.status_code, 403, account.data)
		for doctype in ("Clinic Account", "Clinic Domain", GRANT):
			listed = self.as_(self.support, "get", f"/api/resource/{doctype}", SUBDOMAIN["A"])
			self.assertFalse(listed.status_code == 200 and listed.json["data"], (doctype, listed.data))
		value = self.as_(
			self.support,
			"get",
			"/api/method/frappe.client.get_value",
			SUBDOMAIN["A"],
			query_string={
				"doctype": "Clinic Account",
				"filters": self.f.A.company,
				"fieldname": "wrapped_data_key",
			},
		)
		self.assertFalse(value.status_code == 200 and value.json.get("message"), value.data)

	def test_never_two_clinics_at_once(self):
		self.live_grant("A")
		grant_b = self.request_grant(self.f.B.company)
		self.approve(grant_b, "B", expect=417)
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		# two live grants made anyway (bypassing approve's check): neither gives access
		with patch.object(support_access, "_other_live_grants", return_value=[]):
			self.approve(grant_b, "B")
		self.assertEqual(self.status_of(grant_b), "Approved")
		self.assertEqual(self.support_on(SUBDOMAIN["A"]), 403)
		self.assertEqual(self.support_on(SUBDOMAIN["B"]), 403)

	def test_request_limits(self):
		self.request_grant(self.f.A.company, hours=-1, expect=417)
		self.request_grant(self.f.A.company, hours=support_access.MAX_HOURS + 1, expect=417)
		self.request_grant(self.f.A.company)
		self.request_grant(self.f.A.company, expect=417)  # one pending request per clinic and person
		# only the platform requests: a clinic admin can't, even for their own clinic
		response = self.as_(
			self.admin["A"],
			"post",
			M + "request_grant",
			self.own["A"],
			json={
				"company": self.f.A.company,
				"platform_user": self.support,
				"reason": "x",
				"expires_on": str(add_to_date(now_datetime(), hours=1)),
			},
		)
		self.assertEqual(response.status_code, 403, response.data)

	def test_a_suspended_clinic_stays_readable(self):
		put_in(self.s.company, "Active")  # whatever an earlier module left it in
		frappe.db.commit()
		self.live_grant("S")
		put_in(self.s.company, "Suspended")
		frappe.db.commit()
		try:
			read = self.as_(self.support, "get", f"/api/resource/Patient/{self.s.patient}", SUBDOMAIN["S"])
			self.assertEqual(read.status_code, 200, read.data)
			new_patient = {"first_name": "Synthetic New", "sex": "Female"}
			write = self.as_(self.support, "post", "/api/resource/Patient", SUBDOMAIN["S"], json=new_patient)
			self.assertEqual(write.status_code, 403, write.data)
		finally:
			put_in(self.s.company, "Active")
			frappe.db.commit()

	def test_a_clinic_that_cannot_sign_in_gives_nothing(self):
		"""Suspension's sign-in check counts membership only; the grant itself checks the lifecycle."""
		self.live_grant("S")
		put_in(self.s.company, "Archived")
		frappe.db.commit()
		try:
			self.assertEqual(self.login(self.support, SUBDOMAIN["S"]).status_code, 401)
			self.assertEqual(self.support_on(SUBDOMAIN["S"]), 403)
		finally:
			put_in(self.s.company, "Active")
			frappe.db.commit()


def write_without_checks(patient: str):
	"""Test-only route (whitelisted by TestReadOnly while it runs, and refused outside tests): a write
	that skips every permission check and commits, as some upstream methods do. Only the database can
	stop it."""
	if not frappe.flags.in_test:
		frappe.throw(_("Not available."), frappe.PermissionError)
	frappe.db.set_value("Patient", patient, "first_name", "Written without checks")
	frappe.db.commit()


# A write under a grant: 403 from the permission check, or 503 ("This runs in a read-only
# transaction") when the database refuses it first (a save locks its row before checking).
REFUSED_WRITE = (403, 503)


class TestReadOnly(SupportAccessCase):
	"""A grant is read-only (decided by the user, 2026-11-29): the support user reads the clinic's
	records and nothing else. No create, change or delete (the permission check refuses them, and
	the database refuses any write that skips it); no print, export or email."""

	def setUp(self):
		super().setUp()
		self.enterContext(whitelisted_for_test(write_without_checks))
		self.grant = self.live_grant("A")
		self.patient = self.f.A.patient
		self.first_name = frappe.db.get_value("Patient", self.patient, "first_name")
		self.addCleanup(self.restore)

	def restore(self):
		"""Other modules find the fixture patient by its first name: put it back whatever happened."""
		frappe.db.set_value("Patient", self.patient, "first_name", self.first_name)
		frappe.db.commit()

	def unchanged(self):
		frappe.db.commit()  # see what the requests committed
		self.assertEqual(frappe.db.get_value("Patient", self.patient, "first_name"), self.first_name)

	def test_reads_work(self):
		read = self.as_(self.support, "get", f"/api/resource/Patient/{self.patient}", SUBDOMAIN["A"])
		self.assertEqual(read.status_code, 200, read.data)
		# the desk reads by POST: allowed, and still writes nothing
		args = {"doctype": "Patient", "name": self.patient}
		desk = self.as_(self.support, "post", "/api/method/frappe.client.get", SUBDOMAIN["A"], json=args)
		self.assertEqual(desk.status_code, 200, desk.data)

	def test_no_create_change_or_delete(self):
		host, doc = SUBDOMAIN["A"], f"/api/resource/Patient/{self.patient}"
		patients = frappe.db.count("Patient")
		new_patient = {"first_name": "Synthetic By Support", "sex": "Female"}
		created = self.as_(self.support, "post", "/api/resource/Patient", host, json=new_patient)
		self.assertIn(created.status_code, REFUSED_WRITE, created.data)
		changed = self.as_(self.support, "put", doc, host, json={"first_name": "Changed by support"})
		self.assertIn(changed.status_code, REFUSED_WRITE, changed.data)
		value = self.as_(
			self.support,
			"post",
			"/api/method/frappe.client.set_value",
			host,
			json={"doctype": "Patient", "name": self.patient, "fieldname": "first_name", "value": "X"},
		)
		self.assertIn(value.status_code, REFUSED_WRITE, value.data)
		deleted = self.as_(self.support, "delete", doc, host)
		self.assertIn(deleted.status_code, REFUSED_WRITE, deleted.data)
		self.unchanged()
		self.assertTrue(frappe.db.exists("Patient", self.patient))
		self.assertEqual(frappe.db.count("Patient"), patients)

	def test_the_database_refuses_writes_that_skip_permission_checks(self):
		path = "/api/method/clinic_network.tests.test_support_access.write_without_checks"
		for method in ("post", "get"):
			response = self.as_(self.support, method, path, SUBDOMAIN["A"], json={"patient": self.patient})
			self.assertNotEqual(response.status_code, 200, response.data)
			self.unchanged()
		# the same route, next, for the clinic's own staff writes: the test above isn't empty, and the
		# read-only state ended with the support user's request
		staff = self.as_(self.f.A.staff, "post", path, self.own["A"], json={"patient": self.patient})
		self.assertEqual(staff.status_code, 200, staff.data)
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("Patient", self.patient, "first_name"), "Written without checks")

	def test_the_permission_check_alone_leaves_only_reading(self):
		doc = frappe.get_doc("Patient", self.patient)
		frappe.local.support_access_read_only = (self.support, None)
		try:
			for ptype in ("read", "select", "report", None):
				self.assertTrue(support_access.has_permission(doc, ptype, self.support), ptype)
			others = ("write", "create", "delete", "submit", "cancel", "amend", "share", "email", "print")
			for ptype in (*others, "export", "import"):
				self.assertFalse(support_access.has_permission(doc, ptype, self.support), ptype)
			self.assertTrue(support_access.has_permission(doc, "write", self.f.A.staff))  # only them
		finally:
			frappe.local.support_access_read_only = None

	def test_document_methods_and_zips_are_checked_too(self):
		name = self.patient
		for method, path, args in (
			("get", "/api/method/run_doc_method", {"dt": "Patient", "dn": name, "method": "make_pdf"}),
			("post", f"/api/v2/document/Patient/{name}/method/download_record", {}),
			("post", f"/api/resource/Patient/{name}", {"run_method": "print_record"}),
			("post", "/api/method/frappe.core.api.file.zip_files", {"files": "[]"}),
			(
				"get",
				"/api/method/frappe.handler.runserverobj",
				{"dt": "Patient", "dn": name, "method": "make_pdf"},
			),
			# a name with "/" in it, and the method Frappe will run, not a path segment
			("post", "/api/v2/document/Patient/A/B/method/download_record/", {}),
			(
				"get",
				"/api/v2/method/Data Import/download_template",
				{
					"doctype": "Patient",
					"export_records": "all",
					"file_type": "CSV",
					"export_fields": '{"Patient": ["name", "first_name"]}',
				},
			),
		):
			with self.subTest(path=path):
				kwargs = {"query_string": args} if method == "get" else {"json": args}
				response = self.as_(self.support, method, path, SUBDOMAIN["A"], **kwargs)
				self.assertEqual(response.status_code, 403, (path, response.data))
				self.assertIn(b"Printing and exporting", response.data, path)

	def test_no_print_export_or_email(self):
		host, name = SUBDOMAIN["A"], self.patient
		with self.audit_queue(self.grant) as queued:
			for path, args in (
				("/printview", {"doctype": "Patient", "name": name}),
				("/printpreview", {"doctype": "Patient", "name": name}),
				("/api/method/frappe.utils.print_format.download_pdf", {"doctype": "Patient", "name": name}),
				("/api/method/frappe.www.printview.get_html_and_style", {"doc": "Patient", "name": name}),
				(
					"/api/method/frappe.desk.reportview.export_query",
					{"doctype": "Patient", "file_format_type": "CSV", "fields": '["name"]'},
				),
				(
					"/api/method/frappe.core.doctype.data_export.exporter.export_data",
					{"doctype": "Patient", "select_columns": "{}", "with_data": 1, "file_type": "CSV"},
				),
			):
				response = self.as_(self.support, "get", path, host, query_string=args)
				self.assertEqual(response.status_code, 403, (path, response.status_code))
			email = self.as_(
				self.support,
				"post",
				"/api/method/frappe.core.doctype.communication.email.make",
				host,
				json={
					"doctype": "Patient",
					"name": name,
					"recipients": "someone@example.test",
					"subject": "Synthetic",
					"content": "Synthetic",
					"send_email": 0,
				},
			)
			self.assertEqual(email.status_code, 403, email.data)
		self.assertEqual(len(queued), 7, queued)  # each attempt is in the clinic's audit trail
		frappe.db.commit()
		self.assertFalse(
			frappe.db.exists(
				"Communication", {"reference_name": name, "subject": "Synthetic", "owner": self.support}
			)
		)

	def test_the_support_user_still_signs_in_and_ends_their_grant(self):
		cookie = self.session(self.support, SUBDOMAIN["A"])  # the sign-in writes the session
		self.assertEqual(self.whoami(SUBDOMAIN["A"], headers=cookie).status_code, 200)
		response = self.as_(self.support, "post", M + "revoke", SUBDOMAIN["A"], json={"grant": self.grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(self.grant), "Revoked")


class TestAudit(SupportAccessCase):
	def rows(self, grant, prefix="Support access: ") -> list:
		frappe.db.commit()  # end this connection's snapshot: the rows were committed by the request
		return frappe.get_all(
			"Clinic Audit Log",
			filters={"reference_doctype": GRANT, "reference_name": grant, "reason": ["like", prefix + "%"]},
			fields=["company", "user", "action", "reason", "patient"],
			order_by="creation asc",
		)

	def test_every_request_under_a_grant_is_logged_for_the_clinic(self):
		grant = self.live_grant("A")
		with self.audit_queue(grant) as queued:
			self.assertEqual(self.login(self.support, SUBDOMAIN["A"]).status_code, 200)
			self.support_on(SUBDOMAIN["A"])
			self.as_(self.support, "get", f"/api/resource/Patient/{self.f.A.patient}", SUBDOMAIN["A"])
			refused = self.as_(
				self.support, "get", f"/api/resource/Patient/{self.f.B.patient}", SUBDOMAIN["A"]
			)
			self.assertEqual(refused.status_code, 403)
			self.assertEqual(len(queued), 4, queued)
			# nothing for requests on other addresses
			for host in (PLATFORM_HOST, SUBDOMAIN["B"], self.own["A"]):
				self.support_on(host)
		self.assertEqual(len(queued), 4, queued)
		for entry in queued:
			self.assertEqual((entry["company"], entry["user"]), (self.f.A.company, self.support))
			self.assertEqual((entry["action"], entry["reference_doctype"]), ("cross_clinic", GRANT))
		reasons = [e["reason"] for e in queued]
		self.assertEqual(reasons[0], "Support access: POST /api/method/login args=usr")
		self.assertIn(f"Support access: GET /api/resource/Patient/{self.f.B.patient}", reasons[3])

	def test_a_refused_file_request_is_logged_too(self):
		"""The file guard's auth hook runs before this one (hook parts merge alphabetically); its
		refusal used to end the request unlogged (post-merge review of PR #48, L1)."""
		grant = self.live_grant("A")
		path = f"/private/files/no-such-file-{frappe.generate_hash(length=8)}.txt"
		with self.audit_queue(grant) as queued:
			refused = self.as_(self.support, "get", path, SUBDOMAIN["A"])
		self.assertEqual(refused.status_code, 403)
		self.assertEqual([e["reason"] for e in queued], [f"Support access: GET {path}"])

	def test_rows_name_the_records_a_request_touches(self):
		grant = self.live_grant("A")
		getdoc = "/api/method/frappe.desk.form.load.getdoc"
		detail = "/api/method/healthcare.healthcare.doctype.patient.patient.get_patient_detail"
		with self.audit_queue(grant) as queued:
			args = {"doctype": "Patient", "name": self.f.A.patient}
			self.as_(self.support, "get", getdoc, SUBDOMAIN["A"], query_string=args)
			self.as_(self.support, "get", f"/api/resource/Patient/{self.f.A.patient}", SUBDOMAIN["A"])
			refused = self.as_(
				self.support, "get", detail, SUBDOMAIN["A"], query_string={"patient": self.f.B.patient}
			)
			self.assertEqual(refused.status_code, 403)
		self.assertEqual(len(queued), 3, queued)
		self.assertIn(f"Patient/{self.f.A.patient}", queued[0]["reason"])
		self.assertEqual(queued[0]["patient"], self.f.A.patient)
		self.assertEqual(queued[1]["patient"], self.f.A.patient)
		# another clinic's record: the attempt is logged, its name isn't (it isn't this clinic's data)
		self.assertIn("Patient/(another clinic)", queued[2]["reason"])
		self.assertNotIn(self.f.B.patient, queued[2]["reason"])
		self.assertIsNone(queued[2]["patient"])

	def test_rows_name_what_a_list_call_read_without_its_values(self):
		grant = self.live_grant("A")
		args = {
			"doctype": "Patient",
			"fields": '["name", "sex"]',
			"filters": '{"patient_name": "Synthetic Secret"}',
		}
		with self.audit_queue(grant) as queued:
			path = "/api/method/frappe.client.get_list"
			self.as_(self.support, "get", path, SUBDOMAIN["A"], query_string=args)
		reason = queued[0]["reason"]
		self.assertIn(" doctype=Patient", reason)
		self.assertIn(" args=doctype,fields,filters", reason)
		for value in ("Synthetic Secret", "sex", "patient_name"):
			self.assertNotIn(value, reason)

	def test_rows_are_written_to_the_clinics_audit_log(self):
		grant = self.live_grant("A")
		self.assertEqual(self.rows(grant), [])
		# a POST: in tests the queue runs inside the request, and Frappe commits only unsafe methods
		path = "/api/method/frappe.auth.get_logged_user"
		self.assertEqual(self.as_(self.support, "post", path, SUBDOMAIN["A"]).status_code, 200)
		rows = self.rows(grant)
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0].company, self.f.A.company)
		self.assertEqual(rows[0].reason, f"Support access: POST {path}")

	def test_each_step_of_a_grant_is_logged_for_the_clinic(self):
		grant = self.live_grant("A")
		self.as_(self.admin["A"], "post", M + "revoke", self.own["A"], json={"grant": grant})
		rows = self.rows(grant, prefix="Support access ")
		self.assertEqual(
			[(r.user, r.reason.split(":", 1)[0]) for r in rows],
			[
				(self.f.platform, "Support access requested"),
				(self.admin["A"], "Support access approved"),
				(self.admin["A"], "Support access ended"),
			],
		)
		self.assertIn("Synthetic ticket", rows[0].reason)
		self.assertIn("Revoked", rows[2].reason)
		self.assertEqual({r.company for r in rows}, {self.f.A.company})

	def test_an_overdue_grant_at_another_clinic_stays_out_of_this_approval(self):
		"""Approving at A while a grant at B has run out (the hourly job not run yet): A's admin
		writes nothing to B's log; the job expires B's grant as the system and leaves A's grant its
		sign-ins."""
		old = self.live_grant("B", hours=1)
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.approve(self.request_grant(self.f.A.company, hours=1))
			self.new_support_token()  # the approval ended the old grant's key
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
			support_access.expire_grants()
			frappe.db.commit()  # the job commits
			self.assertEqual(self.support_on(SUBDOMAIN["A"]), 200)
		self.assertEqual(self.status_of(old), "Expired")
		ended = self.rows(old, prefix="Support access ended")
		self.assertEqual([(r.company, r.user) for r in ended], [(self.f.B.company, "Administrator")])
		logged = frappe.get_all("Clinic Audit Log", filters={"company": self.f.B.company}, pluck="user")
		self.assertNotIn(self.admin["A"], logged)

	def test_the_clinic_admin_reads_the_activity_of_its_grants(self):
		grant = self.live_grant("A")
		self.as_(self.support, "post", "/api/method/frappe.auth.get_logged_user", SUBDOMAIN["A"])
		path = M + "grant_activity"
		activity = self.as_(self.admin["A"], "get", path, self.own["A"], query_string={"grant": grant})
		self.assertEqual(activity.status_code, 200, activity.data)
		reasons = [row["reason"] for row in activity.json["message"]]
		self.assertIn("Support access: POST /api/method/frappe.auth.get_logged_user", reasons)
		self.assertTrue(any(r.startswith("Support access approved") for r in reasons), reasons)
		self.assertEqual(
			{row["user"] for row in activity.json["message"]} - {self.support},
			{self.f.platform, self.admin["A"]},
		)
		# another clinic's admin, a member who isn't an admin, the support user: refused
		for user, host in (
			(self.admin["B"], self.own["B"]),
			(self.f.A.staff, self.own["A"]),
			(self.support, SUBDOMAIN["A"]),
		):
			response = self.as_(user, "get", path, host, query_string={"grant": grant})
			self.assertEqual(response.status_code, 403, (user, response.data))

	def test_the_clinic_sees_its_rows_and_no_other_clinic_does(self):
		grant = self.live_grant("A")
		self.as_(self.support, "post", "/api/method/frappe.auth.get_logged_user", SUBDOMAIN["A"])
		filters = {"reference_doctype": GRANT, "reference_name": grant}
		with set_user(self.auditor["A"]):
			self.assertTrue(frappe.get_list("Clinic Audit Log", filters=filters))
		with set_user(self.auditor["B"]):
			self.assertEqual(frappe.get_list("Clinic Audit Log", filters=filters), [])

	def test_rows_are_queued_outside_the_request_transaction(self):
		with patch("frappe.enqueue") as enqueue:
			support_access._queue_audit("GRANT-X", self.f.A.company, self.support, "Support access: test")
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(enqueue.call_args.args[0], "clinic_network.audit.write_entries")
		self.assertFalse(kwargs.get("enqueue_after_commit"))

	def test_the_queued_row_is_written_by_a_job_running_as_the_support_user(self):
		"""The worker runs the job as the user who queued it, outside any request (no grant)."""
		grant = self.live_grant("A")
		entry = {
			"company": self.f.A.company,
			"user": self.support,
			"action": "cross_clinic",
			"reference_doctype": GRANT,
			"reference_name": grant,
			"reason": "Support access: GET /job-test",
			"timestamp": now_datetime(),
		}
		with set_user(self.support):
			self.assertEqual(tenancy.access(self.support)[0], tenancy.NOBODY)
			audit.write_entries([entry])
		self.assertEqual([r.reason for r in self.rows(grant)], ["Support access: GET /job-test"])

	def test_a_row_names_at_most_fifty_records(self):
		pairs = [("Patient", f"Synthetic {i}") for i in range(60)]
		with patch.object(tenancy, "named_records", return_value=pairs):
			shown, _patient = support_access._records(self.f.A.company, {}, "/api/method/x")
		self.assertEqual(len(shown), support_access.MAX_LOGGED_RECORDS + 1)
		self.assertEqual(shown[-1], "(and 10 more)")
