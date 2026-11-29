"""Realtime is an access path too (spec 3.4): list updates must not cross clinics.

Upstream sends every `list_update` (doctype, record name, author) to one site-wide room per DocType,
joined by anyone with DocType-level read. On a shared site that hands one clinic's patient names to
every other clinic. clinic_network.list_updates keeps clinic members out of those rooms and delivers
their clinic's updates to their personal rooms instead.
"""

import json
from unittest.mock import patch

import frappe
from frappe.realtime import get_user_room
from frappe.tests import IntegrationTestCase
from frappe.utils import nowdate, nowtime

from clinic_network import api, list_updates
from clinic_network.tests.fixtures import STAFF_ROLES, grant_clinic, make_two_clinics, make_user
from clinic_network.tests.test_tenancy import EndToEndCase


def subscribe(doctype: str, name: str = "") -> bool:
	"""What the realtime server asks the web before it joins a socket to a room; a refusal by
	exception (no read at all) counts as false."""
	method = frappe.get_attr(frappe.override_whitelisted_method("frappe.realtime.has_permission"))
	try:
		return bool(method(doctype=doctype, name=name))
	except frappe.PermissionError:
		return False


class TestDocTypeRooms(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.site_wide = make_user("system-manager@platform.test", ["System Manager"])

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_member_cannot_join_rooms_of_clinic_records(self):
		frappe.set_user(self.f.A.staff)
		for doctype in ("Patient", "Vital Signs", "Contact"):
			with self.subTest(doctype=doctype):
				self.assertFalse(subscribe(doctype))

	def test_member_cannot_join_rooms_of_lists_filtered_per_user(self):
		# framework DocTypes whose upstream lists are per user: their rooms carry every user's records
		frappe.set_user(self.f.A.staff)
		for doctype in ("Notification Log", "ToDo"):
			with self.subTest(doctype=doctype):
				self.assertFalse(subscribe(doctype))

	def test_member_still_joins_rooms_of_shared_records_and_own_records(self):
		frappe.set_user(self.f.A.staff)
		self.assertTrue(subscribe("Appointment Type"))  # global reference data, not filtered
		self.assertTrue(subscribe("Patient", self.f.A.patient))  # a record room is checked row by row

	def test_member_cannot_join_another_clinics_record_room(self):
		frappe.set_user(self.f.A.staff)
		self.assertFalse(subscribe("Patient", self.f.B.patient))

	def test_site_wide_users_keep_upstream_behaviour(self):
		self.assertTrue(subscribe("Patient"))  # Administrator
		frappe.set_user(self.site_wide)  # System Manager outside any clinic
		self.assertTrue(subscribe("Patient"))

	def test_platform_operator_cannot_join_rooms_of_clinic_records(self):
		frappe.set_user(self.f.platform)
		self.assertFalse(subscribe("Patient"))

	def test_member_with_only_a_shared_record_cannot_join_the_room(self):
		# Upstream's DocType-level check passes on one share; the list is then limited to shared
		# records, so the site-wide room would still tell them about every other record.
		member = make_user("shared-only-a@clinic-a.test", ["Stock User"])
		grant_clinic(member, self.f.A.company)
		doctype, name = "Appointment Type", "Shared Room Check (Test)"
		if not frappe.db.exists(doctype, name):
			frappe.get_doc(
				{"doctype": doctype, "appointment_type": name, "allow_booking_for": "Practitioner"}
			).insert()
		meta = frappe.get_meta(doctype)
		self.assertFalse(
			frappe.permissions.get_role_permissions(meta, user=member).get("read")
		)  # precondition
		frappe.share.add(doctype, name, member, read=1, notify=0)
		frappe.set_user(member)
		self.assertFalse(subscribe(doctype))
		# nor the record's own room: a shared (not `direct`) record's room carries every clinic's new
		# comments and emails on it in full (specs/021)
		self.assertFalse(subscribe(doctype, name))


class TestListUpdates(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.no_read = make_user("stock-a@clinic-a.test", ["Stock User"])
		grant_clinic(cls.no_read, cls.f.A.company)
		cls.former = make_user("former-a@clinic-a.test", STAFF_ROLES)
		grant_clinic(cls.former, cls.f.A.company)
		frappe.db.set_value("User", cls.former, "enabled", 0)
		frappe.db.commit()  # a real rollback in a test must not undo the fixture

	def setUp(self):
		list_updates._drop()

	def published(self, change) -> list[tuple[str, dict]]:
		with patch("clinic_network.list_updates._publish") as publish:
			change()
			frappe.db.after_commit.run()
		return [m for call in publish.call_args_list for m in call.args[0]]

	def rooms(self, change) -> list[str]:
		return [room for room, _message in self.published(change)]

	def vitals(self, **values):
		return frappe.get_doc(
			{
				"doctype": "Vital Signs",
				"patient": self.f.A.patient,
				"company": self.f.A.company,
				"signs_date": nowdate(),
				"signs_time": nowtime(),
				**values,
			}
		)

	def test_change_reaches_its_clinics_staff_and_no_other_clinic(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		published = self.published(lambda: patient.save())
		self.assertIn(
			(
				get_user_room(self.f.A.staff),
				{"doctype": "Patient", "name": patient.name, "user": "Administrator"},
			),
			published,
		)
		self.assertNotIn(get_user_room(self.f.B.staff), [room for room, _m in published])

	def test_members_without_read_and_disabled_members_get_nothing(self):
		self.assertFalse(frappe.has_permission("Patient", "read", user=self.no_read))  # precondition
		patient = frappe.get_doc("Patient", self.f.A.patient)
		rooms = self.rooms(lambda: patient.save())
		self.assertNotIn(get_user_room(self.no_read), rooms)
		self.assertNotIn(get_user_room(self.former), rooms)

	def test_one_update_per_record_per_transaction(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		rooms = self.rooms(lambda: (patient.save(), patient.save()))
		self.assertEqual(rooms.count(get_user_room(self.f.A.staff)), 1)

	def test_submit_db_set_and_delete_are_delivered(self):
		def submit():
			self.vitals(temperature="37").insert().submit()

		def db_set():
			frappe.get_doc("Patient", self.f.A.patient).db_set("mobile", "+15550000001")

		def delete():
			draft = self.vitals(temperature="36.8").insert()
			frappe.delete_doc("Vital Signs", draft.name)

		for change in (submit, db_set, delete):
			with self.subTest(change=change.__name__):
				self.assertIn(get_user_room(self.f.A.staff), self.rooms(change))

	def test_many_records_become_one_refresh_per_reader(self):
		def many():
			for _ in range(list_updates.BULK_THRESHOLD + 1):
				self.vitals(temperature="37").insert()

		published = self.published(many)
		to_staff = [m for room, m in published if room == get_user_room(self.f.A.staff)]
		self.assertEqual(to_staff, [{"doctype": "Vital Signs", "name": None, "user": "Administrator"}])
		self.assertFalse(frappe.has_permission("Vital Signs", "read", user=self.no_read))  # precondition
		self.assertNotIn(get_user_room(self.no_read), [room for room, _m in published])

	def test_changes_inside_cross_clinic_are_still_delivered_to_their_clinic(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)

		def change():
			with api.cross_clinic("test: list updates after a cross-clinic block"):
				patient.save()

		rooms = self.rooms(change)
		self.assertIn(get_user_room(self.f.A.staff), rooms)
		self.assertNotIn(get_user_room(self.f.B.staff), rooms)

	def test_another_clinics_user_changes_are_not_sent_to_this_clinic(self):
		rooms = self.rooms(lambda: frappe.get_doc("User", self.f.B.staff).save())
		self.assertNotIn(get_user_room(self.f.A.staff), rooms)

	def test_rolled_back_changes_send_nothing(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)

		def change():
			patient.save()
			frappe.db.rollback()

		self.assertEqual(self.published(change), [])

	def test_global_records_are_left_to_upstream(self):
		name = "Realtime Check (Test)"
		if not frappe.db.exists("Appointment Type", name):
			frappe.get_doc(
				{"doctype": "Appointment Type", "appointment_type": name, "allow_booking_for": "Practitioner"}
			).insert()
		appointment_type = frappe.get_doc("Appointment Type", name)
		self.assertEqual(self.published(lambda: appointment_type.save()), [])

	def test_a_failure_while_sending_is_logged_not_raised(self):
		patient = frappe.get_doc("Patient", self.f.A.patient)
		with (
			patch("clinic_network.list_updates._messages", side_effect=RuntimeError("boom")),
			patch("frappe.log_error") as log_error,
		):
			patient.save()
			frappe.db.after_commit.run()
		log_error.assert_called_once()
		self.assertTrue(log_error.call_args.kwargs.get("defer_insert"))  # after commit: must still be saved

	def test_payload_matches_upstream(self):
		# _publish pipelines what frappe.realtime.emit_via_redis publishes one call at a time
		message, room = {"doctype": "Patient", "name": "X", "user": "u"}, get_user_room("u")
		with patch("frappe.utils.background_jobs.get_redis_connection_without_auth") as connection:
			frappe.realtime.emit_via_redis("list_update", message, room)
		upstream = connection.return_value.publish.call_args.args
		self.assertEqual(upstream[0], "events")
		self.assertEqual(json.loads(upstream[1]), json.loads(list_updates._payload(message, room)))


class TestRealtimeEndToEnd(EndToEndCase):
	"""The route the realtime server actually calls, through frappe.app and the clinic host."""

	def check(self, doctype, name=""):
		response = self.login(self.f.A.staff, self.f.A.domain)
		self.assertEqual(response.status_code, 200)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=")
		)
		return self.request(
			"get",
			"/api/method/frappe.realtime.has_permission",
			self.f.A.domain,
			query_string={"doctype": doctype, "name": name},
			headers={"Cookie": f"sid={sid}"},
		)

	def test_room_checks_through_the_clinic_host(self):
		for doctype, name, expected in (
			("Patient", "", False),
			("Appointment Type", "", True),
			("Patient", self.f.A.patient, True),
		):
			with self.subTest(doctype=doctype, name=name):
				response = self.check(doctype, name)
				self.assertEqual(response.status_code, 200)
				self.assertIs(response.json["message"], expected)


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
