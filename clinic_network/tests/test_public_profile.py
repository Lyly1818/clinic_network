"""A2: public therapist profiles (specs/035-public-profile; spec 3.5, 2). The Guest endpoints
`directory.list_therapists`, `get_therapist` and `therapist_photo` are new Guest reads of clinic
data, so these tests try to make them leak, publish what wasn't consented to, or answer off the
platform domain.

Synthetic data only. The expected keys are copied from the spec, not imported.
"""

import base64
import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, set_request, today

from clinic_network import tenancy
from clinic_network.tests.fixtures import grant_clinic, make_user
from clinic_network.tests.suspension_harness import STATUSES, as_user, put_in
from clinic_network.tests.test_directory import (
	ADMIN_ROLE,
	CONSENT,
	LISTING,
	MARKED_TYPES,
	PLATFORM_HOST,
	DirectoryCase,
	agree,
	directory,
	give_consent,
	practitioner,
	practitioner_user,
	render,
	set_listing,
	withdraw_consent,
)

THERAPIST_KEYS = {
	"id",
	"slug",
	"full_name",
	"title",
	"kind",
	"approach",
	"specialities",
	"languages",
	"city",
	"country",
	"formats",
	"years_experience",
	"styles",
	"quote",
	"instant_booking",
	"free_consult",
	"is_sample",
	"presence",
	"therapist_licences",
	"licences",
	"services",
	"availability_rules",
	"availability_exceptions",
	"bio",
	"photo",
	"accepts_new_clients",
	"booking_link",
	"clinic_name",
}
PROFILE_KEYS = {"approach_name", "approach_why", "also_helps_with", "methods", "care_types", "ages"}
SERVICE_KEYS = {"id", "name", "minutes", "format", "sessions_count", "price_minor", "currency", "active"}
LICENCE_KEYS = {"country", "regulator", "number", "expires_at"}
GUEST_IP = "203.0.113.7"

