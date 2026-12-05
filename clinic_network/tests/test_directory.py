"""Directory: the optional public page of clinics and providers (card B2; spec 3.5, 2;
specs/007-directory). The page is the only Guest read of clinic data, so these tests try to make it
leak: other columns of Healthcare Practitioner and Company, patients, other statuses, other hosts.

Synthetic data only. The expected keys and statuses are copied from the contract, not imported.
"""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request

from clinic_network import tenancy
from clinic_network.tests import test_support_access as support_tests
from clinic_network.tests.fixtures import _get_or_insert, grant_clinic, make_two_clinics, make_user
from clinic_network.tests.harness import reachable_paths, visible_names
from clinic_network.tests.suspension_harness import STATUSES, as_user, make_clinic_s, put_in
from clinic_network.tests.test_tenancy import EndToEndCase

LISTING = "Clinic Directory Listing"
PROVIDER = "Clinic Directory Provider"
CONSENT = "Clinic Directory Consent"
ADMIN_ROLE = "Clinic Admin"
PLATFORM_HOST = "platform.test"  # Clinic Provisioning Settings.platform_domain in these tests
PRACTITIONER_ROLES = ["Physician"]
LISTED_STATUSES = {"Trial", "Active"}  # card B2, copied
CLINIC_KEYS = {"name", "specialty", "location", "virtual", "languages", "booking_link", "providers"}
PROVIDER_KEYS = {"name", "specialty", "location", "virtual", "languages", "booking_link"}
# Column types that hold free values: every one of them gets a marker in the leak test.
MARKED_TYPES = {
	"Data",
	"Small Text",
	"Text",
	"Long Text",
	"Text Editor",
	"Markdown Editor",
	"HTML Editor",
	"Code",
	"Read Only",
	"Phone",
	"Link",
	"Dynamic Link",
	"Attach",
	"Attach Image",
	"JSON",
}


def directory():
	from clinic_network import directory

	return directory


def practitioner_user(practitioner: str, company: str) -> str:
	"""The practitioner's own account: staff of `company` only, linked through user_id."""
	user = make_user(f"dir-{frappe.scrub(practitioner)}@practitioners.test", PRACTITIONER_ROLES)
	grant_clinic(user, company)
	frappe.db.set_value("Healthcare Practitioner", practitioner, "user_id", user)
	frappe.clear_document_cache("Healthcare Practitioner", practitioner)
	tenancy.clear_membership_cache()
	return user


def agree() -> dict:
	"""The session user agrees to what their page shows: give_consent with the proposal's digest
	(none when there is no proposal, which is refused anyway)."""
	proposal = directory().proposal_for()
	return directory().give_consent(proposal.digest if proposal else None)


def give_consent(practitioner: str, company: str) -> str:
	"""Consent as the practitioner's own user, through the real endpoint."""
	user = practitioner_user(practitioner, company)
	with as_user(user):
		agree()
	return user


def withdraw_consent(user: str) -> dict:
	with as_user(user):
		return directory().withdraw_consent()


def set_listing(
	company: str, display_name: str, providers=(), listed: int = 1, consent: bool = True, **values
):
	"""Replace the clinic's listing. `providers`: (practitioner, listed) pairs or dicts of row
	values. The listing is inserted as Administrator, who can't turn `listed` on (only the clinic's
	Clinic Admin can; TestWhoPublishes), so it is ticked past the controller here. With `consent`,
	every proposed provider then consents as their own user."""
	for child in (PROVIDER, "Clinic Directory Session Type", "Clinic Directory Licence"):
		frappe.db.delete(child, {"parent": company, "parenttype": LISTING})
	frappe.db.delete(LISTING, {"company": company})
	frappe.db.delete(CONSENT, {"company": company})
	rows = [p if isinstance(p, dict) else {"practitioner": p[0], "listed": p[1]} for p in providers]
	doc = frappe.get_doc(
		{
			"doctype": LISTING,
			"company": company,
			"listed": 0,
			"display_name": display_name,
			"providers": rows,
			**values,
		}
	).insert()
	if listed:
		frappe.db.set_value(LISTING, doc.name, "listed", 1, update_modified=False)
		doc.listed = 1
	directory().clear_cache()
	if consent:
		for row in doc.providers:
			if row.listed:
				give_consent(row.practitioner, company)
	return doc


def drop_listing(company: str):
	for child in (PROVIDER, "Clinic Directory Session Type", "Clinic Directory Licence"):
		frappe.db.delete(child, {"parent": company, "parenttype": LISTING})
	frappe.db.delete(LISTING, {"company": company})
	frappe.db.delete(CONSENT, {"company": company})
	frappe.db.set_value(
		"Healthcare Practitioner",
		{"company": company, "user_id": ["like", "dir-%@practitioners.test"]},
		"user_id",
		None,
	)
	directory().clear_cache()


def on_platform_domain(domain: str = PLATFORM_HOST):
	"""Clinic Provisioning Settings.platform_domain (patched: the settings are shared by other tests)."""
	return patch("clinic_network.domains.platform_domain", return_value=domain)


def without_built_assets():
	"""CI installs with --skip-assets, so Frappe's page head can't render any web page (no
	assets.json); as in test_provisioning_e2e. Production always has built assets."""
	return patch("frappe.utils.get_assets_json", return_value={})


def render(
	host: str = PLATFORM_HOST, path: str = "/directory", user: str = "Guest", **query
) -> tuple[int, str]:
	"""GET `path` as `user` on `host`, in-process (same transaction as the test)."""
	from frappe.website.serve import get_response

	previous = getattr(frappe.local, "request", None), frappe.local.form_dict
	with as_user(user), without_built_assets():
		set_request(method="GET", path=path, headers={"Host": host}, query_string=query)
		frappe.local.form_dict = frappe._dict(query)
		tenancy.resolve_clinic()
		try:
			response = get_response()
		finally:
			frappe.local.request, frappe.local.form_dict = previous
			frappe.local.clinic_company = None
	return response.status_code, frappe.safe_decode(response.get_data())


def names(entries) -> list[str]:
	return [e["name"] for e in entries]


