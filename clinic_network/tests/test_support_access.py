"""Support access grants (spec 3.5, 5.1, 7; specs/008-support-access). Real requests with Host headers.

The card's cases: no grant, pending, approved, expired, revoked, wrong clinic, forged approval; plus
what a grant may never give (System Manager, platform records, two clinics), the audit trail and
the lifecycle limits. Each test commits (the test client runs on its own connection) and starts
from no grants.
"""

from unittest.mock import patch

import frappe
from frappe.core.doctype.user.user import generate_keys
from frappe.tests.classes.context_managers import freeze_time, set_user
from frappe.tests.test_api import FrappeAPITestCase, make_request
from frappe.utils import add_to_date, get_test_client, now_datetime
from frappe.utils.password import update_password

from clinic_network import support_access, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.suspension_harness import make_clinic_s, put_in

PASSWORD = "Synthetic-Pass-4-Tests!"
PLATFORM_HOST = "platform.test"
SUPPORT = "support@platform.test"
# The support person's own roles: what they can do inside a clinic under a grant (FR-007).
SUPPORT_ROLES = ["Platform Admin", "Physician"]
GRANT = support_access.GRANT
M = "/api/method/clinic_network.support_access."


def _ensure_role(role: str):
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()


class SupportAccessCase(FrappeAPITestCase):
	TEST_CLIENT = get_test_client(use_cookies=False)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.s = make_clinic_s()
		_ensure_role(support_access.CLINIC_ADMIN)
		cls.admin = {}
		for key, company in (("A", cls.f.A.company), ("B", cls.f.B.company), ("S", cls.s.company)):
			admin = make_user(f"admin-{key.lower()}@clinic-{key.lower()}.test", [support_access.CLINIC_ADMIN])
			grant_clinic(admin, company)
			cls.admin[key] = admin
		cls.auditor = {}
		for key, company in (("A", cls.f.A.company), ("B", cls.f.B.company)):
			auditor = make_user(f"auditor-{key.lower()}@clinic-{key.lower()}.test", ["Clinic Auditor"])
			grant_clinic(auditor, company)
			cls.auditor[key] = auditor
		cls.support = make_user(SUPPORT, SUPPORT_ROLES)
		cls.tokens = {}
		for user in (
			cls.support,
			cls.f.platform,
			cls.f.A.staff,
			*cls.admin.values(),
		):
			update_password(user, PASSWORD)
			secret = generate_keys(user)["api_secret"]
			cls.tokens[user] = f"token {frappe.db.get_value('User', user, 'api_key')}:{secret}"
		tenancy.clear_membership_cache()
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.db.delete(GRANT)
		frappe.db.commit()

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
		host = host or {"A": self.f.A.domain, "B": self.f.B.domain, "S": self.s.domain}[key]
		response = self.as_(user or self.admin[key], "post", M + "approve", host, json={"grant": grant})
		self.assertEqual(response.status_code, expect, response.data)
		return response

	def live_grant(self, key="A", hours=2) -> str:
		company = {"A": self.f.A.company, "B": self.f.B.company, "S": self.s.company}[key]
		grant = self.request_grant(company, hours=hours)
		self.approve(grant, key)
		return grant

	def status_of(self, grant) -> str:
		frappe.db.commit()  # see what the requests committed since this connection last read
		return frappe.db.get_value(GRANT, grant, "status")


class TestNoStandingAccess(SupportAccessCase):
	def test_no_grant(self):
		self.assertEqual(self.login(self.support, self.f.A.domain).status_code, 401)
		self.assertEqual(self.support_on(self.f.A.domain), 403)
		self.assertEqual(self.support_on(PLATFORM_HOST), 200)

	def test_pending_grant(self):
		grant = self.request_grant(self.f.A.company)
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertEqual(self.login(self.support, self.f.A.domain).status_code, 401)
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_a_grant_does_not_apply_outside_the_support_users_own_requests(self):
		self.live_grant("A")
		self.assertEqual(tenancy.access(self.support)[0], tenancy.PLATFORM)  # no request: a job, console
		with set_user(self.f.A.staff):
			self.assertEqual(tenancy.access(self.support)[0], tenancy.PLATFORM)


