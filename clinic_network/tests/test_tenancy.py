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

	def test_domain_map_is_dropped_again_when_the_change_commits(self):
		# A request on another connection can rebuild the map between the save and the commit,
		# from data that doesn't have the change yet.
		before = tenancy.domain_map()
		frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": "late.test",
				"company": self.f.A.company,
				"dns_verified": 1,
			}
		).insert()
		frappe.cache.set_value(tenancy.DOMAIN_CACHE_KEY, before)
		frappe.db.after_commit.run()
		self.assertEqual(tenancy.clinic_for_host("late.test"), self.f.A.company)

	def test_domain_map_is_dropped_when_the_change_rolls_back(self):
		# This connection's own lookups see the uncommitted change; a rollback must not leave it cached.
		frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": "undone.test",
				"company": self.f.A.company,
				"dns_verified": 1,
			}
		).insert()
		self.assertEqual(tenancy.clinic_for_host("undone.test"), self.f.A.company)
		frappe.db.after_rollback.run()
		self.assertFalse(frappe.cache.exists(tenancy.DOMAIN_CACHE_KEY))  # get_value would memoise the miss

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

	def test_companies_without_a_clinic_account_do_not_make_members(self):
		from clinic_network.tests.fixtures import grant_clinic, make_company, make_user

		company = make_company("Platform Billing Co (Test)", "PBT")
		user = make_user("billing-admin@platform.test", ["System Manager"])
		grant_clinic(user, company)  # allowed: not a clinic, so no System Manager conflict
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(user), frozenset())
		self.assertEqual(tenancy.access(user), (tenancy.ALL, None))

	def test_member_cannot_hold_system_manager(self):
		user = frappe.get_doc("User", self.f.A.staff)
		user.append("roles", {"role": "System Manager"})
		with self.assertRaises(frappe.ValidationError):
			user.save()


class EndToEndCase(FrappeAPITestCase):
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


class TestRequestsEndToEnd(EndToEndCase):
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


class TestUpstreamEndpointsEndToEnd(EndToEndCase):
	"""Review findings 1, 12 and the upstream SQL injection, through real requests."""

	def auth(self):
		return {"Authorization": f"token {self.api_key}:{self.api_secret}"}

	def call(self, method, params):
		response = self.request(
			"get", f"/api/method/{method}", self.f.A.domain, headers=self.auth(), query_string=params
		)
		return response.status_code, (response.json or {}).get("message")

	def search_params(self, **extra):
		return {
			"doctype": "Healthcare Practitioner",
			"txt": "Practitioner",
			"searchfield": "name",
			"start": 0,
			"page_len": 20,
			**extra,
		}

	def test_upstream_practitioner_query_called_by_name_is_filtered(self):
		from clinic_network.search import PRACTITIONER_LIST

		status, rows = self.call(PRACTITIONER_LIST, self.search_params())
		self.assertEqual(status, 200)
		names = {r[0] for r in rows}
		self.assertIn(self.f.A.practitioner, names)
		self.assertNotIn(self.f.B.practitioner, names)

	def test_upstream_query_named_in_a_link_search_is_filtered(self):
		from clinic_network.search import PRACTITIONER_LIST

		status, rows = self.call(
			"frappe.desk.search.search_link",
			{"doctype": "Healthcare Practitioner", "txt": "Practitioner", "query": PRACTITIONER_LIST},
		)
		self.assertEqual(status, 200)
		values = {r["value"] for r in rows}
		self.assertIn(self.f.A.practitioner, values)
		self.assertNotIn(self.f.B.practitioner, values)

	def test_marley_get_leave_from_injection_is_closed(self):
		from clinic_network.search import LEAVE_FROM

		payload = "x' union select name from `tabUser` -- "
		status, rows = self.call(
			LEAVE_FROM,
			{
				"doctype": "Healthcare Service Unit",
				"txt": "",
				"searchfield": "name",
				"start": 0,
				"page_len": 20,
				"filters": '{"docname": "%s"}' % payload,
			},
		)
		self.assertEqual(status, 200)
		self.assertEqual(rows, [])

	def test_another_clinics_private_file_cannot_be_downloaded(self):
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "lab-b.txt",
				"content": b"synthetic",
				"attached_to_doctype": "Patient",
				"attached_to_name": self.f.B.patient,
			}
		).insert()
		frappe.db.commit()
		response = self.request("get", file.file_url, self.f.A.domain, headers=self.auth())
		self.assertEqual(response.status_code, 403)


class TestDeskAndSignOutEndToEnd(EndToEndCase):
	"""Two everyday desk requests on a clinic's address: opening a form (Frappe asks about each kind
	of comment on the record with a plain-dict probe, which isn't a saved record) and signing out
	(Frappe signs the session in as Guest, which isn't a sign-in to refuse)."""

	def session(self, user, host) -> dict:
		response = self.login(user, host)
		self.assertEqual(response.status_code, 200, response.data)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		return {"Cookie": f"sid={sid}"}

	def comment(self, key, text) -> str:
		clinic = getattr(self.f, key)
		doc = frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Comment",
				"reference_doctype": "Patient",
				"reference_name": clinic.patient,
				"content": text,
				"company": clinic.company,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(lambda: (frappe.delete_doc("Comment", doc.name, force=True), frappe.db.commit()))
		return doc.name

	def getdoc(self, patient, cookie):
		path = "/api/method/frappe.desk.form.load.getdoc"
		args = {"doctype": "Patient", "name": patient}
		return self.request("get", path, self.f.A.domain, headers=cookie, query_string=args)

	def test_staff_open_their_records_form_with_its_comments(self):
		self.comment("A", "Synthetic note for A")
		self.comment("B", "Synthetic note for B")
		cookie = self.session(self.f.A.staff, self.f.A.domain)
		own = self.getdoc(self.f.A.patient, cookie)
		self.assertEqual(own.status_code, 200, own.data[:2000])
		comments = " ".join(c["content"] for c in own.json["docinfo"]["comments"])  # stored as HTML
		self.assertIn("Synthetic note for A", comments)
		self.assertNotIn("Synthetic note for B", comments)
		self.assertEqual(self.getdoc(self.f.B.patient, cookie).status_code, 403)

	def test_comment_probe_follows_the_record_it_asks_about(self):
		from clinic_network import scope

		def probe(patient):
			return frappe._dict(
				doctype="Comment",
				name=None,
				reference_doctype="Patient",
				reference_name=patient,
				comment_type="Comment",
			)

		self.assertTrue(scope.has_permission(probe(self.f.A.patient), "read", self.f.A.staff))
		self.assertFalse(scope.has_permission(probe(self.f.B.patient), "read", self.f.A.staff))
		self.assertFalse(scope.has_permission(probe(self.f.A.patient), "write", self.f.A.staff))

	def test_staff_sign_out_on_their_clinic(self):
		for path in ("/api/method/logout", "/api/v2/method/logout"):
			with self.subTest(path=path):
				cookie = self.session(self.f.A.staff, self.f.A.domain)
				out = self.request("post", path, self.f.A.domain, headers=cookie)
				self.assertEqual(out.status_code, 200, out.data[:2000])
				who = self.request(
					"get", "/api/method/frappe.auth.get_logged_user", self.f.A.domain, headers=cookie
				)
				self.assertFalse(who.status_code == 200 and who.json.get("message") == self.f.A.staff)
