"""Forgot Password for clinic members: the link leads to their clinic's platform subdomain, and the
key works only where its user may sign in (specs/012 US1)."""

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


PLATFORM = "platform.test"  # the platform domain in these tests, and the platform's own host
SUBDOMAIN = {"A": "a.platform.test", "B": "b.platform.test"}


def ensure_platform_subdomains(f) -> None:
	"""The fixture's clinics have only their own domains (clinic-a.test); give each the platform
	subdomain provisioning would create."""
	for key, domain in SUBDOMAIN.items():
		if not frappe.db.exists("Clinic Domain", domain):
			values = {"domain": domain, "company": f[key].company, "dns_verified": 1}
			frappe.get_doc({"doctype": "Clinic Domain", **values}).insert()
	frappe.db.commit()  # the end-to-end client runs on its own connection


def tearDownModule():
	for domain in SUBDOMAIN.values():
		frappe.delete_doc_if_exists("Clinic Domain", domain)
	frappe.db.commit()


class PlatformDomainCase:
	"""Patches the platform domain (Clinic Provisioning Settings or site config in production)."""

	def setUp(self):
		patcher = patch("clinic_network.passwords.platform_domain", return_value=PLATFORM)
		patcher.start()
		self.addCleanup(patcher.stop)
		super().setUp()


def link_for(user: str, **kwargs) -> str:
	return frappe.get_doc("User", user)._reset_password(**kwargs)


def key_of(link: str) -> str:
	return parse_qs(urlsplit(link).query)["key"][0]


class TestResetLinks(PlatformDomainCase, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		ensure_platform_subdomains(cls.f)
		cls.upstream = urlsplit(get_url("/", allow_header_override=False))

	def assert_host(self, link: str, host: str):
		parts = urlsplit(link)
		self.assertEqual(parts.hostname, host)
		self.assertEqual(parts.scheme, "https")  # outside developer mode, whatever the site's scheme
		self.assertIsNone(parts.port)
		self.assertEqual(parts.path, "/update-password")

	def test_staff_link_points_to_their_clinics_platform_subdomain(self):
		self.assert_host(link_for(self.f.A.staff), SUBDOMAIN["A"])
		self.assert_host(link_for(self.f.B.staff), SUBDOMAIN["B"])

	def test_portal_client_link_points_to_their_clinics_platform_subdomain(self):
		self.assert_host(link_for(self.f.A.client), SUBDOMAIN["A"])

	def test_clinics_own_domain_is_never_used(self):
		"""Whoever controls a clinic's own domain's DNS could collect every reset key sent there."""
		before = frappe.db.get_value("Clinic Domain", self.f.A.domain, "tls_status")
		frappe.db.set_value("Clinic Domain", self.f.A.domain, "tls_status", "Active")
		self.addCleanup(frappe.db.set_value, "Clinic Domain", self.f.A.domain, "tls_status", before)
		self.assert_host(link_for(self.f.A.staff), SUBDOMAIN["A"])

	def test_deeper_names_under_the_platform_domain_are_not_the_subdomain(self):
		frappe.db.set_value("Clinic Domain", SUBDOMAIN["A"], "dns_verified", 0)
		self.addCleanup(frappe.db.set_value, "Clinic Domain", SUBDOMAIN["A"], "dns_verified", 1)
		deeper = frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": "x.a.platform.test",
				"company": self.f.A.company,
				"dns_verified": 1,
			}
		).insert()
		self.addCleanup(deeper.delete)
		self.assertEqual(urlsplit(link_for(self.f.A.staff)).hostname, self.upstream.hostname)

	def test_clinic_without_a_platform_subdomain_keeps_the_upstream_link(self):
		frappe.db.set_value("Clinic Domain", SUBDOMAIN["B"], "dns_verified", 0)
		self.addCleanup(frappe.db.set_value, "Clinic Domain", SUBDOMAIN["B"], "dns_verified", 1)
		self.assertEqual(urlsplit(link_for(self.f.B.staff)).hostname, self.upstream.hostname)

	def test_no_platform_domain_keeps_the_upstream_link(self):
		with patch("clinic_network.passwords.platform_domain", return_value=None):
			self.assertEqual(urlsplit(link_for(self.f.A.staff)).hostname, self.upstream.hostname)

	def test_expired_password_link_keeps_its_flag(self):
		link = link_for(self.f.A.staff, password_expired=True)
		self.assert_host(link, SUBDOMAIN["A"])
		self.assertEqual(parse_qs(urlsplit(link).query)["password_expired"], ["true"])

	def test_platform_user_keeps_the_upstream_link(self):
		self.assertEqual(urlsplit(link_for(PLATFORM_USER)).hostname, self.upstream.hostname)

	def test_developer_mode_keeps_the_sites_scheme_and_port(self):
		with patch.dict(frappe.local.conf, {"developer_mode": 1}):
			upstream = urlsplit(get_url("/", allow_header_override=False))
			parts = urlsplit(link_for(self.f.A.staff))
		self.assertEqual(
			(parts.hostname, parts.scheme, parts.port), (SUBDOMAIN["A"], upstream.scheme, upstream.port)
		)

	def test_mail_carries_the_clinic_link(self):
		user = frappe.get_doc("User", self.f.A.staff)
		with patch.object(type(user), "password_reset_mail") as mail:
			link = user._reset_password(send_email=True)
		mail.assert_called_once_with(link)
		self.assert_host(link, SUBDOMAIN["A"])


