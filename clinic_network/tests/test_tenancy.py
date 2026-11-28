"""US2: each clinic's address leads to that clinic, and only its people get in (FR-001 to FR-005)."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.test_api import FrappeAPITestCase, make_request
from frappe.utils import get_test_client
from frappe.utils.password import update_password

from clinic_network import tenancy
from clinic_network.tests.fixtures import make_two_clinics

PASSWORD = "Synthetic-Pass-4-Tests!"


class TestHostNormalisation(IntegrationTestCase):
	def test_normalise_host(self):
		cases = {
			"Clinic-A.Test": "clinic-a.test",
			"clinic-a.test:8000": "clinic-a.test",
			"https://clinic-a.test/desk": "clinic-a.test",
			"clinic-a.test.": "clinic-a.test",
			"[::1]:8000": "[::1]",
			"": "",
			None: "",
		}
		for raw, expected in cases.items():
			with self.subTest(raw=raw):
				self.assertEqual(tenancy.normalise_host(raw), expected)


class TestDomainResolution(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_verified_domain_resolves_ignoring_case_and_port(self):
		self.assertEqual(tenancy.clinic_for_host("CLINIC-A.test:443"), self.f.A.company)

	def test_unknown_and_unverified_hosts_are_the_platform(self):
		self.assertIsNone(tenancy.clinic_for_host("unknown.test"))
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": "pending-a.test", "company": self.f.A.company}
		).insert()
		self.assertIsNone(tenancy.clinic_for_host("pending-a.test"))

	def test_domain_changes_apply_on_next_lookup(self):
		domain = frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": "moving.test",
				"company": self.f.A.company,
				"dns_verified": 1,
			}
		).insert()
		self.assertEqual(tenancy.clinic_for_host("moving.test"), self.f.A.company)
		domain.dns_verified = 0
		domain.save()
		self.assertIsNone(tenancy.clinic_for_host("moving.test"))

	def test_one_primary_domain_per_clinic(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Clinic Domain",
					"domain": "second-primary-a.test",
					"company": self.f.A.company,
					"is_primary": 1,
				}
			).insert()


class TestMembershipRules(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_refusals(self):
		f = self.f
		cases = [
			(f.A.staff, f.A.company, False),
			(f.A.staff, f.B.company, True),
			(f.A.staff, None, True),  # members use their clinic's address
			(f.A.client, f.A.company, False),
			(f.A.client, f.B.company, True),
			(f.platform, f.A.company, True),
			(f.platform, None, False),
			("Administrator", f.A.company, True),
			("Administrator", None, False),
		]
		for user, clinic, refused in cases:
			with self.subTest(user=user, clinic=clinic):
				self.assertEqual(bool(tenancy._refusal(user, clinic)), refused)

	def test_member_cannot_join_a_second_clinic(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": self.f.A.staff,
					"allow": "Company",
					"for_value": self.f.B.company,
				}
			).insert()

	def test_member_cannot_hold_system_manager(self):
		user = frappe.get_doc("User", self.f.A.staff)
		user.append("roles", {"role": "System Manager"})
		with self.assertRaises(frappe.ValidationError):
			user.save()


class TestRequestsEndToEnd(FrappeAPITestCase):
	"""Real requests through frappe.app with a Host header: before_request, login and auth_hooks.

	The client keeps no cookies, so each request carries only the credentials a test gives it.
	"""

	TEST_CLIENT = get_test_client(use_cookies=False)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		for user in (cls.f.A.staff, cls.f.platform):
			update_password(user, PASSWORD)
		from frappe.core.doctype.user.user import generate_keys

		cls.api_secret = generate_keys(cls.f.A.staff)["api_secret"]
		cls.api_key = frappe.db.get_value("User", cls.f.A.staff, "api_key")
		frappe.db.commit()  # the test client runs on its own connection

	def request(self, method, path, host, **kwargs):
		headers = {"Host": host, "X-Frappe-Site-Name": frappe.local.site, **kwargs.pop("headers", {})}
		target = getattr(self.TEST_CLIENT, method)
		return make_request(target=target, args=(path,), kwargs={"headers": headers, **kwargs})

	def login(self, user, host):
		return self.request("post", "/api/method/login", host, json={"usr": user, "pwd": PASSWORD})

	def test_staff_signs_in_only_on_their_clinic(self):
		self.assertEqual(self.login(self.f.A.staff, self.f.A.domain).status_code, 200)
		self.assertEqual(self.login(self.f.A.staff, self.f.B.domain).status_code, 401)
		self.assertEqual(self.login(self.f.A.staff, "platform.test").status_code, 401)

	def test_platform_operator_signs_in_only_on_the_platform(self):
		self.assertEqual(self.login(self.f.platform, self.f.A.domain).status_code, 401)
		self.assertEqual(self.login(self.f.platform, "platform.test").status_code, 200)

	def test_session_from_one_clinic_is_refused_on_another(self):
		response = self.login(self.f.A.staff, self.f.A.domain)
		self.assertEqual(response.status_code, 200)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		path = "/api/method/frappe.auth.get_logged_user"
		cookie = {"Cookie": f"sid={sid}"}
		self.assertEqual(self.request("get", path, self.f.A.domain, headers=cookie).status_code, 200)
		self.assertEqual(self.request("get", path, self.f.B.domain, headers=cookie).status_code, 403)

	def test_api_call_naming_another_clinics_patient_is_refused(self):
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}
		path = "/api/method/healthcare.healthcare.doctype.patient.patient.get_patient_detail"
		own, other = {"patient": self.f.A.patient}, {"patient": self.f.B.patient}
		self.assertEqual(
			self.request("get", path, self.f.A.domain, headers=auth, query_string=own).status_code, 200
		)
		self.assertEqual(
			self.request("get", path, self.f.A.domain, headers=auth, query_string=other).status_code, 403
		)

	def test_api_keys_work_only_on_their_clinic(self):
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}
		path = "/api/method/frappe.auth.get_logged_user"
		own = self.request("get", path, self.f.A.domain, headers=auth)
		self.assertEqual(own.status_code, 200)
		self.assertEqual(own.json["message"], self.f.A.staff)
		self.assertEqual(self.request("get", path, self.f.B.domain, headers=auth).status_code, 403)
		self.assertEqual(self.request("get", path, "platform.test", headers=auth).status_code, 403)
