"""End to end: a new clinic signs up and works on its platform subdomain with no manual step
(spec 12 Phase 2; specs/003-provisioning SC-001). Real requests through frappe.app with Host
headers, as Wave 1's end-to-end tests do."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.classes.context_managers import freeze_time
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import update_password

from clinic_network import provisioning
from clinic_network.tests.provisioning_helpers import (
	PLATFORM_DOMAIN,
	configure,
	confirmed_signup,
	mailbox,
	signup_values,
)
from clinic_network.tests.test_tenancy import EndToEndCase

PASSWORD = "Synthetic-Clinic-Pass-4-Tests!"
SIGNUP = "/api/method/clinic_network.provisioning.signup"
VERIFY = "/api/method/clinic_network.provisioning.verify_signup"
ACTIVATE = "/api/method/clinic_network.provisioning.activate"
SET_PASSWORD = "/api/method/frappe.core.doctype.user.user.update_password"


def without_built_assets():
	"""Only for the page tests. CI installs with --skip-assets, so there is no assets.json and
	Frappe's page head can't render any web page (get_assets_json() is None). Production always has
	built assets, so this stub can't hide a real rendering failure of these pages."""
	return patch("frappe.utils.get_assets_json", return_value={})


def assert_token_stays_on_the_page(test, page):
	"""A page opened with ?token=... sends no Referer and takes the token out of the address bar
	before anything a site adds to the page's head (Website Settings: analytics, say) has run."""
	test.assertEqual(page.status_code, 200)
	test.assertEqual(page.headers.get("Referrer-Policy"), "no-referrer")
	html = page.get_data(as_text=True)
	meta = html.index('<meta name="referrer" content="no-referrer">')
	script = html.index('history.replaceState(null, "", window.location.pathname)')
	# base.html: meta block, title, favicon, head, then the site's own head HTML
	test.assertLess(meta, script)
	test.assertLess(script, html.index("<title>"))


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
			link_host, activation = box.activation_for(values["email"])
		self.assertEqual(link_host, host)
		company = frappe.db.get_value("Clinic Signup", kwargs["signup"], "company")

		# the emailed link, on the clinic's address: activation hands over to Frappe's set-password
		# page, and setting the password signs the admin in
		response = self.request("post", ACTIVATE, host, json={"token": activation})
		self.assertEqual(response.status_code, 200, response.json)
		key = parse_qs(urlparse(response.json["message"]).query)["key"][0]
		response = self.request("post", SET_PASSWORD, host, json={"new_password": PASSWORD, "key": key})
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

	def test_confirmation_page_keeps_its_token_out_of_referer_and_history(self):
		with without_built_assets():
			page = self.request("get", "/clinic-signup-verify", PLATFORM_DOMAIN, query_string={"token": "t"})
		assert_token_stays_on_the_page(self, page)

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