class TestPasswordResetEndToEnd(PlatformDomainCase, EndToEndCase):
	"""Forgot Password and the update, through frappe.app with each host."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.member = make_user("reset-staff-a@clinic-a.test", STAFF_ROLES)
		grant_clinic(cls.member, cls.f.A.company)
		cls.loose = make_user("no-clinic-yet@nowhere.test", [], user_type="Website User")
		ensure_platform_subdomains(cls.f)  # commits

	def setUp(self):
		super().setUp()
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
		response = self.update(SUBDOMAIN["A"])
		self.assertEqual(response.status_code, 200, response.json)
		self.assertTrue(any(c.startswith("sid=") for c in response.headers.getlist("Set-Cookie")))
		self.fresh()
		check_password(self.member, NEW_PASSWORD)
		self.assertEqual(self.login(self.member, self.f.A.domain).status_code, 401)  # old password gone

	def test_update_on_the_platform_host_is_refused_before_anything_changes(self):
		response = self.update(PLATFORM)
		self.assertEqual(response.status_code, 410)
		self.assertEqual(response.json["message"], INVALID_LINK)
		self.assert_unchanged()
		self.assertEqual(self.update(SUBDOMAIN["A"]).status_code, 200)  # the key still works at home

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
		self.update(PLATFORM)
		path = "/api/method/frappe.auth.get_logged_user"
		response = self.request("get", path, self.f.A.domain, headers={"Cookie": f"sid={sid}"})
		self.assertEqual(response.status_code, 200)

	def test_forgot_password_answers_the_same_for_everyone(self):
		answers = set()
		for host in (SUBDOMAIN["A"], self.f.B.domain, PLATFORM):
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
		self.assertEqual([urlsplit(link).hostname for link in links], [SUBDOMAIN["A"]])

	def test_link_host_comes_from_the_users_clinic_not_the_request(self):
		from frappe.core.doctype.user.user import User

		upstream = urlsplit(get_url("/", allow_header_override=False)).hostname
		expected = {
			self.member: SUBDOMAIN["A"],
			self.f.B.staff: SUBDOMAIN["B"],  # asked for on Clinic A's address
			PLATFORM_USER: upstream,
			self.loose: upstream,  # a guest can't choose the clinic by the host they ask on
		}
		hosts = {}
		for user in expected:
			frappe.cache.delete_keys("rl:")
			with patch.object(User, "password_reset_mail") as mail:
				self.request("post", RESET, self.f.A.domain, json={"user": user})
			hosts[user] = urlsplit(mail.call_args.args[0]).hostname if mail.called else None
		self.assertEqual(hosts, expected)
