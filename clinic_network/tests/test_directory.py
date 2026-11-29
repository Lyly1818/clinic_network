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
from clinic_network.tests.fixtures import _get_or_insert, grant_clinic, make_two_clinics, make_user
from clinic_network.tests.harness import reachable_paths, visible_names
from clinic_network.tests.suspension_harness import STATUSES, as_user, make_clinic_s, put_in
from clinic_network.tests.test_tenancy import EndToEndCase

LISTING = "Clinic Directory Listing"
PROVIDER = "Clinic Directory Provider"
ADMIN_ROLE = "Clinic Admin"
PLATFORM_HOST = "platform.test"  # no Clinic Domain: the platform's address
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


def set_listing(company: str, display_name: str, providers=(), listed: int = 1, **values):
	"""Replace the clinic's listing (as Administrator). `providers`: (practitioner, listed) pairs
	or dicts of row values."""
	frappe.db.delete(PROVIDER, {"parent": company, "parenttype": LISTING})
	frappe.db.delete(LISTING, {"company": company})
	rows = [p if isinstance(p, dict) else {"practitioner": p[0], "listed": p[1]} for p in providers]
	doc = frappe.get_doc(
		{
			"doctype": LISTING,
			"company": company,
			"listed": listed,
			"display_name": display_name,
			"providers": rows,
			**values,
		}
	).insert()
	return doc


def drop_listing(company: str):
	frappe.db.delete(PROVIDER, {"parent": company, "parenttype": LISTING})
	frappe.db.delete(LISTING, {"company": company})
	directory().clear_cache()


def without_built_assets():
	"""CI installs with --skip-assets, so Frappe's page head can't render any web page (no
	assets.json); as in test_provisioning_e2e. Production always has built assets."""
	return patch("frappe.utils.get_assets_json", return_value={})


def render(host: str = PLATFORM_HOST, **query) -> tuple[int, str]:
	"""GET /directory as Guest on `host`, in-process (same transaction as the test)."""
	from frappe.website.serve import get_response

	previous = getattr(frappe.local, "request", None), frappe.local.form_dict
	with as_user("Guest"), without_built_assets():
		set_request(method="GET", path="/directory", headers={"Host": host}, query_string=query)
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
				keep={"practitioner_name", "department", "status", "company", "naming_series"},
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

		for doctype, name in (
			(LISTING, a.company),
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
		set_listing(cls.f.A.company, "End To End Clinic", [(cls.f.A.practitioner, 1)])
		directory().clear_cache()
		frappe.db.commit()  # the test client runs on its own connection

	@classmethod
	def tearDownClass(cls):
		drop_listing(cls.f.A.company)
		frappe.db.commit()
		super().tearDownClass()

	def test_page_on_the_platform_host(self):
		response = self.request("get", "/directory", PLATFORM_HOST)
		self.assertEqual(response.status_code, 200)
		self.assertIn("End To End Clinic", response.get_data(as_text=True))

	def test_no_page_on_a_clinic_host(self):
		for host in (self.f.A.domain, self.f.B.domain):
			with self.subTest(host=host):
				response = self.request("get", "/directory", host)
				self.assertEqual(response.status_code, 404)
				self.assertNotIn("End To End Clinic", response.get_data(as_text=True))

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
