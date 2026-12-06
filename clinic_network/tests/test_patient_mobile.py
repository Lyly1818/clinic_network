"""048: Patient.mobile_e164, and an inbound message's patient found by it
(specs/048-inbound-patient-match)."""

from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import set_user

from clinic_network import messaging
from clinic_network.messaging import inbound
from clinic_network.tests.test_messaging import MOBILE
from clinic_network.tests.test_whatsapp_inbound import InboundCase, change, payload, post, text_message

FIELD = "mobile_e164"
OTHER = "+15550003333"
THIRD = "+15550004444"


class MobileCase(InboundCase):
	def save(self, patient, mobile):
		doc = frappe.get_doc("Patient", patient)
		doc.mobile = mobile
		doc.save()
		return doc

	def value(self, patient):
		return frappe.db.get_value("Patient", patient, FIELD)


class TestTheField(MobileCase):
	def test_the_field_is_indexed_hidden_and_read_only(self):
		field = frappe.get_meta("Patient").get_field(FIELD)
		self.assertEqual((field.read_only, field.hidden, field.search_index, field.no_copy), (1, 1, 1, 1))
		self.assertTrue(frappe.db.get_column_index("tabPatient", FIELD, unique=False))

	def test_a_saved_mobile_is_kept_in_e164(self):
		code = messaging._country_code(self.A)
		self.assertTrue(code, "the fixture clinic has a country")
		cases = {
			"+1 (555) 000-3333": OTHER,
			"0555 000 3333": code + "5550003333",
			"12345": None,  # a phone number to Frappe, too short for E.164
			None: None,
		}
		for mobile, expected in cases.items():
			with self.subTest(mobile=mobile):
				self.save(self.f.A.patient, mobile)
				self.assertEqual(self.value(self.f.A.patient), expected)

	def test_a_patient_whose_clinic_is_stamped_gets_it_too(self):
		"""`company` is stamped in before_insert, before validate sets the number."""
		with set_user(self.f.A.staff):
			doc = frappe.get_doc(
				{"doctype": "Patient", "first_name": "Stamped", "sex": "Female", "mobile": "0555 000 4444"}
			).insert()
		self.assertEqual(doc.company, self.A)
		self.assertEqual(self.value(doc.name), messaging._country_code(self.A) + "5550004444")

	def test_a_value_set_by_hand_is_replaced(self):
		doc = frappe.get_doc("Patient", self.f.A.patient)
		doc.mobile, doc.mobile_e164 = OTHER, "+19999999999"
		doc.save()
		self.assertEqual(self.value(self.f.A.patient), OTHER)


class TestTheMatch(MobileCase):
	def receive(self, wamid="wamid.IN-1"):
		post(payload(change(self.approved(), messages=[text_message(wamid, "hello")])))
		return frappe.get_all(inbound.INBOUND, filters={"wamid": wamid}, fields=["company", "patient"])

	def test_a_message_names_the_clinics_one_patient_with_that_number(self):
		[row] = self.receive()
		self.assertEqual((row.company, row.patient), (self.A, self.f.A.patient))

	def test_another_clinics_patient_with_the_same_number_is_never_named(self):
		self.save(self.f.A.patient, OTHER)
		self.save(self.f.B.patient, MOBILE)
		[row] = self.receive()
		self.assertEqual((row.company, row.patient), (self.A, None))

	def test_a_number_two_patients_share_names_nobody(self):
		self.save(self.f.A.portal_patient, MOBILE)
		[row] = self.receive()
		self.assertIsNone(row.patient)

	def test_the_match_reads_the_stored_number_not_every_mobile(self):
		"""Review L5 of A3c: no normalising of each patient's mobile per message."""
		with patch.object(messaging, "e164", side_effect=AssertionError("normalised a mobile")):
			[row] = self.receive()
		self.assertEqual(row.patient, self.f.A.patient)


