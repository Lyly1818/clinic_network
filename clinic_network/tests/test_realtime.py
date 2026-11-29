"""Realtime is an access path too (spec 3.4): list updates must not cross clinics.

Upstream sends every `list_update` (doctype, record name, author) to one site-wide room per DocType,
joined by anyone with DocType-level read. On a shared site that hands one clinic's patient names to
every other clinic.
"""

from unittest.mock import patch

import frappe
from frappe.realtime import get_doctype_room, get_user_room
from frappe.tests import IntegrationTestCase

from clinic_network.tests.fixtures import make_two_clinics
from clinic_network.tests.test_tenancy import EndToEndCase


def subscribe(doctype: str, name: str = "") -> bool:
	"""What the realtime server asks the web before it joins a socket to a room."""
	method = frappe.get_attr(frappe.override_whitelisted_method("frappe.realtime.has_permission"))
	return bool(method(doctype=doctype, name=name))


class TestDocTypeRooms(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_member_cannot_join_a_site_wide_room_of_clinic_records(self):
		frappe.set_user(self.f.A.staff)
		for doctype in ("Patient", "Vital Signs", "Contact"):
			with self.subTest(doctype=doctype):
				self.assertFalse(subscribe(doctype))

	def test_member_still_joins_rooms_of_shared_records_and_own_records(self):
		frappe.set_user(self.f.A.staff)
		self.assertTrue(subscribe("Appointment Type"))  # global reference data
		self.assertTrue(subscribe("Patient", self.f.A.patient))  # a record room is checked row by row

	def test_member_cannot_join_another_clinics_record_room(self):
		frappe.set_user(self.f.A.staff)
		with self.assertRaises(frappe.PermissionError):
			subscribe("Patient", self.f.B.patient)

	def test_site_wide_users_keep_upstream_behaviour(self):
		self.assertTrue(subscribe("Patient"))  # Administrator


class TestListUpdates(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def emitted_rooms(self, change) -> list[str]:
		with patch("frappe.realtime.emit_via_redis") as emit:
			change()
			frappe.db.after_commit.run()
		return [c.args[2] for c in emit.call_args_list if c.args[0] == "list_update"]

	def test_change_reaches_its_clinics_staff_and_no_other_clinic(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		rooms = self.emitted_rooms(lambda: patient.save())
		self.assertIn(get_user_room(self.f.A.staff), rooms)
		self.assertNotIn(get_user_room(self.f.B.staff), rooms)
		self.assertIn(get_doctype_room("Patient"), rooms)  # upstream's, now joined only site-wide

	def test_one_update_per_record_per_transaction(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		rooms = self.emitted_rooms(lambda: (patient.save(), patient.save()))
		self.assertEqual(rooms.count(get_user_room(self.f.A.staff)), 1)

	def test_rolled_back_changes_send_nothing(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		with patch("frappe.realtime.emit_via_redis") as emit:
			patient.save()
			frappe.db.after_rollback.run()
			frappe.db.after_commit.run()
		self.assertFalse([c for c in emit.call_args_list if c.args[2].startswith("user:")])

	def test_global_records_are_left_to_upstream(self):
		name = "Realtime Check (Test)"
		if not frappe.db.exists("Appointment Type", name):
			frappe.get_doc(
				{"doctype": "Appointment Type", "appointment_type": name, "allow_booking_for": "Practitioner"}
			).insert()
		appointment_type = frappe.get_doc("Appointment Type", name)
		rooms = self.emitted_rooms(lambda: appointment_type.save())
		self.assertEqual(rooms, [get_doctype_room("Appointment Type")])


class TestRealtimeEndToEnd(EndToEndCase):
	"""The route the realtime server actually calls, through frappe.app and the clinic host."""

	def test_doctype_room_check_refuses_clinic_records_on_the_clinic_host(self):
		response = self.login(self.f.A.staff, self.f.A.domain)
		self.assertEqual(response.status_code, 200)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		check = self.request(
			"get",
			"/api/method/frappe.realtime.has_permission",
			self.f.A.domain,
			query_string={"doctype": "Patient", "name": ""},
			headers={"Cookie": f"sid={sid}"},
		)
		self.assertFalse(check.json.get("message"))


class TestPointOfSaleIsClosedToClinics(IntegrationTestCase):
	"""ERPNext publishes POS opening and closing events with a docname but no doctype, so they go to
	the site-wide "all" room every desk user joins; closing sends the whole POS Closing Entry
	(customers, totals). Until that is fixed upstream, clinics can't use POS."""

	POS_DOCTYPES = (
		"POS Profile",
		"POS Opening Entry",
		"POS Invoice",
		"POS Closing Entry",
		"POS Invoice Merge Log",
	)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def test_clinic_members_cannot_list_or_create_pos_records(self):
		from clinic_network import scope

		for doctype in self.POS_DOCTYPES:
			with self.subTest(doctype=doctype):
				self.assertEqual(scope.query_conditions(self.f.A.staff, doctype), "1=0")
				new = frappe.new_doc(doctype)
				new.company = self.f.A.company
				self.assertFalse(scope.has_permission(new, "create", user=self.f.A.staff))

	def test_site_wide_users_keep_pos(self):
		from clinic_network import scope

		for doctype in self.POS_DOCTYPES:
			with self.subTest(doctype=doctype):
				self.assertEqual(scope.query_conditions("Administrator", doctype), "")
