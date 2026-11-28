"""US5: sensitive values are encrypted per clinic (FR-017 to FR-019; SC-005)."""

import base64
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from clinic_network import api, crypto, tenancy
from clinic_network.tests.fixtures import make_two_clinics


class TestPerClinicEncryption(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		tenancy.clear_local_cache("clinic_data_keys")

	def test_round_trip(self):
		secret = "synthetic: low mood for two weeks"
		value = api.encrypt(secret, self.f.A.company)
		self.assertTrue(value.startswith(crypto.PREFIX))
		self.assertNotIn("low mood", value)
		self.assertEqual(api.decrypt(value, self.f.A.company), secret)

	def test_value_moved_to_another_clinic_fails(self):
		value = api.encrypt("synthetic", self.f.A.company)
		with self.assertRaises(api.ClinicDecryptionError):
			api.decrypt(value, self.f.B.company)

	def test_tampered_value_fails(self):
		value = api.encrypt("synthetic", self.f.A.company)
		raw = bytearray(base64.b64decode(value[len(crypto.PREFIX) :]))
		raw[-1] ^= 1
		with self.assertRaises(api.ClinicDecryptionError):
			api.decrypt(crypto.PREFIX + base64.b64encode(bytes(raw)).decode(), self.f.A.company)

	def test_empty_and_already_encrypted_values_unchanged(self):
		for value in (None, ""):
			self.assertEqual(api.encrypt(value, self.f.A.company), value)
		once = api.encrypt("synthetic", self.f.A.company)
		self.assertEqual(api.encrypt(once, self.f.A.company), once)
		self.assertEqual(api.decrypt("plain text", self.f.A.company), "plain text")

	def test_each_clinic_has_its_own_wrapped_key(self):
		keys = [frappe.db.get_value("Clinic Account", self.f[k].company, "wrapped_data_key") for k in "AB"]
		self.assertTrue(all(keys))
		self.assertNotEqual(keys[0], keys[1])
		self.assertEqual(len(base64.b64decode(keys[0])), crypto.NONCE_BYTES + 32 + 16)

	def test_missing_master_key_fails_clearly(self):
		conf = {k: v for k, v in frappe.local.conf.items() if k != "clinic_master_key"}
		with (
			patch.dict(os.environ, {"CLINIC_MASTER_KEY": ""}),
			patch.object(frappe.local, "conf", frappe._dict(conf)),
		):
			with self.assertRaises(frappe.ValidationError):
				api.encrypt("synthetic", self.f.A.company)