def provider_names(entries) -> list[str]:
	return [p["name"] for e in entries for p in e["providers"]]


def practitioner(first_name: str, company: str, **values) -> str:
	return _get_or_insert(
		"Healthcare Practitioner",
		None,
		{"first_name": first_name, "company": company, **values},
		filters={"first_name": first_name},
	).name


def department(name: str) -> str:
	return _get_or_insert("Medical Department", name, {"department": name}).name


class DirectoryCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.dept = department("Directory Counselling (Test)")
		# a second practitioner in A: one listed, one not
		cls.a2 = practitioner("Directory Second A", cls.f.A.company, department=cls.dept)

	def setUp(self):
		patcher = on_platform_domain()
		patcher.start()
		self.addCleanup(patcher.stop)
		directory().clear_cache()

	def tearDown(self):
		directory().clear_cache()


# --- US3: nothing but the allow-list ---------------------------------------------------------------


class TestNoLeak(DirectoryCase):
	def fill_markers(self, doctype: str, name: str, keep: set[str], tag: str) -> list[str]:
		"""A unique marker in every other free-value column of the record (bypassing validation)."""
		values = {}
		for i, df in enumerate(frappe.get_meta(doctype).fields):
			if df.fieldname in keep or df.fieldtype not in MARKED_TYPES:
				continue
			if not frappe.db.has_column(doctype, df.fieldname):
				continue
			values[df.fieldname] = f"zq{tag}{i:03d}leakz"
		for field in ("owner", "modified_by"):
			values[field] = f"zq{tag}{field}leakz@leak.test"
		self.assertGreater(len(values), 5, f"{doctype}: too few columns marked; the test isn't testing")
		frappe.db.set_value(doctype, name, values, update_modified=False)
		frappe.clear_document_cache(doctype, name)
		return list(values.values())

	def test_no_other_practitioner_or_company_field_leaks(self):
		a = self.f.A
		frappe.db.savepoint("directory_leak")
		try:
			frappe.db.set_value(
				"Healthcare Practitioner",
				a.practitioner,
				{
					"practitioner_name": "Allowed Practitioner Name",
					"department": self.dept,
					"status": "Active",
				},
			)
			set_listing(a.company, "Allowed Clinic Name", [(a.practitioner, 1)], languages="English")
			markers = self.fill_markers(
				"Healthcare Practitioner",
				a.practitioner,
				keep={"practitioner_name", "department", "status", "company", "naming_series", "user_id"},
				tag="hp",
			)
			markers += self.fill_markers("Company", a.company, keep=set(), tag="co")
			frappe.db.set_value("Clinic Account", a.company, "clinic_name", "zqcaclinicnameleakz")
			frappe.clear_document_cache("Clinic Account", a.company)
			markers.append("zqcaclinicnameleakz")
			directory().clear_cache()

			entries = directory().public_entries()
			status, html = render()
			self.assertEqual(status, 200)
			# the allowed values are there, so the page really rendered this clinic
			self.assertIn("Allowed Clinic Name", html)
			self.assertIn("Allowed Practitioner Name", html)
			self.assertIn(self.dept, html)
			published = json.dumps(entries)
			for marker in markers:
				self.assertNotIn(marker, html)
				self.assertNotIn(marker, published)
			# nor record names, nor any patient of the clinic
			for value in (a.company, a.practitioner, a.patient, a.portal_patient, "Patient A"):
				self.assertNotIn(value, html)
				self.assertNotIn(value, published)
		finally:
			frappe.db.rollback(save_point="directory_leak")
			for doctype, name in (
				("Healthcare Practitioner", a.practitioner),
				("Company", a.company),
				("Clinic Account", a.company),
			):
				frappe.clear_document_cache(doctype, name)

	def test_entries_have_exactly_the_allow_listed_keys(self):
		a = self.f.A
		set_listing(a.company, "Keys Clinic", [(a.practitioner, 1)])
		entries = directory().public_entries()
		self.assertEqual(names(entries), ["Keys Clinic"])
		self.assertEqual(set(entries[0]), CLINIC_KEYS)
		self.assertEqual(len(entries[0]["providers"]), 1)
		self.assertEqual(set(entries[0]["providers"][0]), PROVIDER_KEYS)
		self.assertEqual(directory().CLINIC_KEYS, tuple(sorted(CLINIC_KEYS)))
		self.assertEqual(directory().PROVIDER_KEYS, tuple(sorted(PROVIDER_KEYS)))

	def test_guest_reads_no_directory_or_clinic_doctype(self):
		a = self.f.A
		set_listing(a.company, "Guest Clinic", [(a.practitioner, 1)])
		import frappe.client

		consent = frappe.get_all(CONSENT, filters={"company": a.company}, pluck="name")[0]
		for doctype, name in (
			(LISTING, a.company),
			(CONSENT, consent),
			("Healthcare Practitioner", a.practitioner),
			("Company", a.company),
		):
			with self.subTest(doctype=doctype):
				self.assertEqual(visible_names("Guest", doctype), [])
				self.assertEqual(reachable_paths("Guest", doctype, name), [])
				with as_user("Guest"), self.assertRaises(frappe.PermissionError):
					frappe.client.get(doctype, name)
		self.assertEqual(visible_names("Guest", PROVIDER), [])
		self.assertFalse(frappe.has_permission(LISTING, "read", user="Guest"))

	def test_published_text_is_escaped(self):
		a = self.f.A
		set_listing(a.company, "Escaped Clinic", location="<b>Lyon</b>")
		# Frappe's save sanitizer strips <script> from Data fields; write past it (as a data import or
		# a patch could) to show the template escapes on its own.
		frappe.db.set_value(LISTING, a.company, "display_name", "<script>alert('dir')</script>")
		directory().clear_cache()
		status, html = render()
		self.assertEqual(status, 200)
		self.assertNotIn("<script>alert('dir')</script>", html)
		self.assertNotIn("<b>Lyon</b>", html)
		self.assertIn("&lt;script&gt;", html)


# --- US2: Active and Trial only ----------------------------------------------------------------------


