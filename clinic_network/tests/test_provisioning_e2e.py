"""End to end: a new clinic signs up and works on its platform subdomain with no manual step
(spec 12 Phase 2; specs/003-provisioning SC-001). Real requests through frappe.app with Host
headers, as Wave 1's end-to-end tests do."""

from unittest.mock import patch

import frappe

from clinic_network import provisioning
from clinic_network.tests.provisioning_helpers import (
	PLATFORM_DOMAIN,
	configure,
	mailbox,
	signup_values,
)
from clinic_network.tests.test_tenancy import EndToEndCase

PASSWORD = "Synthetic-Clinic-Pass-4-Tests!"
SIGNUP = "/api/method/clinic_network.provisioning.signup"
VERIFY = "/api/method/clinic_network.provisioning.verify_signup"


def without_built_assets():
	"""Only for the page tests. CI installs with --skip-assets, so there is no assets.json and
	Frappe's page head can't render any web page (get_assets_json() is None). Production always has
	built assets, so this stub can't hide a real rendering failure of these pages."""
	return patch("frappe.utils.get_assets_json", return_value={})


def clear_rate_limits():
	frappe.cache.delete_keys("rl:clinic_network.provisioning")


class TestSignupEndToEnd(EndToEndCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		provisioning.ensure_setup()
		configure()
		frappe.db.commit()

	def setUp(self):
		clear_rate_limits()
		frappe.cache.delete_keys("clinic_network:signup_mail:")

	def test_a_new_clinic_signs_up_and_works_on_its_subdomain(self):
		values = signup_values()
		host = f"{values['slug']}.{PLATFORM_DOMAIN}"
		with mailbox() as box, patch("frappe.enqueue") as enqueue:
			response = self.request("post", SIGNUP, PLATFORM_DOMAIN, json=values)
			self.assertEqual(response.status_code, 200, response.json)
			token = box.token_for(values["email"])
			response = self.request("post", VERIFY, PLATFORM_DOMAIN, json={"token": token})
			self.assertEqual(response.status_code, 200, response.json)
			((method,), kwargs) = enqueue.call_args
			self.assertEqual(method, "clinic_network.provisioning.provision")
			frappe.db.rollback()  # see the requests' commits
			provisioning.provision(kwargs["signup"])  # what the worker runs
			link_host, key = box.reset_key_for(values["email"])
		self.assertEqual(link_host, host)
		company = frappe.db.get_value("Clinic Signup", kwargs["signup"], "company")

		# set the password through the emailed link, on the clinic's address: signs the admin in
		response = self.request(
			"post",
			"/api/method/frappe.core.doctype.user.user.update_password",
			host,
			json={"new_password": PASSWORD, "key": key},
		)
		self.assertEqual(response.status_code, 200, response.json)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=") and not c.startswith("sid=Guest")
		)
		cookie = {"Cookie": f"sid={sid}"}
		response = self.request(
			"get",
			"/api/method/frappe.client.get_list",
			host,
			headers=cookie,
			query_string={"doctype": "Healthcare Practitioner", "fields": '["name", "company"]'},
		)
		self.assertEqual(response.status_code, 200, response.json)
		rows = response.json["message"]
		self.assertTrue(rows)
		self.assertEqual({r["company"] for r in rows}, {company})

		# the admin signs in on the clinic's address only
		self.assertEqual(self.login_as(values["email"], host).status_code, 200)
		self.assertEqual(self.login_as(values["email"], PLATFORM_DOMAIN).status_code, 401)
		self.assertEqual(self.login_as(values["email"], self.f.A.domain).status_code, 401)

	def test_signup_is_refused_on_a_clinic_host(self):
		with mailbox() as box:
			response = self.request("post", SIGNUP, self.f.A.domain, json=signup_values())
		self.assertEqual(response.status_code, 403)
		self.assertEqual(box.sent, [])

	def test_signup_is_rate_limited_per_ip(self):
		statuses = []
		with mailbox():
			for _ in range(provisioning.SIGNUPS_PER_HOUR + 1):
				statuses.append(
					self.request("post", SIGNUP, PLATFORM_DOMAIN, json=signup_values()).status_code
				)
		self.assertEqual(statuses[:-1], [200] * provisioning.SIGNUPS_PER_HOUR)
		self.assertEqual(statuses[-1], 429)

	def test_confirmation_is_rate_limited_per_ip(self):
		statuses = [
			self.request("post", VERIFY, PLATFORM_DOMAIN, json={"token": "x" * 43}).status_code
			for _ in range(provisioning.CONFIRMATIONS_PER_HOUR + 1)
		]
		self.assertEqual(set(statuses[:-1]), {417})  # invalid link, answered normally
		self.assertEqual(statuses[-1], 429)

	def test_ipv6_addresses_of_one_network_share_a_limit(self):
		statuses = []
		with mailbox():
			for i in range(provisioning.SIGNUPS_PER_HOUR + 1):
				headers = {"X-Forwarded-For": f"2001:db8:5:6::{i + 1:x}"}  # one /64, a new address each time
				response = self.request(
					"post", SIGNUP, PLATFORM_DOMAIN, json=signup_values(), headers=headers
				)
				statuses.append(response.status_code)
		self.assertEqual(statuses[-1], 429)
		other_network = {"X-Forwarded-For": "2001:db8:5:7::1"}
		with mailbox():
			response = self.request(
				"post", SIGNUP, PLATFORM_DOMAIN, json=signup_values(), headers=other_network
			)
		self.assertEqual(response.status_code, 200)

	def test_signup_pages_exist_on_the_platform_host_only(self):
		with without_built_assets():
			response = self.request("get", "/clinic-signup", PLATFORM_DOMAIN)
		self.assertEqual(response.status_code, 200)
		self.assertIn(f".{PLATFORM_DOMAIN}", response.get_data(as_text=True))
		self.assertEqual(self.request("get", "/clinic-signup", self.f.A.domain).status_code, 404)
		self.assertEqual(self.request("get", "/clinic-signup-verify", self.f.A.domain).status_code, 404)

	def test_confirmation_page_never_echoes_markup(self):
		with without_built_assets():
			response = self.request(
				"get",
				"/clinic-signup-verify",
				PLATFORM_DOMAIN,
				query_string={"token": '"><script>x()</script>'},
			)
		self.assertEqual(response.status_code, 200)
		self.assertNotIn("<script>x()", response.get_data(as_text=True))

	def login_as(self, user, host):
		return self.request("post", "/api/method/login", host, json={"usr": user, "pwd": PASSWORD})
