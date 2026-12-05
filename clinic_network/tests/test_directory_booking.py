"""Open slots and booking requests through the directory (specs/046-directory-booking; Change 2).

The Guest endpoints hand a published therapist to a clinical app's `clinic_directory_*` hooks. A
stand-in app (the functions below) records what it was called with, so these tests check that it
only ever gets the published therapist's company and practitioner, that the minutes come from the
published session type, and that nothing beyond the public shapes comes back. Synthetic data only.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe

from clinic_network.tests.test_directory import PLATFORM_HOST, withdraw_consent
from clinic_network.tests.test_public_profile import (
	ProfileCase,
	directory,
	guest_request,
	therapist,
)

CALLS: list[tuple] = []
HOURS = {
	"rules": [{"weekday": 1, "start": "09:00", "end": "17:00", "timeZone": "Africa/Johannesburg", "x": 1}],
	"exceptions": [{"date": "2031-03-04", "kind": "off", "note": "private"}],
}
SLOTS = [{"starts_at": "2031-03-03T07:00:00Z", "ends_at": "2031-03-03T07:50:00Z", "client": "secret"}]
REQUEST = {
	"slug": "amira-k",
	"starts_at": "2031-03-03T07:00:00Z",
	"client_name": "Synthetic Client",
	"whatsapp_number": "+27820000001",
	"consent_to_contact": "1",
}


def stand_in_availability(company, practitioner):
	CALLS.append(("availability", company, practitioner))
	return HOURS


def stand_in_slots(company, practitioner, from_date, to_date, minutes):
	CALLS.append(("slots", company, practitioner, from_date, to_date, minutes))
	return SLOTS


def stand_in_request(company, practitioner, values):
	CALLS.append(("request", company, practitioner, values))
	return {"reference": "LM-ABC123", "held_until": "2031-03-03T05:10:00Z", "company": company}


def says_none(*args):
	return None


@contextmanager
def clinical_app(**paths):
	"""Register the stand-in functions as the only `clinic_directory_*` hooks (or `paths`)."""
	original = frappe.get_hooks
	registered = {
		"clinic_directory_availability": [f"{__name__}.stand_in_availability"],
		"clinic_directory_slots": [f"{__name__}.stand_in_slots"],
		"clinic_directory_booking_request": [f"{__name__}.stand_in_request"],
		**paths,
	}

	def hooks(hook=None, *args, **kwargs):
		if hook in registered:
			return registered[hook]
		return original(hook, *args, **kwargs)

	CALLS.clear()
	with patch("frappe.get_hooks", side_effect=hooks):
		yield CALLS


def slots(slug="amira-k", host=PLATFORM_HOST, **kw):
	with guest_request(host):
		return directory().get_slots(slug, **kw)


def request_booking(host=PLATFORM_HOST, ip="203.0.113.7", **values):
	with guest_request(host, ip):
		frappe.local.request.method = "POST"
		return directory().request_booking(**{**REQUEST, **values})


class BookingCase(ProfileCase):
	def setUp(self):
		super().setUp()
		frappe.cache.delete_keys("rl:clinic_network.directory")
		self.publish(row={"accepts_new_clients": 1})
		self.service = therapist("amira-k")["services"][0]["id"]


class TestHours(BookingCase):
	def test_the_apps_hours_fill_the_profile_without_extra_keys(self):
		with clinical_app() as calls:
			entry = therapist("amira-k")
			listed = next(t for t in directory_list() if t["slug"] == "amira-k")
		for answer in (entry, listed):
			self.assertEqual(
				answer["availability_rules"],
				[{"weekday": 1, "start": "09:00", "end": "17:00", "timeZone": "Africa/Johannesburg"}],
			)
			self.assertEqual(answer["availability_exceptions"], [{"date": "2031-03-04", "kind": "off"}])
		self.assertEqual({c[1:] for c in calls}, {(self.f.A.company, self.a2)})

	def test_without_an_app_no_hours(self):
		with clinical_app(clinic_directory_availability=[f"{__name__}.says_none"]):
			entry = therapist("amira-k")
		self.assertEqual((entry["availability_rules"], entry["availability_exceptions"]), ([], []))


def directory_list():
	with guest_request():
		return directory().list_therapists()


class TestSlots(BookingCase):
	def test_slots_of_a_published_therapist_with_the_services_minutes(self):
		with clinical_app() as calls:
			answer = slots(from_date="2031-03-03", to_date="2031-03-05", service=self.service)
		self.assertEqual(answer, [{"starts_at": "2031-03-03T07:00:00Z", "ends_at": "2031-03-03T07:50:00Z"}])
		self.assertEqual(calls, [("slots", self.f.A.company, self.a2, "2031-03-03", "2031-03-05", 50)])

	def test_the_first_service_by_default(self):
		with clinical_app() as calls:
			slots()
		self.assertEqual(calls[0][-1], 50)

	def test_nothing_for_what_isnt_published(self):
		with clinical_app() as calls:
			self.assertEqual(slots("no-such-slug"), [])
			self.assertEqual(slots(service="no-such-service"), [])
			self.assertEqual(slots(from_date="next week"), [])
			self.assertEqual(slots(host=self.f.A.domain), [])
			withdraw_consent(frappe.db.get_value("Healthcare Practitioner", self.a2, "user_id"))
			self.assertEqual(slots(), [])
		self.assertEqual(calls, [])

	def test_whitelisted_for_guests(self):
		for fn, method in ((directory().get_slots, "GET"), (directory().request_booking, "POST")):
			with self.subTest(fn=fn.__name__):
				self.assertIn(fn, frappe.guest_methods)
				methods = set(frappe.allowed_http_methods_for_whitelisted_func[fn])
				self.assertEqual(methods - {"QUERY"}, {method})


class TestRequestBooking(BookingCase):
	def test_the_app_gets_the_published_therapist_and_the_service(self):
		with clinical_app() as calls:
			answer = request_booking(service=self.service, email="client@example.test")
		self.assertEqual(answer, {"reference": "LM-ABC123", "held_until": "2031-03-03T05:10:00Z"})
		[(kind, company, practitioner, values)] = calls
		self.assertEqual((kind, company, practitioner), ("request", self.f.A.company, self.a2))
		self.assertEqual(
			values,
			{
				"client_name": "Synthetic Client",
				"whatsapp_number": "+27820000001",
				"email": "client@example.test",
				"starts_at": "2031-03-03T07:00:00Z",
				"minutes": 50,
				"session_name": "Individual session",
				"session_format": None,
				"consent_to_contact": True,
			},
		)

	def test_the_guest_cant_name_the_clinic_or_practitioner(self):
		with clinical_app() as calls, self.assertRaises(TypeError):
			request_booking(service=self.service, company=self.f.B.company, practitioner="x")
		self.assertEqual(calls, [])

	def test_refused_without_reaching_the_app(self):
		cases = {
			"unknown slug": {"slug": "no-such-slug", "service": self.service},
			"no service": {},
			"unknown service": {"service": "no-such-service"},
		}
		for label, values in cases.items():
			with self.subTest(label), clinical_app() as calls, self.assertRaises(frappe.ValidationError):
				request_booking(**values)
			self.assertEqual(calls, [])
		with clinical_app() as calls, self.assertRaises(frappe.ValidationError):
			request_booking(service=self.service, host=self.f.A.domain)
		self.assertEqual(calls, [])

	def test_not_accepting_or_an_outside_booking_link(self):
		for row in ({"accepts_new_clients": 0}, {"booking_link": "https://booking.example.test/amira"}):
			with self.subTest(row=row):
				self.edit(row={"accepts_new_clients": 1, "booking_link": None, **row})
				with clinical_app() as calls, self.assertRaises(frappe.ValidationError):
					request_booking(service=self.service)
				self.assertEqual(calls, [])

	def test_withdrawn_consent(self):
		withdraw_consent(frappe.db.get_value("Healthcare Practitioner", self.a2, "user_id"))
		with clinical_app() as calls, self.assertRaises(frappe.ValidationError):
			request_booking(service=self.service)
		self.assertEqual(calls, [])

	def test_no_app_refuses(self):
		with clinical_app(clinic_directory_booking_request=[f"{__name__}.says_none"]):
			with self.assertRaises(frappe.ValidationError):
				request_booking(service=self.service)

	def test_the_challenge(self):
		with clinical_app(clinic_signup_challenge=[f"{__name__}.refuse_challenge"]) as calls:
			with self.assertRaises(frappe.ValidationError):
				request_booking(service=self.service)
		self.assertEqual(calls, [])

	def test_rate_limited_per_ip(self):
		with patch.object(directory(), "BOOKINGS_PER_HOUR", 2), clinical_app():
			request_booking(service=self.service)
			request_booking(service=self.service)
			with self.assertRaises(frappe.RateLimitExceededError):
				request_booking(service=self.service)
			request_booking(service=self.service, ip="198.51.100.9")


def refuse_challenge(challenge, ip):
	return False