class TestLifecycle(DirectoryCase):
	def test_listed_exactly_in_trial_and_active(self):
		s = make_clinic_s()
		put_in(s.company, "Active")  # other modules may leave Clinic S in any status
		set_listing(s.company, "Clinic S Public", [(s.practitioner, 1)])
		try:
			# no cache drop between statuses: the status must be read live
			for status in STATUSES:
				with self.subTest(status=status):
					put_in(s.company, status)
					expected = status in LISTED_STATUSES
					entries = directory().public_entries()
					self.assertEqual("Clinic S Public" in names(entries), expected)
					self.assertEqual("Practitioner S" in provider_names(entries), expected)
					self.assertEqual("Clinic S Public" in render()[1], expected)
		finally:
			put_in(s.company, "Active")
			drop_listing(s.company)

	def test_a_company_that_is_not_a_clinic_is_not_listed(self):
		from clinic_network.tests.fixtures import make_company

		company = make_company("Directory Platform Co (Test)", "DPCT")  # no Clinic Account
		set_listing(company, "Not A Clinic")
		self.assertNotIn("Not A Clinic", names(directory().public_entries()))


# --- US1: opt-in per clinic and per provider ---------------------------------------------------------


class TestOptIn(DirectoryCase):
	def test_unlisted_clinic_is_absent(self):
		set_listing(self.f.A.company, "Hidden Clinic", [(self.f.A.practitioner, 1)], listed=0)
		self.assertNotIn("Hidden Clinic", names(directory().public_entries()))
		self.assertNotIn("Hidden Clinic", render()[1])

	def test_no_listing_no_entry(self):
		drop_listing(self.f.A.company)
		drop_listing(self.f.B.company)
		self.assertEqual(directory().public_entries(), [])
		self.assertEqual(render()[0], 200)

	def test_only_ticked_active_providers_are_shown(self):
		a = self.f.A
		frappe.db.set_value("Healthcare Practitioner", a.practitioner, "status", "Active")
		set_listing(a.company, "Opt-in Clinic", [(a.practitioner, 1), (self.a2, 0)])
		listed = provider_names(directory().public_entries())
		self.assertIn("Practitioner A", listed)
		self.assertNotIn("Directory Second A", listed)

		set_listing(a.company, "Opt-in Clinic", [(a.practitioner, 1), (self.a2, 1)])
		self.assertIn("Directory Second A", provider_names(directory().public_entries()))
		# disabling the practitioner (a normal save) removes them at once
		doc = frappe.get_doc("Healthcare Practitioner", self.a2)
		doc.status = "Disabled"
		doc.save()
		try:
			self.assertNotIn("Directory Second A", provider_names(directory().public_entries()))
			self.assertIn("Opt-in Clinic", names(directory().public_entries()))
		finally:
			doc.reload()
			doc.status = "Active"
			doc.save()

	def test_another_clinics_practitioner_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			set_listing(self.f.B.company, "Wrong Clinic", [(self.f.A.practitioner, 1)])

	def test_a_practitioner_moved_to_another_clinic_is_dropped(self):
		"""The build's own guard: a row whose practitioner no longer belongs to the listing's Company
		(changed behind validation) is not published."""
		a = self.f.A
		set_listing(a.company, "Guarded Clinic", [(self.a2, 1)])
		self.assertIn("Directory Second A", provider_names(directory().public_entries()))
		frappe.db.set_value("Healthcare Practitioner", self.a2, "company", self.f.B.company)
		try:
			directory().clear_cache()
			entries = directory().public_entries()
			self.assertIn("Guarded Clinic", names(entries))
			self.assertNotIn("Directory Second A", provider_names(entries))
		finally:
			frappe.db.set_value("Healthcare Practitioner", self.a2, "company", a.company)

	def test_a_practitioner_appears_once_per_listing(self):
		a = self.f.A
		with self.assertRaises(frappe.ValidationError):
			set_listing(a.company, "Twice", [(a.practitioner, 1), (a.practitioner, 0)])

	def test_booking_links_must_be_https(self):
		a = self.f.A
		for bad in (
			"javascript:alert(1)",
			"http://book.example.test",
			"book.example.test",
			"data:text/html,x",
		):
			with self.subTest(link=bad):
				with self.assertRaises(frappe.ValidationError):
					set_listing(a.company, "Links", booking_link=bad)
				with self.assertRaises(frappe.ValidationError):
					set_listing(
						a.company,
						"Links",
						[{"practitioner": a.practitioner, "listed": 1, "booking_link": bad}],
					)
		doc = set_listing(a.company, "Links", booking_link="https://book.example.test/a")
		self.assertEqual(doc.booking_link, "https://book.example.test/a")
		self.assertIn('href="https://book.example.test/a"', render()[1])

	def test_provider_values_fall_back_to_the_clinic(self):
		a = self.f.A
		frappe.db.set_value("Healthcare Practitioner", self.a2, "department", self.dept)
		set_listing(
			a.company,
			"Fallback Clinic",
			[
				{"practitioner": self.a2, "listed": 1},
				{
					"practitioner": a.practitioner,
					"listed": 1,
					"specialty": "Own Specialty",
					"location": "Own Town",
					"languages": "German",
					"virtual": 1,
					"booking_link": "https://own.example.test",
				},
			],
			specialty="Clinic Specialty",
			location="Clinic Town",
			languages="english,  French ,",
			booking_link="https://clinic.example.test",
		)
		self.assertEqual(frappe.get_doc(LISTING, a.company).providers[0].specialty, self.dept)  # visible
		[entry] = directory().public_entries()
		self.assertEqual(entry["languages"], ["English", "French"])
		self.assertFalse(entry["virtual"])
		by_name = {p["name"]: p for p in entry["providers"]}
		second = by_name["Directory Second A"]
		self.assertEqual(second["specialty"], self.dept)
		self.assertEqual(second["location"], "Clinic Town")
		self.assertEqual(second["languages"], ["English", "French"])
		self.assertEqual(second["booking_link"], "https://clinic.example.test")
		own = by_name["Practitioner A"]
		self.assertEqual(
			(own["specialty"], own["location"], own["languages"], own["virtual"], own["booking_link"]),
			("Own Specialty", "Own Town", ["German"], True, "https://own.example.test"),
		)

	def test_search_and_virtual_filters(self):
		set_listing(self.f.A.company, "Lakeside Rooms", location="Lakeside", virtual=0)
		set_listing(self.f.B.company, "Online Care", languages="Spanish", virtual=1)
		self.assertEqual(names(directory().public_entries(q="lakeSIDE")), ["Lakeside Rooms"])
		self.assertEqual(names(directory().public_entries(q="spanish")), ["Online Care"])
		self.assertEqual(names(directory().public_entries(virtual=True)), ["Online Care"])
		self.assertEqual(names(directory().public_entries()), ["Lakeside Rooms", "Online Care"])
		html = render(q="lakeside")[1]
		self.assertIn("Lakeside Rooms", html)
		self.assertNotIn("Online Care", html)

	def test_a_change_to_the_listing_shows_at_once(self):
		doc = set_listing(self.f.A.company, "Before Rename")
		self.assertIn("Before Rename", names(directory().public_entries()))
		doc.display_name = "After Rename"
		doc.save()
		self.assertEqual(names(directory().public_entries()), ["After Rename"])