# 1x1 images, the three formats a photo may be
PNG = base64.b64decode(
	"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

# What a row needs to be published as a therapist (the web client's shape)
SHAPE = {
	"title": "Clinical psychologist",
	"kind": "psychologist",
	"years_experience": 7,
	"virtual": 1,
}


@contextmanager
def guest_request(host: str = PLATFORM_HOST, ip: str = GUEST_IP):
	"""A Guest GET on `host`, in-process (same transaction as the test)."""
	previous = getattr(frappe.local, "request", None), frappe.local.form_dict
	previous_ip = getattr(frappe.local, "request_ip", None)
	with as_user("Guest"):
		set_request(
			method="GET", path="/api/method/clinic_network.directory.list_therapists", headers={"Host": host}
		)
		frappe.local.request_ip = ip
		tenancy.resolve_clinic()
		try:
			yield
		finally:
			frappe.local.request, frappe.local.form_dict = previous
			frappe.local.request_ip = previous_ip
			frappe.local.clinic_company = None


def therapists(host: str = PLATFORM_HOST) -> list[dict]:
	with guest_request(host):
		return directory().list_therapists()


def therapist(slug: str, host: str = PLATFORM_HOST) -> dict | None:
	with guest_request(host):
		return directory().get_therapist(slug)


def photo(slug: str, host: str = PLATFORM_HOST):
	"""(content type, bytes) as the photo route answers, or None for its 404."""
	with guest_request(host):
		frappe.local.response = frappe._dict()
		try:
			directory().therapist_photo(slug)
		except frappe.DoesNotExistError:
			return None
		return frappe.local.response.content_type, frappe.local.response.filecontent


def slugs(host: str = PLATFORM_HOST) -> list[str]:
	return [t["slug"] for t in therapists(host)]


def attach(company: str, content: bytes, name: str = "photo.png") -> str:
	"""A file attached to the clinic's listing, as the form's upload makes it (private)."""
	return (
		frappe.get_doc(
			{
				"doctype": "File",
				"file_name": name,
				"content": content,
				"attached_to_doctype": LISTING,
				"attached_to_name": company,
			}
		)
		.insert()
		.file_url
	)


class ProfileCase(DirectoryCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.b2 = practitioner("Directory Second B", cls.f.B.company, department=cls.dept)

	def setUp(self):
		super().setUp()
		frappe.db.set_value("Healthcare Practitioner", self.a2, {"status": "Active", "department": self.dept})
		frappe.cache.delete_keys("rl:clinic_network.directory")

	def publish(self, consent=True, row=None, **listing):
		"""Clinic A lists a2 as `amira-k`, with one session type and one licence."""
		values = {
			"country": "ZA",
			"currency": "ZAR",
			"languages": "English, Afrikaans",
			"location": "Cape Town",
			"session_types": [
				{"practitioner": self.a2, "session_name": "Individual session", "minutes": 50, "price": 850},
			],
			"licences": [
				{"practitioner": self.a2, "country": "ZA", "regulator": "HPCSA", "number": "PS 0123456"},
			],
			**listing,
		}
		provider = {
			"practitioner": self.a2,
			"listed": 1,
			"display_name": "Amira K",
			"slug": "amira-k",
			"bio": "I work with adults living with anxiety.",
			"approach": "Warm and practical",
			"specialities": "anxiety, grief",
			"styles": "CBT",
			"quote": "Small steps count.",
			"approach_name": "CBT",
			**SHAPE,
			**(row or {}),
		}
		return set_listing(self.f.A.company, "Profile Clinic", [provider], consent=consent, **values)

	def edit(self, row=None, **listing):
		"""The clinic edits its listing (as Administrator: who edits doesn't matter here)."""
		doc = frappe.get_doc(LISTING, self.f.A.company)
		doc.update(listing)
		doc.providers[0].update(row or {})
		doc.save()
		return doc


# --- the shape the web client reads ----------------------------------------------------------------


class TestShape(ProfileCase):
	def test_a_published_therapist_has_exactly_the_keys(self):
		self.publish()
		[entry] = therapists()
		self.assertEqual(set(entry), THERAPIST_KEYS)
		self.assertEqual(directory().THERAPIST_KEYS, tuple(sorted(THERAPIST_KEYS)))
		profile = therapist("amira-k")
		self.assertEqual(set(profile), THERAPIST_KEYS | PROFILE_KEYS)
		self.assertEqual(directory().PROFILE_KEYS, tuple(sorted(PROFILE_KEYS)))
		self.assertEqual(set(profile["services"][0]), SERVICE_KEYS)
		self.assertEqual(set(profile["licences"][0]), LICENCE_KEYS)

	def test_values_are_mapped_to_the_web_clients_names(self):
		self.publish(row={"in_person": 1, "free_consult": 1, "accepts_new_clients": 1})
		t = therapist("amira-k")
		self.assertEqual((t["id"], t["slug"], t["full_name"]), ("amira-k", "amira-k", "Amira K"))
		self.assertEqual(
			(t["title"], t["kind"], t["years_experience"]), ("Clinical psychologist", "psychologist", 7)
		)
		self.assertEqual(t["formats"], ["virtual", "in_person"])
		self.assertEqual((t["city"], t["country"]), ("Cape Town", "ZA"))
		self.assertEqual(t["languages"], ["English", "Afrikaans"])
		self.assertEqual(t["specialities"], ["Anxiety", "Grief"])
		self.assertEqual(t["styles"], ["CBT"])
		self.assertEqual((t["quote"], t["approach"]), ("Small steps count.", "Warm and practical"))
		self.assertEqual(t["bio"], "I work with adults living with anxiety.")
		self.assertEqual(
			(t["free_consult"], t["instant_booking"], t["accepts_new_clients"]), (True, False, True)
		)
		self.assertEqual((t["is_sample"], t["presence"]), (False, {"live": False}))
		self.assertEqual((t["availability_rules"], t["availability_exceptions"]), ([], []))
		self.assertEqual((t["clinic_name"], t["photo"]), ("Profile Clinic", None))
		self.assertEqual(t["approach_name"], "CBT")
		self.assertEqual(t["care_types"], "")
		[service] = t["services"]
		self.assertEqual(
			{
				k: service[k]
				for k in ("name", "minutes", "format", "sessions_count", "price_minor", "currency", "active")
			},
			{
				"name": "Individual session",
				"minutes": 50,
				"format": None,
				"sessions_count": 1,
				"price_minor": 85000,
				"currency": "ZAR",
				"active": True,
			},
		)
		self.assertEqual(
			t["licences"],
			[{"country": "ZA", "regulator": "HPCSA", "number": "PS 0123456", "expires_at": None}],
		)
		self.assertEqual(t["therapist_licences"], [{"country": "ZA", "number": "PS 0123456"}])
		# the list carries the same therapist without the profile text
		[listed] = therapists()
		self.assertEqual({k: listed[k] for k in THERAPIST_KEYS}, {k: t[k] for k in THERAPIST_KEYS})

	def test_only_active_services_and_unexpired_licences(self):
		self.publish(
			session_types=[
				{"practitioner": self.a2, "session_name": "Current", "minutes": 50, "price": 850},
				{"practitioner": self.a2, "session_name": "Retired", "minutes": 50, "active": 0},
			],
			licences=[
				{
					"practitioner": self.a2,
					"country": "ZA",
					"number": "OLD",
					"expires_on": add_days(today(), -1),
				},
				{"practitioner": self.a2, "country": "ZA", "number": "TODAY", "expires_on": today()},
				{"practitioner": self.a2, "country": "GB", "number": "OPEN"},
			],
		)
		t = therapist("amira-k")
		self.assertEqual([s["name"] for s in t["services"]], ["Current"])
		self.assertEqual(sorted(l["number"] for l in t["licences"]), ["OPEN", "TODAY"])

	def test_another_providers_rows_stay_with_them(self):
		self.publish()
		frappe.db.set_value("Healthcare Practitioner", self.f.A.practitioner, "status", "Active")
		doc = frappe.get_doc(LISTING, self.f.A.company)
		doc.append(
			"providers", {"practitioner": self.f.A.practitioner, "listed": 1, "slug": "other-one", **SHAPE}
		)
		doc.append(
			"session_types",
			{
				"practitioner": self.f.A.practitioner,
				"session_name": "Other's session",
				"minutes": 30,
				"price": 1,
			},
		)
		doc.append("licences", {"practitioner": self.f.A.practitioner, "country": "ZA", "number": "OTHER"})
		doc.save()
		give_consent(self.f.A.practitioner, self.f.A.company)
		self.assertEqual(sorted(slugs()), ["amira-k", "other-one"])
		mine = therapist("amira-k")
		self.assertEqual([s["name"] for s in mine["services"]], ["Individual session"])
		self.assertEqual([l["number"] for l in mine["licences"]], ["PS 0123456"])

	def test_unknown_and_unpublished_answer_the_same(self):
		self.publish(consent=False)
		self.assertIsNone(therapist("amira-k"))
		self.assertIsNone(therapist("nobody-here"))
		self.assertIsNone(therapist(""))


# --- only what was consented to, only while it is -------------------------------------------------


class TestPublishedOnly(ProfileCase):
	def test_without_consent_nothing(self):
		self.publish(consent=False)
		self.assertEqual(slugs(), [])
		self.assertIsNone(therapist("amira-k"))

	def test_withdrawal_takes_it_out_at_once(self):
		self.publish()
		self.assertEqual(slugs(), ["amira-k"])  # warm cache
		user = frappe.db.get_value("Healthcare Practitioner", self.a2, "user_id")
		withdraw_consent(user)
		self.assertEqual(slugs(), [])
		self.assertIsNone(therapist("amira-k"))

	def test_a_row_without_a_slug_stays_off(self):
		self.publish(row={"slug": None})
		self.assertEqual(slugs(), [])

	def test_only_in_trial_and_active(self):
		self.publish()
		try:
			for status in STATUSES:  # no cache drop between statuses: the status is read live
				shown = status in {"Trial", "Active"}
				with self.subTest(status=status):
					put_in(self.f.A.company, status)
					self.assertEqual(slugs(), ["amira-k"] if shown else [])
					self.assertEqual(therapist("amira-k") is not None, shown)
		finally:
			put_in(self.f.A.company, "Active")

	def test_an_inactive_practitioner_stays_off(self):
		self.publish()
		frappe.db.set_value("Healthcare Practitioner", self.a2, "status", "Inactive")
		directory().clear_cache()
		self.assertEqual(slugs(), [])


class TestConsentCoversTheProfile(ProfileCase):
	def test_a_changed_personal_field_needs_fresh_consent(self):
		for field, value in (
			("bio", "Something new."),
			("title", "Counselling psychologist"),
			("kind", "couples"),
			("years_experience", 8),
			("approach", "Different"),
			("specialities", "Anxiety, Trauma"),
			("styles", "ACT"),
			("quote", "Other words."),
			("care_types", "Individual"),
		):
			with self.subTest(field=field):
				self.publish()
				self.assertEqual(slugs(), ["amira-k"])
				self.edit(row={field: value})
				self.assertEqual(slugs(), [])
				give_consent(self.a2, self.f.A.company)
				self.assertEqual(slugs(), ["amira-k"])

	def test_a_changed_licence_needs_fresh_consent(self):
		self.publish()
		doc = frappe.get_doc(LISTING, self.f.A.company)
		doc.licences[0].number = "PS 9999999"
		doc.save()
		self.assertEqual(slugs(), [])
		give_consent(self.a2, self.f.A.company)
		self.assertEqual(therapist("amira-k")["licences"][0]["number"], "PS 9999999")

	def test_the_clinics_own_settings_dont(self):
		self.publish()
		doc = self.edit(
			row={"slug": "amira-k-cpt", "in_person": 1, "free_consult": 1, "accepts_new_clients": 1},
			location="Stellenbosch",
			languages="English",
		)
		doc.session_types[0].price = 900
		doc.save()
		self.assertEqual(slugs(), ["amira-k-cpt"])
		self.assertEqual(therapist("amira-k-cpt")["services"][0]["price_minor"], 90000)

	def test_the_consent_records_and_shows_the_profile(self):
		self.publish()
		[consent] = frappe.get_all(
			CONSENT, filters={"practitioner": self.a2, "status": "Given"}, fields=["*"]
		)
		profile = json.loads(consent.published_profile)
		self.assertEqual(profile["bio"], "I work with adults living with anxiety.")
		self.assertEqual(
			profile["licences"],
			[{"country": "ZA", "expires_on": None, "number": "PS 0123456", "regulator": "HPCSA"}],
		)
		for shown in (
			"I work with adults living with anxiety.",
			"Clinical psychologist",
			"PS 0123456",
			"HPCSA",
		):
			self.assertIn(shown, consent.consent_text)

	def test_a_field_added_later_doesnt_void_the_consents(self):
		"""Profiles are compared field by field: a key one side lacks reads as empty."""
		self.publish()
		name = frappe.db.get_value(CONSENT, {"practitioner": self.a2, "status": "Given"})
		profile = json.loads(frappe.db.get_value(CONSENT, name, "published_profile"))
		del profile["ages"]  # empty on the row
		profile["a_later_field"] = None
		frappe.db.set_value(CONSENT, name, "published_profile", json.dumps(profile))
		directory().clear_cache()
		self.assertEqual(slugs(), ["amira-k"])
		profile["bio"] = "Not what the row says."
		frappe.db.set_value(CONSENT, name, "published_profile", json.dumps(profile))
		directory().clear_cache()
		self.assertEqual(slugs(), [])

	def test_a_consent_from_before_profiles_covers_an_empty_profile(self):
		"""Today's listings stay published: their consents have no published_profile."""
		set_listing(self.f.A.company, "Old Clinic", [{"practitioner": self.a2, "listed": 1}])
		frappe.db.set_value(CONSENT, {"practitioner": self.a2, "status": "Given"}, "published_profile", None)
		directory().clear_cache()
		self.assertIn(
			"Directory Second A", [p["name"] for e in directory().public_entries() for p in e["providers"]]
		)
		self.edit(row={"bio": "Now with a bio."})
		self.assertNotIn(
			"Directory Second A", [p["name"] for e in directory().public_entries() for p in e["providers"]]
		)


# --- what the practitioner reads before consenting ----------------------------------------------------


def proposal_photo(user: str):
	"""The consent page's photo route as `user`: the bytes, or None for its 404."""
	with as_user(user):
		frappe.local.response = frappe._dict()
		try:
			directory().proposal_photo()
		except frappe.DoesNotExistError:
			return None
		return frappe.local.response.filecontent


class TestConsentPage(ProfileCase):
	def test_a_consent_is_recorded_only_for_what_was_read(self):
		self.publish(consent=False)
		user = practitioner_user(self.a2, self.f.A.company)
		with as_user(user):
			read = directory().proposal_for().digest
		self.edit(row={"bio": "Changed while the page was open."})
		with as_user(user):
			for digest in (read, None, ""):
				with self.subTest(digest=digest), self.assertRaises(frappe.ValidationError):
					directory().give_consent(digest)
		self.assertFalse(frappe.db.exists(CONSENT, {"practitioner": self.a2, "status": "Given"}))
		with as_user(user):
			agree()  # read again, then agreed
		[consent] = frappe.get_all(
			CONSENT, filters={"practitioner": self.a2, "status": "Given"}, pluck="published_profile"
		)
		self.assertEqual(json.loads(consent)["bio"], "Changed while the page was open.")

	def test_the_practitioner_sees_the_photo_they_consent_to(self):
		self.publish(consent=False)
		self.edit(row={"photo": attach(self.f.A.company, PNG)})
		user = practitioner_user(self.a2, self.f.A.company)
		self.assertEqual(proposal_photo(user), PNG)
		status, html = render(self.f.A.domain, "/directory-consent", user)
		self.assertEqual(status, 200)
		self.assertIn("/api/method/clinic_network.directory.proposal_photo?v=", html)
		self.assertIn('data-digest="', html)
		admin = make_user("profile-page-admin-a@clinic-a.test", [ADMIN_ROLE])
		grant_clinic(admin, self.f.A.company)
		for other in ("Guest", "Administrator", admin):
			with self.subTest(user=other):
				self.assertIsNone(proposal_photo(other))

	def test_the_text_lists_the_clinics_settings(self):
		self.publish(consent=False, row={"free_consult": 1})
		with as_user(practitioner_user(self.a2, self.f.A.company)):
			text = directory().proposal_for().consent_text
		for shown in (
			"Profile address: amira-k",
			"Country: ZA",
			"Free consultation: Yes",
			"Session: Individual session, 50 minutes, 850.00 ZAR",
			"may change it without asking me again",
		):
			self.assertIn(shown, text)


# --- what a row must hold ----------------------------------------------------------------------------


class TestValidation(ProfileCase):
	def test_slug_format(self):
		for slug in ("Amira", "a", "amira_k", "amira--k", "-amira", "amira-", "a" * 61, "amira k"):
			with self.subTest(slug=slug), self.assertRaises(frappe.ValidationError):
				self.publish(row={"slug": slug})

	def test_a_slug_is_unique_across_clinics_without_naming_the_other(self):
		self.publish()
		frappe.db.set_value("Healthcare Practitioner", self.b2, "status", "Active")
		with self.assertRaises(frappe.ValidationError) as caught:
			set_listing(
				self.f.B.company,
				"Other Clinic",
				[{"practitioner": self.b2, "listed": 1, "slug": "amira-k", **SHAPE}],
				consent=False,
				country="ZA",
			)
		message = str(caught.exception)
		self.assertIn("amira-k", message)
		for secret in (self.f.A.company, "Profile Clinic", "Amira"):
			self.assertNotIn(secret, message.replace("amira-k", ""))

	def test_a_slug_needs_the_shape(self):
		for missing in ("title", "kind", "years_experience"):
			with self.subTest(missing=missing), self.assertRaises(frappe.ValidationError):
				self.publish(row={missing: None})
		with self.assertRaises(frappe.ValidationError):
			self.publish(row={"virtual": 0, "in_person": 0})
		with self.assertRaises(frappe.ValidationError):
			self.publish(country=None)
		for country in ("ZAF", "Z1", "South Africa"):
			with self.subTest(country=country), self.assertRaises(frappe.ValidationError):
				self.publish(country=country)

	def test_lengths(self):
		with self.assertRaises(frappe.ValidationError):
			self.publish(row={"bio": "x" * 601})
		with self.assertRaises(frappe.ValidationError):
			self.publish(row={"quote": "x" * 281})

	def test_session_types_and_licences_name_a_provider_of_the_listing(self):
		frappe.db.set_value("Healthcare Practitioner", self.f.A.practitioner, "status", "Active")
		with self.assertRaises(frappe.ValidationError):
			self.publish(
				session_types=[{"practitioner": self.f.A.practitioner, "session_name": "X", "minutes": 50}]
			)
		with self.assertRaises(frappe.ValidationError):
			self.publish(licences=[{"practitioner": self.f.A.practitioner, "country": "ZA", "number": "X"}])

	def test_session_type_values(self):
		for bad in ({"minutes": 0}, {"sessions_count": 0}, {"price": -1}):
			with self.subTest(bad=bad), self.assertRaises(frappe.ValidationError):
				self.publish(
					session_types=[{"practitioner": self.a2, "session_name": "X", "minutes": 50, **bad}]
				)
		# a price is in the listing's currency (Frappe fills an empty one with the site's default)
		doc = self.publish(currency="ZAR")
		self.assertEqual(doc.session_types[0].currency, "ZAR")

	def test_another_clinics_practitioner_is_refused(self):
		"""Refused as any practitioner who isn't a provider of the listing: nothing about them is read."""
		with self.assertRaises(frappe.ValidationError):
			self.publish(session_types=[{"practitioner": self.b2, "session_name": "X", "minutes": 50}])


# --- the photo --------------------------------------------------------------------------------------


class TestPhoto(ProfileCase):
	def test_a_published_photo_is_served_inline(self):
		self.publish(consent=False)
		url = attach(self.f.A.company, PNG)
		self.assertTrue(url.startswith("/private/files/"))  # a clinic file stays private
		self.edit(row={"photo": url})
		give_consent(self.a2, self.f.A.company)
		t = therapist("amira-k")
		self.assertTrue(
			t["photo"].startswith("/api/method/clinic_network.directory.therapist_photo?slug=amira-k")
		)
		self.assertNotIn("private", t["photo"])
		self.assertEqual(photo("amira-k"), ("image/png", PNG))

	def test_no_photo_for_an_unpublished_or_unknown_slug(self):
		self.publish(consent=False)
		self.edit(row={"photo": attach(self.f.A.company, PNG)})
		self.assertIsNone(photo("amira-k"))
		self.assertIsNone(photo("nobody-here"))
		give_consent(self.a2, self.f.A.company)
		self.assertIsNotNone(photo("amira-k"))
		self.assertIsNone(photo("amira-k", host=self.f.A.domain))

	def test_a_new_photo_needs_fresh_consent(self):
		self.publish(consent=False)
		self.edit(row={"photo": attach(self.f.A.company, PNG)})
		give_consent(self.a2, self.f.A.company)
		other = PNG[:-12] + b"\x00" * 12  # different bytes, same name
		self.edit(row={"photo": attach(self.f.A.company, other, "other.png")})
		self.assertEqual(slugs(), [])
		self.assertIsNone(photo("amira-k"))

	def test_withdrawal_takes_the_photo_down_at_once(self):
		self.publish(consent=False)
		self.edit(row={"photo": attach(self.f.A.company, PNG)})
		user = give_consent(self.a2, self.f.A.company)
		self.assertIsNotNone(photo("amira-k"))
		withdraw_consent(user)
		self.assertIsNone(photo("amira-k"))

	def test_only_jpeg_png_or_webp(self):
		self.publish(consent=False)
		with self.assertRaises(frappe.ValidationError):
			self.edit(row={"photo": attach(self.f.A.company, SVG, "photo.svg")})
		with self.assertRaises(frappe.ValidationError):
			self.edit(row={"photo": attach(self.f.A.company, b"<html>hi</html>", "photo.png")})

	def test_only_a_file_of_this_listing(self):
		self.publish(consent=False)
		elsewhere = (
			# other bytes: Frappe hands a file with the same content the existing file's address
			frappe.get_doc(
				{"doctype": "File", "file_name": "loose.png", "content": PNG + b"loose", "is_private": 1}
			)
			.insert()
			.file_url
		)
		with self.assertRaises(frappe.ValidationError):
			self.edit(row={"photo": elsewhere})


# --- nothing else -------------------------------------------------------------------------------------


class TestNoLeak(ProfileCase):
	def test_no_other_practitioner_company_or_file_field_leaks(self):
		a = self.f.A
		frappe.db.savepoint("profile_leak")
		try:
			self.publish()
			markers = []
			for doctype, name, keep, tag in (
				(
					"Healthcare Practitioner",
					self.a2,
					{
						"practitioner_name",
						"department",
						"status",
						"company",
						"naming_series",
						"user_id",
						"first_name",
					},
					"hp",
				),
				("Company", a.company, set(), "co"),
			):
				values = {}
				for i, df in enumerate(frappe.get_meta(doctype).fields):
					if df.fieldname in keep or df.fieldtype not in MARKED_TYPES:
						continue
					if frappe.db.has_column(doctype, df.fieldname):
						values[df.fieldname] = f"zq{tag}{i:03d}leakz"
				self.assertGreater(len(values), 5)
				frappe.db.set_value(doctype, name, values, update_modified=False)
				frappe.clear_document_cache(doctype, name)
				markers += values.values()
			directory().clear_cache()
			published = json.dumps([therapists(), therapist("amira-k")])
			self.assertIn("Amira K", published)
			for marker in markers:
				self.assertNotIn(marker, published)
			for value in (a.company, self.a2, a.patient, a.portal_patient, "Patient A", "Directory Second A"):
				self.assertNotIn(value, published)
		finally:
			frappe.db.rollback(save_point="profile_leak")
			for doctype, name in (("Healthcare Practitioner", self.a2), ("Company", a.company)):
				frappe.clear_document_cache(doctype, name)

	def test_guest_reads_none_of_the_new_doctypes(self):
		from clinic_network.tests.harness import visible_names

		self.publish()
		for doctype in ("Clinic Directory Session Type", "Clinic Directory Licence"):
			with self.subTest(doctype=doctype):
				self.assertEqual(visible_names("Guest", doctype), [])


# --- the platform's domain only, rate-limited, Guest and GET -----------------------------------------


class TestEndpoints(ProfileCase):
	def test_only_on_the_platform_domain(self):
		self.publish()
		self.assertEqual(slugs(PLATFORM_HOST.upper() + ":443"), ["amira-k"])
		for host in ("unverified-clinic.example.test", f"www.{PLATFORM_HOST}", self.f.A.domain):
			with self.subTest(host=host):
				self.assertEqual(therapists(host), [])
				self.assertIsNone(therapist("amira-k", host))

	def test_whitelisted_for_guests_and_get_only(self):
		for fn in (directory().list_therapists, directory().get_therapist, directory().therapist_photo):
			with self.subTest(fn=fn.__name__):
				self.assertIn(fn, frappe.guest_methods)
				methods = set(frappe.allowed_http_methods_for_whitelisted_func[fn])
				self.assertEqual(methods - {"QUERY"}, {"GET"})

	def test_rate_limited_per_ip(self):
		self.publish()
		with patch.object(directory(), "READS_PER_HOUR", 3):
			for _ in range(3):
				therapists()
			with self.assertRaises(frappe.RateLimitExceededError):
				therapists()
			with guest_request(ip="198.51.100.9"):  # another address has its own count
				directory().list_therapists()


class TestClinicAdminEditsTheProfile(ProfileCase):
	def test_the_clinics_admin_saves_the_new_fields(self):
		admin = make_user("profile-admin-a@clinic-a.test", [ADMIN_ROLE])
		grant_clinic(admin, self.f.A.company)
		tenancy.clear_membership_cache()
		self.publish(consent=False)
		with as_user(admin):
			doc = frappe.get_doc(LISTING, self.f.A.company)
			doc.providers[0].bio = "Edited by the clinic."
			doc.append(
				"session_types",
				{"practitioner": self.a2, "session_name": "Couples", "minutes": 80, "price": 1200},
			)
			doc.save()
		self.assertEqual(frappe.db.count("Clinic Directory Session Type", {"parent": self.f.A.company}), 2)