class TestActivationEndToEnd(EndToEndCase):
	"""The "clinic is ready" link (specs/003-provisioning US1): single use, on the clinic's own
	address, valid for days, and Frappe's 20-minute reset key starts at the click."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		provisioning.ensure_setup()
		configure()
		frappe.db.commit()

	def setUp(self):
		clear_rate_limits()

	def clinic(self):
		"""A provisioned clinic whose admin hasn't activated: (signup name, host, token)."""
		with mailbox() as box:
			name = confirmed_signup(box)
			frappe.db.commit()
			provisioning.provision(name)
			signup = frappe.get_doc("Clinic Signup", name)
			host, token = box.activation_for(signup.email)
		self.assertEqual(signup.status, "Provisioned")
		return signup, host, token

	def activate(self, host, token):
		return self.request("post", ACTIVATE, host, json={"token": token})

	def assert_refused(self, response):
		self.assertEqual(response.status_code, 417, response.json)
		self.assertIn("This link is invalid or has expired.", str(response.json))

	def test_link_works_days_later_once_and_leads_to_a_working_set_password_page(self):
		signup, host, token = self.clinic()
		with freeze_time(add_to_date(now_datetime(), days=2)):  # long after Frappe's 20 minutes
			with without_built_assets():
				page = self.request("get", "/clinic-activate", host, query_string={"token": token})
			self.assertEqual(page.status_code, 200)  # opening the page (a link scanner) burns nothing
			response = self.activate(host, token)
			self.assertEqual(response.status_code, 200, response.json)
			redirect = response.json["message"]
			self.assertTrue(redirect.startswith("/update-password?key="), redirect)
			with without_built_assets():
				self.assertEqual(self.request("get", redirect, host).status_code, 200)
			key = parse_qs(urlparse(redirect).query)["key"][0]
			response = self.request("post", SET_PASSWORD, host, json={"new_password": PASSWORD, "key": key})
			self.assertEqual(response.status_code, 200, response.json)
			self.assertTrue(any(c.startswith("sid=") for c in response.headers.getlist("Set-Cookie")))
		self.assert_refused(self.activate(host, token))  # single use
		frappe.db.rollback()
		self.assertFalse(frappe.db.get_value("Clinic Signup", signup.name, "activation_hash"))

	def test_every_refusal_gets_one_answer_and_burns_nothing(self):
		signup, host, token = self.clinic()
		name, email, company = signup.name, signup.email, signup.company

		def change(doctype, docname, values):
			frappe.db.set_value(doctype, docname, values, update_modified=False)
			frappe.db.commit()

		self.assert_refused(self.activate(self.f.A.domain, token))  # another clinic's address
		self.assert_refused(self.activate(PLATFORM_DOMAIN, token))  # the platform's address
		# the clinic's own custom domain: only the platform subdomain accepts the token
		custom = f"www.{signup.slug}.example"
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": custom, "company": company, "dns_verified": 1}
		).insert()
		frappe.db.commit()
		self.assert_refused(self.activate(custom, token))
		with without_built_assets():
			self.assertEqual(self.request("get", "/clinic-activate", custom).status_code, 404)
		self.assert_refused(self.activate(host, "x" * 43))  # a wrong token

		expires = signup.activation_expires_on
		change("Clinic Signup", name, {"activation_expires_on": add_to_date(now_datetime(), hours=-1)})
		self.assert_refused(self.activate(host, token))  # expired
		change("Clinic Signup", name, {"activation_expires_on": expires})

		change("User", email, {"enabled": 0})
		self.assert_refused(self.activate(host, token))  # disabled user
		change("User", email, {"enabled": 1})

		permission = frappe.db.get_value("User Permission", {"user": email, "allow": "Company"}, "name")
		change("User Permission", permission, {"for_value": self.f.A.company})
		self.assert_refused(self.activate(host, token))  # no longer staff of this clinic
		change("User Permission", permission, {"for_value": company})

		# a mailbox on a clinic domain that stopped verifying: the same answer, not the hold's own
		with patch("clinic_network.domains.suspect_domains", return_value={email.split("@")[1]}):
			self.assert_refused(self.activate(host, token))

		# none of the refusals burned the token: with everything restored, it works
		self.assertEqual(self.activate(host, token).status_code, 200)

	def test_refused_once_the_user_has_a_password(self):
		signup, host, token = self.clinic()
		update_password(signup.email, PASSWORD)
		frappe.db.commit()
		self.assert_refused(self.activate(host, token))

	def test_activation_page_exists_on_platform_subdomains_only(self):
		_signup, host, _token = self.clinic()
		with without_built_assets():
			self.assertEqual(self.request("get", "/clinic-activate", host).status_code, 200)
			self.assertEqual(self.request("get", "/clinic-activate", self.f.A.domain).status_code, 404)
			self.assertEqual(self.request("get", "/clinic-activate", PLATFORM_DOMAIN).status_code, 404)
			response = self.request(
				"get", "/clinic-activate", host, query_string={"token": '"><script>x()</script>'}
			)
		self.assertNotIn("<script>x()", response.get_data(as_text=True))

	def test_activation_page_keeps_its_token_out_of_referer_and_history(self):
		# the page loads whatever a site adds through Website Settings (scripts, fonts, tracking):
		# none of those requests may carry the page's address, which holds the token
		_signup, host, token = self.clinic()
		with without_built_assets():
			page = self.request("get", "/clinic-activate", host, query_string={"token": token})
		assert_token_stays_on_the_page(self, page)

	def test_a_token_replaced_while_the_request_waited_is_refused(self):
		# A POST finds the signup by its old token; before it gets the row lock, a Platform Admin
		# resends (new token). The old token must not work once the lock is held.
		signup, host, old = self.clinic()
		with mailbox():
			provisioning._send_activation(signup, host)
			provisioning._save(signup)
		frappe.db.commit()
		with patch.object(provisioning, "_signup_by_activation", return_value=signup.name):
			self.assert_refused(self.activate(host, old))
		frappe.db.rollback()
		self.assertTrue(frappe.db.get_value("Clinic Signup", signup.name, "activation_hash"))  # not burned

	def test_activation_is_rate_limited_per_ip(self):
		statuses = [
			self.activate(self.f.A.domain, "x" * 43).status_code
			for _ in range(provisioning.ACTIVATIONS_PER_HOUR + 1)
		]
		self.assertEqual(set(statuses[:-1]), {417})
		self.assertEqual(statuses[-1], 429)