# --- US1: the listing is the clinic's own record ----------------------------------------------------


class TestClinicAdmin(DirectoryCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.admin_a = make_user("directory-admin-a@clinic-a.test", [ADMIN_ROLE])
		grant_clinic(cls.admin_a, cls.f.A.company)
		tenancy.clear_membership_cache()

	def test_admin_edits_own_listing_and_never_another_clinics(self):
		set_listing(self.f.B.company, "B Listing", [(self.f.B.practitioner, 1)])
		drop_listing(self.f.A.company)
		with as_user(self.admin_a):
			own = frappe.get_doc(
				{"doctype": LISTING, "display_name": "A by its admin", "listed": 1, "providers": []}
			).insert()
			self.assertEqual(own.company, self.f.A.company)  # stamped from the clinic
			own.specialty = "Family therapy"
			own.save()
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(
					{"doctype": LISTING, "company": self.f.B.company, "display_name": "Into B"}
				).insert()
		self.assertEqual(reachable_paths(self.admin_a, LISTING, self.f.B.company), [])
		self.assertEqual(visible_names(self.admin_a, LISTING), [self.f.A.company])

	def test_admin_cant_list_another_clinics_practitioner(self):
		with as_user(self.admin_a):
			doc = frappe.get_doc(
				{
					"doctype": LISTING,
					"display_name": "A with B's practitioner",
					"listed": 1,
					"providers": [{"practitioner": self.f.B.practitioner, "listed": 1}],
				}
			)
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				doc.insert()

	def test_other_staff_cant_change_the_listing(self):
		self.assertFalse(frappe.has_permission(LISTING, "write", user=self.f.A.staff))
		self.assertTrue(frappe.has_permission(LISTING, "write", user=self.admin_a))


# --- US4: platform host only, end to end -------------------------------------------------------------


class TestPageEndToEnd(EndToEndCase):
	def request(self, method, path, host, **kwargs):
		with without_built_assets():
			return super().request(method, path, host, **kwargs)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.platform_domain = on_platform_domain()
		cls.platform_domain.start()
		set_listing(cls.f.A.company, "End To End Clinic", [(cls.f.A.practitioner, 1)])
		directory().clear_cache()
		frappe.db.commit()  # the test client runs on its own connection

	@classmethod
	def tearDownClass(cls):
		drop_listing(cls.f.A.company)
		frappe.db.commit()
		cls.platform_domain.stop()
		super().tearDownClass()

	def test_page_on_the_platform_host(self):
		response = self.request("get", "/directory", PLATFORM_HOST)
		self.assertEqual(response.status_code, 200)
		self.assertIn("End To End Clinic", response.get_data(as_text=True))

	def test_no_page_on_a_clinic_host_or_any_other_host(self):
		# a clinic's domain, and a host that is neither (an unverified custom domain pointed at us)
		for host in (self.f.A.domain, self.f.B.domain, "unverified-clinic.example.test"):
			with self.subTest(host=host):
				response = self.request("get", "/directory", host)
				self.assertEqual(response.status_code, 404)
				self.assertNotIn("End To End Clinic", response.get_data(as_text=True))

	def test_a_rebuild_reads_past_an_older_snapshot(self):
		"""REPEATABLE READ: a request that read anything before a withdrawal committed on another
		connection still sees the old data in its transaction. The rebuild must not: it starts a
		fresh snapshot after reading the generation."""
		from frappe.database import get_db

		conf = frappe.conf
		other = get_db(
			socket=conf.db_socket,
			host=conf.db_host,
			port=conf.db_port,
			user=conf.db_user or conf.db_name,
			password=conf.db_password,
			cur_db_name=conf.db_name,
		)
		[consent] = frappe.get_all(
			CONSENT, filters={"company": self.f.A.company, "status": "Given"}, pluck="name"
		)
		frappe.db.commit()  # nothing written in this transaction from here on
		try:
			self.assertIn("Practitioner A", provider_names(directory().public_entries()))
			# (in tests the rebuild's Cross Clinic Access Log row is written in this transaction; in
			# production it is queued)
			frappe.db.commit()
			frappe.db.sql("select name from `tabUser` limit 1")  # this request's snapshot starts here
			other.sql(f"update `tab{CONSENT}` set status='Withdrawn' where name=%s", consent)
			other.commit()  # the withdrawal commits elsewhere ...
			directory()._invalidate()  # ... and its after-commit hook bumps the generation
			self.assertNotIn("Practitioner A", provider_names(directory().public_entries()))
		finally:
			other.sql(f"update `tab{CONSENT}` set status='Given' where name=%s", consent)
			other.commit()
			other.close()
			directory()._invalidate()

	def test_no_rollback_while_commit_callbacks_are_queued(self):
		"""A rollback would drop them: keep the snapshot instead (as frappe.db.read_only())."""
		frappe.db.commit()
		calls = []
		frappe.db.after_commit.add(lambda: calls.append("ran"))
		with patch.object(frappe.db, "rollback") as rollback:
			directory()._fresh_snapshot()
		rollback.assert_not_called()
		frappe.db.commit()
		self.assertEqual(calls, ["ran"])
		with patch.object(frappe.db, "rollback") as rollback:
			self.assertTrue(directory()._fresh_snapshot())
		rollback.assert_called_once()

	def test_guest_rest_reads_return_nothing(self):
		for path in (
			f"/api/resource/{LISTING}",
			f"/api/resource/{LISTING}/{self.f.A.company}",
			f"/api/resource/Healthcare Practitioner/{self.f.A.practitioner}",
			"/api/resource/Healthcare Practitioner",
		):
			with self.subTest(path=path):
				response = self.request("get", path, PLATFORM_HOST)
				self.assertNotEqual(response.status_code, 200)
				body = response.get_data(as_text=True)
				self.assertNotIn("End To End Clinic", body)
				self.assertNotIn("Practitioner A", body)  # the listed provider's public name


# --- the website search index never holds a copy of the page ----------------------------------------


class TestNotInSearchIndex(DirectoryCase):
	"""Frappe's website search (`frappe.search.web_search`, allow_guest) indexes every `www/` page,
	rendered once as Guest with no clinic host, after each migrate. A copy there would outlive
	opt-out and lifecycle changes and answer on every host, so the page must not be a `www/` page."""

	def test_directory_is_not_a_static_page_to_index(self):
		from frappe.search.website_search import get_static_pages_from_all_apps

		routes = {r.strip("/") for r in get_static_pages_from_all_apps()}
		self.assertFalse({r for r in routes if r.startswith("directory")}, routes)


# --- FR-008: the practitioner's own consent ---------------------------------------------------------


class TestConsent(DirectoryCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.admin_a = make_user("directory-admin-a@clinic-a.test", [ADMIN_ROLE])
		grant_clinic(cls.admin_a, cls.f.A.company)
		cls.platform_sm = make_user("directory-sm@platform.test", ["System Manager"])
		tenancy.clear_membership_cache()

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Healthcare Practitioner", self.a2, {"status": "Active", "department": self.dept})

	def propose(self, consent=False, **row):
		return set_listing(
			self.f.A.company,
			"Consent Clinic",
			[{"practitioner": self.a2, "listed": 1, **row}],
			consent=consent,
		)

	def listed(self) -> list[str]:
		return provider_names(directory().public_entries())

	def test_no_consent_not_listed(self):
		self.propose()
		self.assertIn("Consent Clinic", names(directory().public_entries()))
		self.assertNotIn("Directory Second A", self.listed())
		self.assertNotIn("Directory Second A", render()[1])

	def test_consent_lists_and_is_recorded(self):
		self.propose(display_name="Dr Second")
		user = give_consent(self.a2, self.f.A.company)
		self.assertIn("Dr Second", self.listed())
		self.assertIn("Dr Second", render()[1])
		[consent] = frappe.get_all(CONSENT, filters={"practitioner": self.a2}, fields=["*"])
		self.assertEqual((consent.user, consent.status, consent.company), (user, "Given", self.f.A.company))
		self.assertTrue(consent.consented_on)
		self.assertEqual((consent.published_name, consent.published_specialty), ("Dr Second", self.dept))
		for shown in ("Dr Second", self.dept, "Consent Clinic", "withdraw"):
			self.assertIn(shown, consent.consent_text)

	def test_withdrawal_on_a_warm_cache_is_gone_at_once(self):
		self.propose()
		user = give_consent(self.a2, self.f.A.company)
		self.assertIn("Directory Second A", self.listed())  # the cache is warm now
		self.assertIn("Directory Second A", render()[1])
		self.assertEqual(withdraw_consent(user), {"withdrawn": 1})
		self.assertNotIn("Directory Second A", self.listed())  # no manual cache drop
		self.assertNotIn("Directory Second A", render()[1])
		[consent] = frappe.get_all(CONSENT, filters={"practitioner": self.a2}, fields=["*"])
		self.assertEqual((consent.status, consent.ended_by), ("Withdrawn", user))
		self.assertTrue(consent.ended_on)

	def test_withdrawal_works_while_the_clinic_is_suspended(self):
		s = make_clinic_s()
		put_in(s.company, "Active")  # other modules may leave Clinic S in any status
		set_listing(s.company, "Clinic S Public", [(s.practitioner, 1)])
		user = frappe.db.get_value("Healthcare Practitioner", s.practitioner, "user_id")
		try:
			put_in(s.company, "Suspended")
			self.assertEqual(withdraw_consent(user), {"withdrawn": 1})
			put_in(s.company, "Active")
			self.assertNotIn("Practitioner S", provider_names(directory().public_entries()))
		finally:
			put_in(s.company, "Active")
			drop_listing(s.company)

	def test_a_withdrawal_with_nothing_to_end_writes_no_log_row(self):
		self.propose()
		give_consent(self.a2, self.f.A.company)  # someone else's consent exists

		def rows():
			return frappe.db.count(
				"Cross Clinic Access Log", {"reason": ["like", "Directory: a practitioner withdraws%"]}
			)

		before = rows()
		for user in (self.f.platform, self.platform_sm, self.admin_a):
			with self.subTest(user=user):
				self.assertEqual(withdraw_consent(user), {"withdrawn": 0})
		self.assertEqual(rows(), before)
		self.assertIn("Directory Second A", self.listed())  # the practitioner's consent stands

	def test_the_clinic_admin_cant_consent(self):
		self.propose()
		practitioner_user(self.a2, self.f.A.company)  # linked to someone else
		with as_user(self.admin_a), self.assertRaises(frappe.PermissionError):
			agree()
		with as_user(self.admin_a), self.assertRaises(frappe.PermissionError):
			self.forge_consent()
		self.assertNotIn("Directory Second A", self.listed())

	def test_a_platform_system_manager_or_administrator_cant_consent(self):
		self.propose()
		practitioner_user(self.a2, self.f.A.company)
		self.assertEqual(tenancy.access(self.platform_sm)[0], tenancy.ALL)
		for user in (self.platform_sm, "Administrator"):
			with self.subTest(user=user):
				with as_user(user), self.assertRaises(frappe.PermissionError):
					agree()
				with as_user(user), self.assertRaises(frappe.PermissionError):
					self.forge_consent()
		self.assertNotIn("Directory Second A", self.listed())

	def forge_consent(self):
		frappe.get_doc(
			{
				"doctype": CONSENT,
				"company": self.f.A.company,
				"practitioner": self.a2,
				"user": frappe.db.get_value("Healthcare Practitioner", self.a2, "user_id"),
				"status": "Given",
				"consented_on": frappe.utils.now_datetime(),
				"published_name": "Directory Second A",
				"published_specialty": self.dept,
				"consent_text": "forged",
			}
		).insert()

	def test_nobody_can_edit_a_consent(self):
		self.propose()
		give_consent(self.a2, self.f.A.company)
		doc = frappe.get_doc(
			CONSENT, frappe.get_all(CONSENT, filters={"practitioner": self.a2}, pluck="name")[0]
		)
		doc.published_specialty = "Something else"
		with self.assertRaises(frappe.PermissionError):
			doc.save()  # as Administrator
		self.assertFalse(frappe.has_permission(CONSENT, "write", user=self.admin_a))
		self.assertFalse(frappe.has_permission(CONSENT, "create", user=self.admin_a))
		self.assertFalse(frappe.has_permission(CONSENT, "delete", user=self.admin_a))

	def test_a_practitioner_without_a_linked_user_cant_be_listed(self):
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", None)
		self.propose()
		self.assertNotIn("Directory Second A", self.listed())
		# a consent given while linked stops counting once the link is removed or moved
		user = give_consent(self.a2, self.f.A.company)
		self.assertIn("Directory Second A", self.listed())
		other = make_user("dir-other-account@practitioners.test", PRACTITIONER_ROLES)
		grant_clinic(other, self.f.A.company)
		for linked in (None, other):
			with self.subTest(linked=linked):
				doc = frappe.get_doc("Healthcare Practitioner", self.a2)
				doc.user_id = linked
				doc.save()  # a normal save drops the cache
				self.assertNotIn("Directory Second A", self.listed())
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", user)

	def test_the_consenting_user_must_be_staff_of_that_clinic_only(self):
		self.propose()
		user = give_consent(self.a2, self.f.A.company)
		self.assertIn("Directory Second A", self.listed())
		# now staff of two clinics: refused on save (tenancy.validate_user_permission), so written past
		# it, without document hooks (so the cache is dropped by hand)
		frappe.get_doc(
			{"doctype": "User Permission", "user": user, "allow": "Company", "for_value": self.f.B.company}
		).db_insert()
		try:
			tenancy.clear_membership_cache()
			directory().clear_cache()
			self.assertNotIn("Directory Second A", self.listed())
			with as_user(user), self.assertRaises(frappe.PermissionError):
				agree()
		finally:
			frappe.db.delete("User Permission", {"user": user, "for_value": self.f.B.company})
			tenancy.clear_membership_cache()

	def test_changing_the_name_or_specialty_needs_fresh_consent(self):
		listing = self.propose()
		user = give_consent(self.a2, self.f.A.company)
		self.assertIn("Directory Second A", self.listed())
		for field, value in (("specialty", "Addiction"), ("display_name", "Dr Renamed")):
			with self.subTest(field=field):
				listing.reload()
				listing.providers[0].set(field, value)
				listing.save()
				self.assertEqual(self.listed(), [])
				with as_user(user):
					self.assertFalse(directory().proposal_for().covered)
					agree()
				self.assertEqual(len(self.listed()), 1)
		statuses = frappe.get_all(CONSENT, filters={"practitioner": self.a2}, pluck="status")
		self.assertEqual(sorted(statuses), ["Given", "Superseded", "Superseded"])
		# the clinic's own location and languages are not covered: changing them asks for nothing
		listing.reload()
		listing.location = "Elsewhere"
		listing.save()
		self.assertEqual(directory().public_entries()[0]["providers"][0]["location"], "Elsewhere")

	def test_the_consent_page_on_the_clinic_host(self):
		self.propose()
		user = practitioner_user(self.a2, self.f.A.company)
		status, html = render(self.f.A.domain, "/directory-consent", user)
		self.assertEqual(status, 200)
		self.assertIn("I agree", html)
		self.assertIn("Directory Second A", html)
		self.assertEqual(render(PLATFORM_HOST, "/directory-consent", user)[0], 404)
		with as_user(user):
			agree()
		self.assertIn("Withdraw my consent", render(self.f.A.domain, "/directory-consent", user)[1])


class TestSupportAccessNeverConsents(support_tests.SupportAccessCase):
	"""A support account under a grant (card B3) has access class `clinic` on the clinic's platform
	subdomain, but it is no member and only reads: it never gives or withdraws a practitioner's
	consent, even when a clinic admin links a practitioner record to it. Real requests."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.linked = practitioner("Directory Support Linked A", cls.f.A.company, status="Active")
		set_listing(
			cls.f.A.company, "Support Clinic", [(cls.f.A.practitioner, 1), (cls.linked, 1)], consent=False
		)
		cls.staff_user = give_consent(cls.f.A.practitioner, cls.f.A.company)
		# a clinic admin could link a practitioner record to the support account
		frappe.db.set_value("Healthcare Practitioner", cls.linked, "user_id", cls.support)
		frappe.clear_document_cache("Healthcare Practitioner", cls.linked)
		frappe.db.commit()  # the test client runs on its own connection

	@classmethod
	def tearDownClass(cls):
		frappe.db.set_value("Healthcare Practitioner", cls.linked, "user_id", None)
		drop_listing(cls.f.A.company)
		support_tests.tearDownModule()  # grants, their audit rows, the subdomains (that module's own)
		super().tearDownClass()

	def setUp(self):
		super().setUp()
		self.live_grant("A")
		self.host = support_tests.SUBDOMAIN["A"]
		self.assertEqual(self.support_on(self.host), 200)  # the grant is live on this address

	def consents(self) -> list:
		frappe.db.commit()  # see what the requests committed
		return frappe.get_all(
			CONSENT,
			filters={"company": self.f.A.company},
			fields=["name", "practitioner", "user", "status"],
			order_by="name",
		)

	def test_a_support_account_cant_consent(self):
		before = self.consents()
		response = self.as_(
			self.support, "post", "/api/method/clinic_network.directory.give_consent", self.host
		)
		self.assertEqual(response.status_code, 403, response.data)
		self.assertEqual(self.consents(), before)
		self.assertNotIn(self.support, [c.user for c in self.consents()])
		with without_built_assets():
			page = self.as_(self.support, "get", "/directory-consent", self.host)
		self.assertNotIn("I agree", page.get_data(as_text=True))
		self.assertNotIn("Directory Support Linked A", page.get_data(as_text=True))

	def test_a_support_account_cant_withdraw_consent(self):
		before = self.consents()
		self.assertIn((self.staff_user, "Given"), [(c.user, c.status) for c in before])
		path = "/api/method/clinic_network.directory.withdraw_consent"
		response = self.as_(self.support, "post", path, self.host)
		self.assertEqual(response.status_code, 403, response.data)
		self.assertEqual(self.consents(), before)


# --- who may publish a clinic -------------------------------------------------------------------------


class TestWhoPublishes(DirectoryCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.admin_a = make_user("directory-admin-a@clinic-a.test", [ADMIN_ROLE])
		grant_clinic(cls.admin_a, cls.f.A.company)
		cls.platform_sm = make_user("directory-sm@platform.test", ["System Manager"])
		tenancy.clear_membership_cache()

	def test_only_the_clinics_own_admin_turns_listed_on(self):
		doc = set_listing(self.f.A.company, "Who Publishes", listed=0)
		for user in (self.platform_sm, "Administrator"):
			with self.subTest(user=user), as_user(user):
				doc.reload()
				doc.listed = 1
				with self.assertRaises(frappe.PermissionError):
					doc.save()
				with self.assertRaises(frappe.PermissionError):
					frappe.get_doc(
						{"doctype": LISTING, "company": self.f.B.company, "listed": 1, "display_name": "SM"}
					).insert()
		self.assertNotIn("Who Publishes", names(directory().public_entries()))
		with as_user(self.admin_a):
			doc.reload()
			doc.listed = 1
			doc.save()
		self.assertIn("Who Publishes", names(directory().public_entries()))
		# turning it off is always allowed, and editing a listed clinic isn't publishing it
		with as_user(self.platform_sm):
			doc.reload()
			doc.specialty = "Edited"
			doc.save()
			doc.listed = 0
			doc.save()
		self.assertNotIn("Who Publishes", names(directory().public_entries()))


# --- the cache: generation, lock, log ---------------------------------------------------------------


class TestCache(DirectoryCase):
	def test_a_rebuild_racing_a_withdrawal_is_never_served(self):
		"""Another worker's rebuild reads the data before a withdrawal commits and stores it after the
		withdrawal's after-commit invalidation: it carries the older generation and is not served."""
		a = self.f.A
		set_listing(a.company, "Race Clinic", [(self.a2, 1)])
		user = frappe.db.get_value("Healthcare Practitioner", self.a2, "user_id")
		stale = directory()._build()  # what the racing rebuild read, before the commit
		withdraw_consent(user)

		def racing_build():
			frappe.db.after_commit.run()  # the withdrawal commits while the rebuild runs
			return stale

		with patch.object(directory(), "_build", side_effect=racing_build):
			directory().public_entries()
		self.assertNotIn("Directory Second A", provider_names(directory().public_entries()))
		self.assertNotIn("Directory Second A", render()[1])

	def test_a_change_bumps_the_generation_after_commit(self):
		before = directory()._generation()
		directory().clear_cache()
		self.assertEqual(directory()._generation(), before + 1)
		self.assertIn(directory()._invalidate, list(frappe.db.after_commit._functions))
		frappe.db.after_commit.run()  # (also runs other queued drops: at least one more bump)
		self.assertGreater(directory()._generation(), before + 1)

	def test_rebuilds_run_under_the_lock(self):
		held = []
		real_build = directory()._build

		def build():
			held.append(frappe.cache.exists(directory().LOCK_KEY))
			return real_build()

		with patch.object(directory(), "_build", side_effect=build):
			directory().public_entries()
			directory().public_entries()  # warm: no second build
		self.assertEqual(held, [1])
		self.assertFalse(frappe.cache.exists(directory().LOCK_KEY))

	def test_a_guest_rebuild_writes_one_cross_clinic_access_log_row(self):
		set_listing(self.f.A.company, "Logged Clinic")

		def rows():
			return frappe.db.count(
				"Cross Clinic Access Log", {"user": "Guest", "reason": ["like", "Public directory%"]}
			)

		before = rows()
		directory().clear_cache()
		self.assertIn("Logged Clinic", render()[1])
		self.assertEqual(rows(), before + 1)
		render()  # warm cache: no rebuild, no row
		self.assertEqual(rows(), before + 1)


# --- the platform's own domain only -----------------------------------------------------------------


class TestHost(DirectoryCase):
	def test_only_on_the_configured_platform_domain(self):
		set_listing(self.f.A.company, "Host Clinic")
		self.assertEqual(render(PLATFORM_HOST)[0], 200)
		self.assertEqual(render(PLATFORM_HOST.upper() + ":443")[0], 200)
		for host in ("unverified-clinic.example.test", f"www.{PLATFORM_HOST}", self.f.A.domain):
			with self.subTest(host=host):
				status, html = render(host)
				self.assertEqual(status, 404)
				self.assertNotIn("Host Clinic", html)
		with on_platform_domain(""):  # not configured: nowhere
			self.assertEqual(render(PLATFORM_HOST)[0], 404)


# --- consents a practitioner may not know of are notified -------------------------------------------


class TestConsentNotice(DirectoryCase):
	"""The clinic sets Healthcare Practitioner.user_id, so an admin can relink a colleague's record to
	their own account and consent as it. Such consents (by a Clinic Admin account, or by an account
	linked in the last 30 days) are emailed to the practitioner's own address and the other admins."""

	OWN_EMAIL = "second-a-own-address@practitioners.test"

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.admin_a = make_user("directory-admin-a@clinic-a.test", [ADMIN_ROLE])
		cls.other_admin_a = make_user("directory-other-admin-a@clinic-a.test", [ADMIN_ROLE])
		cls.admin_b = make_user("directory-admin-b@clinic-b.test", [ADMIN_ROLE])
		grant_clinic(cls.admin_a, cls.f.A.company)
		grant_clinic(cls.other_admin_a, cls.f.A.company)
		grant_clinic(cls.admin_b, cls.f.B.company)
		tenancy.clear_membership_cache()

	def setUp(self):
		super().setUp()
		frappe.db.set_value(
			"Healthcare Practitioner",
			self.a2,
			{"status": "Active", "department": self.dept, "email_id": self.OWN_EMAIL, "user_id": None},
		)
		set_listing(self.f.A.company, "Notice Clinic", [(self.a2, 1)], consent=False)
		self.sent = []
		patcher = patch("frappe.sendmail", side_effect=lambda **kw: self.sent.append(kw))
		patcher.start()
		self.addCleanup(patcher.stop)

	def consent(self):
		return frappe.get_all(CONSENT, filters={"practitioner": self.a2, "status": "Given"}, fields=["*"])[0]

	def admins_of_a(self, besides: str | None = None) -> list[str]:
		"""Clinic A's enabled Clinic Admins (other test modules commit admins of their own), less one."""
		members = frappe.get_all(
			"User Permission", filters={"allow": "Company", "for_value": self.f.A.company}, pluck="user"
		)
		admins = frappe.get_all(
			"Has Role",
			filters={"role": ADMIN_ROLE, "parenttype": "User", "parent": ["in", members]},
			pluck="parent",
		)
		enabled = frappe.get_all("User", filters={"name": ["in", admins], "enabled": 1}, pluck="name")
		self.assertIn(self.other_admin_a, enabled)
		return sorted(set(enabled) - {besides})

	def test_an_admin_who_relinks_a_practitioner_to_themselves_is_notified(self):
		doc = frappe.get_doc("Healthcare Practitioner", self.a2)
		doc.user_id = self.admin_a  # a normal save: leaves a Version
		doc.save()
		with as_user(self.admin_a):
			agree()  # it works: the account is the linked one
		self.assertIn("Directory Second A", provider_names(directory().public_entries()))
		consent = self.consent()
		self.assertEqual((consent.user, consent.by_clinic_admin), (self.admin_a, 1))
		self.assertTrue(consent.user_linked_on)
		[mail] = self.sent
		self.assertEqual(
			sorted(mail["recipients"]), sorted([self.OWN_EMAIL, *self.admins_of_a(self.admin_a)])
		)
		self.assertNotIn(self.admin_b, mail["recipients"])  # another clinic's admin is never told
		self.assertIn(self.admin_a, mail["message"])
		self.assertEqual(consent.notified.splitlines(), mail["recipients"])
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", None)

	def test_the_previously_linked_account_is_told_too(self):
		"""A clinic's only admin can point the practitioner's contact address at themselves before
		relinking; the account that was linked before is told at its own address."""
		previous = practitioner_user(self.a2, self.f.A.company)
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", None)
		doc = frappe.get_doc("Healthcare Practitioner", self.a2)
		doc.user_id = previous
		doc.save(ignore_version=False)  # linked through a normal save: a Version
		frappe.db.set_value("Healthcare Practitioner", self.a2, "email_id", self.admin_a)
		doc.reload()
		doc.user_id = self.admin_a
		doc.save(ignore_version=False)  # relinked to the admin: a Version with the previous account
		with as_user(self.admin_a):
			agree()
		[mail] = self.sent
		self.assertIn(previous, mail["recipients"])
		self.assertIn(self.admin_a, mail["recipients"])  # the (changed) address on file
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", None)

	def test_a_recently_linked_account_is_notified(self):
		doc = frappe.get_doc("Healthcare Practitioner", self.a2)
		doc.user_id = practitioner_user(self.a2, self.f.A.company)
		frappe.db.set_value("Healthcare Practitioner", self.a2, "user_id", None)
		doc.reload()
		doc.user_id = f"dir-{frappe.scrub(self.a2)}@practitioners.test"
		doc.save(ignore_version=False)
		with as_user(doc.user_id):
			agree()
		consent = self.consent()
		self.assertEqual(consent.by_clinic_admin, 0)
		self.assertGreater(consent.user_linked_on, frappe.utils.add_days(frappe.utils.now_datetime(), -1))
		[mail] = self.sent
		self.assertEqual(sorted(mail["recipients"]), sorted([self.OWN_EMAIL, *self.admins_of_a()]))
		self.assertNotIn(self.admin_b, mail["recipients"])

	def test_an_account_linked_long_ago_is_not_notified(self):
		frappe.db.delete("Version", {"ref_doctype": "Healthcare Practitioner", "docname": self.a2})
		user = practitioner_user(self.a2, self.f.A.company)  # no Version: reads as the record's creation
		old = frappe.utils.add_days(frappe.utils.now_datetime(), -60)
		creation = frappe.db.get_value("Healthcare Practitioner", self.a2, "creation")
		frappe.db.set_value("Healthcare Practitioner", self.a2, "creation", old, update_modified=False)
		try:
			with as_user(user):
				agree()
		finally:
			frappe.db.set_value(
				"Healthcare Practitioner", self.a2, "creation", creation, update_modified=False
			)
		consent = self.consent()
		self.assertEqual((consent.by_clinic_admin, consent.notified), (0, None))
		self.assertEqual(self.sent, [])

	def test_the_clinic_admin_reads_its_own_clinics_consents(self):
		give_consent(self.a2, self.f.A.company)
		name = self.consent().name
		self.assertTrue(frappe.has_permission(CONSENT, "read", doc=name, user=self.admin_a))
		self.assertIn(name, visible_names(self.admin_a, CONSENT))
		self.assertEqual(visible_names(self.admin_b, CONSENT), [])
		self.assertEqual(reachable_paths(self.admin_b, CONSENT, name), [])
		self.assertFalse(frappe.has_permission(CONSENT, "write", doc=name, user=self.admin_a))