class TestApprovedGrant(SupportAccessCase):
	def test_approved_grant_opens_that_clinic_and_only_its_records(self):
		grant = self.live_grant("A")
		self.assertEqual(self.status_of(grant), "Approved")
		self.assertEqual(self.login(self.support, self.f.A.domain).status_code, 200)
		self.assertEqual(self.support_on(self.f.A.domain), 200)

		listed = self.as_(
			self.support,
			"get",
			"/api/resource/Patient",
			self.f.A.domain,
			query_string={"limit_page_length": 0},
		)
		self.assertEqual(listed.status_code, 200, listed.data)
		names = {row["name"] for row in listed.json["data"]}
		self.assertIn(self.f.A.patient, names)
		self.assertNotIn(self.f.B.patient, names)
		own = self.as_(self.support, "get", f"/api/resource/Patient/{self.f.A.patient}", self.f.A.domain)
		self.assertEqual(own.status_code, 200)
		other = self.as_(self.support, "get", f"/api/resource/Patient/{self.f.B.patient}", self.f.A.domain)
		self.assertEqual(other.status_code, 403)

	def test_platform_address_keeps_platform_access_and_no_clinic_data(self):
		self.live_grant("A")
		self.assertEqual(self.login(self.support, PLATFORM_HOST).status_code, 200)
		self.assertEqual(self.support_on(PLATFORM_HOST), 200)
		listed = self.as_(self.support, "get", "/api/resource/Patient", PLATFORM_HOST)
		self.assertFalse(listed.status_code == 200 and listed.json["data"], listed.data)

	def test_wrong_clinic(self):
		self.live_grant("A")
		self.assertEqual(self.login(self.support, self.f.B.domain).status_code, 401)
		self.assertEqual(self.support_on(self.f.B.domain), 403)
		# naming another clinic's record on the granted clinic's address (Wave 1's argument guard)
		path = "/api/method/healthcare.healthcare.doctype.patient.patient.get_patient_detail"
		response = self.as_(
			self.support, "get", path, self.f.A.domain, query_string={"patient": self.f.B.patient}
		)
		self.assertEqual(response.status_code, 403)

	def test_another_clinics_admin_cannot_approve(self):
		grant = self.request_grant(self.f.A.company)
		self.approve(grant, "B", expect=403)  # B's admin, on B's address
		self.approve(grant, "A", host=self.f.B.domain, user=self.admin["B"], expect=403)
		self.approve("SAG-99999", "A", expect=403)  # a missing grant looks like another clinic's
		self.assertEqual(self.status_of(grant), "Pending")
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_a_clinic_admin_lists_only_its_own_grants(self):
		a = self.request_grant(self.f.A.company)
		b = self.request_grant(self.f.B.company)
		path = M + "clinic_grants"
		listed = self.as_(self.admin["A"], "get", path, self.f.A.domain)
		self.assertEqual(listed.status_code, 200, listed.data)
		names = [g["name"] for g in listed.json["message"]]
		self.assertIn(a, names)
		self.assertNotIn(b, names)
		self.assertNotIn("signature", listed.json["message"][0])
		self.assertEqual(self.as_(self.f.A.staff, "get", path, self.f.A.domain).status_code, 403)


