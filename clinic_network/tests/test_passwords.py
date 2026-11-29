"""Forgot Password for clinic members: the link leads to their clinic, and only there (specs/012 US1)."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import get_url
from frappe.utils.data import sha256_hash
from frappe.utils.password import check_password, update_password

from clinic_network.tests.fixtures import (
	PLATFORM_USER,
	STAFF_ROLES,
	grant_clinic,
	make_two_clinics,
	make_user,
)
from clinic_network.tests.test_tenancy import PASSWORD, EndToEndCase

NEW_PASSWORD = "Another-Synthetic-Pass-7!"
RESET = "/api/method/frappe.core.doctype.user.user.reset_password"
UPDATE = "/api/method/frappe.core.doctype.user.user.update_password"
INVALID_LINK = "The reset password link has either been used before or is invalid"


def link_for(user: str, **kwargs) -> str:
	return frappe.get_doc("User", user)._reset_password(**kwargs)


def key_of(link: str) -> str:
	return parse_qs(urlsplit(link).query)["key"][0]


class TestResetLinks(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.upstream = urlsplit(get_url("/", allow_header_override=False))

	def assert_host(self, link: str, host: str):
		parts = urlsplit(link)
		self.assertEqual(parts.hostname, host)
		self.assertEqual(parts.scheme, self.upstream.scheme)  # the site's scheme and port are kept
		self.assertEqual(parts.port, self.upstream.port)
		self.assertEqual(parts.path, "/update-password")

	def test_staff_link_points_to_their_clinic(self):
		self.assert_host(link_for(self.f.A.staff), self.f.A.domain)
		self.assert_host(link_for(self.f.B.staff), self.f.B.domain)

	def test_portal_client_link_points_to_their_clinic(self):
		self.assert_host(link_for(self.f.A.client), self.f.A.domain)

	def test_expired_password_link_keeps_its_flag(self):
		link = link_for(self.f.A.staff, password_expired=True)
		self.assert_host(link, self.f.A.domain)
		self.assertEqual(parse_qs(urlsplit(link).query)["password_expired"], ["true"])

	def test_platform_user_keeps_the_upstream_link(self):
		self.assertEqual(urlsplit(link_for(PLATFORM_USER)).hostname, self.upstream.hostname)

	def test_primary_domain_wins(self):
		other = frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": "second-a.test",
				"company": self.f.A.company,
				"dns_verified": 1,
			}
		).insert()
		self.addCleanup(other.delete)
		other.db_set("creation", "2000-01-01 00:00:00")  # older than the primary: primary still wins
		self.assert_host(link_for(self.f.A.staff), self.f.A.domain)

	def test_mail_carries_the_clinic_link(self):
		user = frappe.get_doc("User", self.f.A.staff)
		with patch.object(type(user), "password_reset_mail") as mail:
			link = user._reset_password(send_email=True)
		mail.assert_called_once_with(link)
		self.assert_host(link, self.f.A.domain)


class TestPasswordResetEndToEnd(EndToEndCase):
	"""Forgot Password and the update, through frappe.app with each host."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.member = make_user("reset-staff-a@clinic-a.test", STAFF_ROLES)
		grant_clinic(cls.member, cls.f.A.company)
		frappe.db.commit()  # the test client runs on its own connection

	def setUp(self):
		update_password(self.member, PASSWORD)
		self.key = key_of(link_for(self.member))
		frappe.db.commit()
		frappe.cache.delete_keys("rl:")  # Forgot Password allows 3 requests an hour per address

	def fresh(self):
		frappe.db.rollback()  # see what the request's connection committed

	def update(self, host):
		return self.request(
			"post",
			UPDATE,
			host,
			json={"new_password": NEW_PASSWORD, "key": self.key, "logout_all_sessions": 1},
		)

	def assert_unchanged(self):
		self.fresh()
		check_password(self.member, PASSWORD)  # raises if the password changed
		self.assertEqual(
			frappe.db.get_value("User", self.member, "reset_password_key"), sha256_hash(self.key)
		)

	def test_update_on_the_clinic_host_sets_the_password_and_signs_in(self):
		response = self.update(self.f.A.domain)
		self.assertEqual(response.status_code, 200, response.json)
		self.assertTrue(any(c.startswith("sid=") for c in response.headers.getlist("Set-Cookie")))
		self.fresh()
		check_password(self.member, NEW_PASSWORD)
		self.assertEqual(self.login(self.member, self.f.A.domain).status_code, 401)  # old password gone

	def test_update_on_the_platform_host_is_refused_before_anything_changes(self):
		response = self.update("platform.test")
		self.assertEqual(response.status_code, 410)
		self.assertEqual(response.json["message"], INVALID_LINK)
		self.assert_unchanged()
		self.assertEqual(self.update(self.f.A.domain).status_code, 200)  # the key still works at home

	def test_update_on_another_clinics_host_is_refused(self):
		response = self.update(self.f.B.domain)
		self.assertEqual(response.status_code, 410)
		self.assertEqual(response.json["message"], INVALID_LINK)
		self.assert_unchanged()

	def test_wrong_host_does_not_log_out_the_members_sessions(self):
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in self.login(self.member, self.f.A.domain).headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		self.update("platform.test")
		path = "/api/method/frappe.auth.get_logged_user"
		response = self.request("get", path, self.f.A.domain, headers={"Cookie": f"sid={sid}"})
		self.assertEqual(response.status_code, 200)

	def test_forgot_password_answers_the_same_for_everyone(self):
		answers = set()
		for host in (self.f.A.domain, self.f.B.domain, "platform.test"):
			for user in (self.member, self.f.B.staff, PLATFORM_USER, "nobody-here@clinic-a.test"):
				frappe.cache.delete_keys("rl:")
				response = self.request("post", RESET, host, json={"user": user})
				answers.add((response.status_code, frappe.as_json(response.json)))
		self.assertEqual(len(answers), 1, answers)

	def test_invited_portal_client_gets_a_link_to_the_clinic(self):
		"""Marley's "Invite as User" builds the welcome link before it links the Patient."""
		from frappe.core.doctype.user.user import User

		email = f"invited-{frappe.generate_hash(length=8)}@clinic-a.test"
		patient = {"first_name": "Invited", "sex": "Female", "email": email, "invite_user": 1}
		auth = {"Authorization": f"token {self.api_key}:{self.api_secret}"}
		with patch.object(User, "send_login_mail") as mail:
			response = self.request(
				"post", "/api/resource/Patient", self.f.A.domain, headers=auth, json=patient
			)
		self.assertEqual(response.status_code, 200, response.json)
		links = [c.args[2]["link"] for c in mail.call_args_list if c.args[1] == "new_user"]
		self.assertEqual([urlsplit(link).hostname for link in links], [self.f.A.domain])

	def test_link_host_comes_from_the_users_clinic_not_the_request(self):
		from frappe.core.doctype.user.user import User

		expected = {
			self.member: self.f.A.domain,
			self.f.B.staff: self.f.B.domain,  # asked for on Clinic A's address
			PLATFORM_USER: urlsplit(get_url("/", allow_header_override=False)).hostname,
		}
		hosts = {}
		for user in expected:
			frappe.cache.delete_keys("rl:")
			with patch.object(User, "password_reset_mail") as mail:
				self.request("post", RESET, self.f.A.domain, json={"user": user})
			hosts[user] = urlsplit(mail.call_args.args[0]).hostname if mail.called else None
		self.assertEqual(hosts, expected)