class TestTheResync(MobileCase):
	def test_it_fixes_a_value_written_around_the_controller_and_leaves_right_ones(self):
		self.save(self.f.B.patient, THIRD)
		right = frappe.db.get_value("Patient", self.f.B.patient, ["modified", FIELD])
		before = frappe.db.get_value("Patient", self.f.A.patient, "modified")
		frappe.db.set_value("Patient", self.f.A.patient, "mobile", OTHER, update_modified=False)
		messaging.resync_mobile_numbers()
		self.assertEqual(self.value(self.f.A.patient), OTHER)
		self.assertEqual(frappe.db.get_value("Patient", self.f.A.patient, "modified"), before)
		self.assertEqual(frappe.db.get_value("Patient", self.f.B.patient, ["modified", FIELD]), right)

	def test_a_save_during_the_resync_isnt_overwritten(self):
		"""Review L1: the job writes only if the mobile is still the one it read."""
		frappe.db.set_value("Patient", self.f.A.patient, "mobile", OTHER, update_modified=False)
		real, saved = messaging.e164, []

		def e164(number, company):
			if number == OTHER and not saved:
				saved.append(self.save(self.f.A.patient, THIRD))  # someone saves while the job runs
			return real(number, company)

		with patch.object(messaging, "e164", side_effect=e164):
			messaging.resync_mobile_numbers()
		self.assertEqual(self.value(self.f.A.patient), THIRD)

	def test_a_clinics_new_country_gives_its_national_numbers_the_new_code(self):
		"""Review M1."""
		self.save(self.f.A.patient, "0555 000 3333")
		country, old_code = frappe.db.get_value("Company", self.A, "country"), messaging._country_code(self.A)
		frappe.db.set_value("Company", self.A, "country", "India" if country != "India" else "Kenya")
		frappe.clear_document_cache("Company", self.A)
		try:
			new_code = messaging._country_code(self.A)
			self.assertNotEqual(new_code, old_code)
			messaging.resync_mobile_numbers(company=self.A)
			self.assertEqual(self.value(self.f.A.patient), new_code + "5550003333")
		finally:
			frappe.db.set_value("Company", self.A, "country", country)
			frappe.clear_document_cache("Company", self.A)

	def test_a_country_change_queues_the_clinics_resync(self):
		doc = frappe.get_doc("Company", self.A)
		self.enqueued.reset_mock()
		with patch.object(type(doc), "has_value_changed", return_value=True):
			messaging.company_changed(doc)
		self.enqueued.assert_called_once()
		self.assertEqual(self.enqueued.call_args.kwargs["company"], self.A)
		self.enqueued.reset_mock()
		with patch.object(type(doc), "has_value_changed", return_value=False):
			messaging.company_changed(doc)
		self.enqueued.assert_not_called()

	def test_it_waits_for_the_clinic_field(self):
		"""On install, messaging's hooks run before setup creates Patient.company: nothing to read yet."""
		meta = frappe.get_meta("Patient")
		real = meta.has_field
		with (
			patch.object(type(meta), "has_field", lambda m, f: f != "company" and real(f)),
			patch.object(frappe, "get_all", side_effect=AssertionError("read Patient")),
		):
			messaging.resync_mobile_numbers()

	def test_install_leaves_the_backfill_to_the_daily_run(self):
		from clinic_network import hooks

		self.assertNotIn(messaging.RESYNC, frappe.get_hooks("after_install", app_name="clinic_network"))
		self.assertIn(messaging.RESYNC, hooks.scheduler_events["daily"])

	def test_the_patch_fills_the_field_and_changes_nothing_when_run_again(self):
		from clinic_network.patches.v2_0 import patient_mobile_e164

		frappe.db.set_value("Patient", {FIELD: ["is", "set"]}, FIELD, None, update_modified=False)
		patient_mobile_e164.execute()
		self.assertEqual(self.value(self.f.A.patient), MOBILE)
		before = frappe.get_all("Patient", fields=["name", "modified", FIELD], order_by="name")
		patient_mobile_e164.execute()
		self.assertEqual(
			frappe.get_all("Patient", fields=["name", "modified", FIELD], order_by="name"), before
		)