class TestEndOfGrant(SupportAccessCase):
	def test_expired(self):
		grant = self.live_grant("A", hours=1)
		cookie = self.session(self.support, self.f.A.domain)
		self.assertEqual(self.whoami(self.f.A.domain, headers=cookie).status_code, 200)
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.assertEqual(self.whoami(self.f.A.domain, headers=cookie).status_code, 403)
			self.assertEqual(self.support_on(self.f.A.domain), 403)
			self.assertEqual(self.login(self.support, self.f.A.domain).status_code, 401)
			self.approve(self.request_grant(self.f.A.company, hours=1), expect=200)  # a new one can be had
		self.assertEqual(self.status_of(grant), "Approved")
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			support_access.expire_grants()
		self.assertEqual(self.status_of(grant), "Expired")

	def test_approval_after_the_end_time_is_refused(self):
		grant = self.request_grant(self.f.A.company, hours=1)
		with freeze_time(add_to_date(now_datetime(), hours=2)):
			self.approve(grant, expect=417)

	def test_revoked_by_the_clinic(self):
		grant = self.live_grant("A")
		cookie = self.session(self.support, self.f.A.domain)
		self.assertEqual(self.whoami(self.f.A.domain, headers=cookie).status_code, 200)
		response = self.as_(self.admin["A"], "post", M + "revoke", self.f.A.domain, json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(grant), "Revoked")
		self.assertEqual(self.whoami(self.f.A.domain, headers=cookie).status_code, 403)
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_revoked_by_the_platform_or_the_support_user(self):
		grant = self.live_grant("A")
		response = self.as_(self.f.platform, "post", M + "revoke", PLATFORM_HOST, json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.support_on(self.f.A.domain), 403)

		grant = self.live_grant("A")
		response = self.as_(self.support, "post", M + "revoke", self.f.A.domain, json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_others_cannot_revoke(self):
		grant = self.live_grant("A")
		for user, host in ((self.admin["B"], self.f.B.domain), (self.f.A.staff, self.f.A.domain)):
			response = self.as_(user, "post", M + "revoke", host, json={"grant": grant})
			self.assertEqual(response.status_code, 403, (user, response.data))
		self.assertEqual(self.support_on(self.f.A.domain), 200)

	def test_denied(self):
		grant = self.request_grant(self.f.A.company)
		response = self.as_(self.admin["A"], "post", M + "deny", self.f.A.domain, json={"grant": grant})
		self.assertEqual(response.status_code, 200, response.data)
		self.assertEqual(self.status_of(grant), "Denied")
		self.approve(grant, expect=417)
		self.assertEqual(self.support_on(self.f.A.domain), 403)


class TestForgedApproval(SupportAccessCase):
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
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_a_non_admin_or_the_support_user_cannot_approve(self):
		grant = self.request_grant(self.f.A.company)
		self.approve(grant, user=self.f.A.staff, expect=403)
		self.approve(grant, user=self.support, expect=403)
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
		self.assertEqual(self.support_on(self.f.A.domain), 403)
		frappe.db.delete(GRANT)
		frappe.db.commit()

		grant = self.live_grant("A", hours=1)
		self.assertEqual(self.support_on(self.f.A.domain), 200)
		frappe.db.set_value(GRANT, grant, "expires_on", add_to_date(now_datetime(), days=30))
		frappe.db.commit()
		self.assertEqual(self.support_on(self.f.A.domain), 403)

	def test_the_approver_must_still_be_a_clinic_admin(self):
		self.live_grant("A")
		self.assertEqual(self.support_on(self.f.A.domain), 200)
		frappe.get_doc("User", self.admin["A"]).remove_roles(support_access.CLINIC_ADMIN)
		frappe.db.commit()
		try:
			self.assertEqual(self.support_on(self.f.A.domain), 403)
		finally:
			frappe.get_doc("User", self.admin["A"]).add_roles(support_access.CLINIC_ADMIN)
			frappe.db.commit()

	def test_grants_cannot_be_deleted(self):
		grant = self.request_grant(self.f.A.company)
		response = self.as_(self.f.platform, "delete", f"/api/resource/{GRANT}/{grant}", PLATFORM_HOST)
		self.assertEqual(response.status_code, 403, response.data)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(GRANT, grant)


class TestWhatAGrantNeverGives(SupportAccessCase):
	def test_superusers_and_clinic_members_cannot_hold_grants(self):
		admin_like = make_user("sysadmin@platform.test", ["Platform Admin", "System Manager"])
		frappe.db.commit()
		self.request_grant(self.f.A.company, user=admin_like, expect=403)
		self.request_grant(self.f.A.company, user=self.f.A.staff, expect=403)
		self.request_grant(self.f.A.company, user=self.f.A.client, expect=403)
		self.request_grant(self.f.A.company, user="Administrator", expect=403)

	def test_a_grant_ends_when_its_user_becomes_a_superuser(self):
		self.live_grant("A")
		frappe.get_doc("User", self.support).add_roles("System Manager")
		frappe.db.commit()
		try:
			self.assertEqual(self.support_on(self.f.A.domain), 403)
		finally:
			frappe.get_doc("User", self.support).remove_roles("System Manager")
			frappe.db.commit()

	def test_no_platform_records_on_the_clinic_address(self):
		self.live_grant("A")
		account = self.as_(
			self.support, "get", f"/api/resource/Clinic Account/{self.f.A.company}", self.f.A.domain
		)
		self.assertEqual(account.status_code, 403, account.data)
		for doctype in ("Clinic Account", "Clinic Domain", GRANT):
			listed = self.as_(self.support, "get", f"/api/resource/{doctype}", self.f.A.domain)
			self.assertFalse(listed.status_code == 200 and listed.json["data"], (doctype, listed.data))
		value = self.as_(
			self.support,
			"get",
			"/api/method/frappe.client.get_value",
			self.f.A.domain,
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
		self.assertEqual(self.support_on(self.f.A.domain), 200)
		# two live grants made anyway (bypassing approve's check): neither gives access
		with patch.object(support_access, "_other_live_grants", return_value=[]):
			self.approve(grant_b, "B")
		self.assertEqual(self.status_of(grant_b), "Approved")
		self.assertEqual(self.support_on(self.f.A.domain), 403)
		self.assertEqual(self.support_on(self.f.B.domain), 403)

	def test_request_limits(self):
		self.request_grant(self.f.A.company, hours=-1, expect=417)
		self.request_grant(self.f.A.company, hours=support_access.MAX_HOURS + 1, expect=417)
		# only the platform requests: a clinic admin can't, even for their own clinic
		response = self.as_(
			self.admin["A"],
			"post",
			M + "request_grant",
			self.f.A.domain,
			json={
				"company": self.f.A.company,
				"platform_user": self.support,
				"reason": "x",
				"expires_on": str(add_to_date(now_datetime(), hours=1)),
			},
		)
		self.assertEqual(response.status_code, 403, response.data)

	def test_the_clinics_lifecycle_applies(self):
		put_in(self.s.company, "Suspended")
		frappe.db.commit()
		try:
			self.live_grant("S")
			read = self.as_(self.support, "get", f"/api/resource/Patient/{self.s.patient}", self.s.domain)
			self.assertEqual(read.status_code, 200, read.data)
			write = self.as_(
				self.support,
				"post",
				"/api/resource/Patient",
				self.s.domain,
				json={"first_name": "Synthetic New", "sex": "Female"},
			)
			self.assertEqual(write.status_code, 403, write.data)
		finally:
			put_in(self.s.company, "Active")
			frappe.db.commit()


class TestAudit(SupportAccessCase):
	def rows(self, grant) -> list:
		frappe.db.commit()  # end this connection's snapshot: the rows were committed by the request
		return frappe.get_all(
			"Clinic Audit Log",
			filters={"reference_doctype": GRANT, "reference_name": grant},
			fields=["company", "user", "action", "reason"],
		)

	def test_every_request_under_a_grant_is_logged_for_the_clinic(self):
		"""Captured at the queue: in production the worker writes them after the request, so a
		refused (rolled-back) request keeps its row; in tests the queue runs inside the request."""
		grant = self.live_grant("A")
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
			self.assertEqual(self.login(self.support, self.f.A.domain).status_code, 200)
			self.support_on(self.f.A.domain)
			self.as_(self.support, "get", f"/api/resource/Patient/{self.f.A.patient}", self.f.A.domain)
			refused = self.as_(
				self.support, "get", f"/api/resource/Patient/{self.f.B.patient}", self.f.A.domain
			)
			self.assertEqual(refused.status_code, 403)
			self.assertEqual(len(queued), 4, queued)
			# nothing for requests on other addresses
			self.support_on(PLATFORM_HOST)
			self.support_on(self.f.B.domain)
		self.assertEqual(len(queued), 4, queued)
		for entry in queued:
			self.assertEqual((entry["company"], entry["user"]), (self.f.A.company, self.support))
			self.assertEqual((entry["action"], entry["reference_doctype"]), ("cross_clinic", GRANT))
		reasons = [e["reason"] for e in queued]
		self.assertEqual(reasons[0], "Support access: POST /api/method/login")
		self.assertIn(f"Support access: GET /api/resource/Patient/{self.f.B.patient}", reasons)

	def test_rows_are_written_to_the_clinics_audit_log(self):
		grant = self.live_grant("A")
		self.assertEqual(self.rows(grant), [])
		# a POST: in tests the queue runs inside the request, and Frappe commits only unsafe methods
		path = "/api/method/frappe.auth.get_logged_user"
		self.assertEqual(self.as_(self.support, "post", path, self.f.A.domain).status_code, 200)
		rows = self.rows(grant)
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual(rows[0].company, self.f.A.company)
		self.assertEqual(rows[0].reason, f"Support access: POST {path}")

	def test_the_clinic_sees_its_rows_and_no_other_clinic_does(self):
		grant = self.live_grant("A")
		self.as_(self.support, "post", "/api/method/frappe.auth.get_logged_user", self.f.A.domain)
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
