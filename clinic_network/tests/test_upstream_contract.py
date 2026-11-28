"""Upstream contract (spec section 11): fails when a Marley/ERPNext DocType or field that
clinic_network relies on is renamed, removed or changes type.

Facts checked against Marley v16.9.0. When one of these fails after an upstream update, read the
upstream change before editing the expectation here.
"""

import frappe
from frappe.tests import IntegrationTestCase

# DocType -> {fieldname: (fieldtype, options)}
STANDARD_FIELDS = {
	"Patient Appointment": {
		"company": ("Link", "Company"),
		"patient": ("Link", "Patient"),
		"practitioner": ("Link", "Healthcare Practitioner"),
	},
	"Patient Encounter": {
		"company": ("Link", "Company"),
		"patient": ("Link", "Patient"),
		"practitioner": ("Link", "Healthcare Practitioner"),
	},
	"Healthcare Service Unit": {
		"company": ("Link", "Company"),
		"is_group": ("Check", None),
	},
	"Vital Signs": {"company": ("Link", "Company")},
	"Lab Test": {"company": ("Link", "Company")},
	"Clinical Procedure": {"company": ("Link", "Company")},
	# The portal login of a Patient is user_id (spec 10.4 calls it portal_user; it isn't).
	"Patient": {"user_id": ("Read Only", "User"), "customer": ("Link", "Customer")},
	"Healthcare Practitioner": {"user_id": ("Link", "User")},
}

# Marley DocTypes with no company of their own; clinic_network adds one as a Custom Field
# (spec 3.3). If Marley adds a standard company field, a patch must move the data (spec 11).
NO_STANDARD_COMPANY = ["Patient", "Healthcare Practitioner"]

GLOBAL_REFERENCE = ["Medical Department", "Healthcare Service Unit Type"]


class TestUpstreamContract(IntegrationTestCase):
	def test_doctypes_exist(self):
		for doctype in [*STANDARD_FIELDS, *GLOBAL_REFERENCE, "Company"]:
			with self.subTest(doctype=doctype):
				self.assertTrue(frappe.db.exists("DocType", doctype), f"{doctype} is missing upstream")

	def test_standard_fields(self):
		for doctype, fields in STANDARD_FIELDS.items():
			meta = frappe.get_meta(doctype)
			for fieldname, (fieldtype, options) in fields.items():
				with self.subTest(doctype=doctype, field=fieldname):
					df = meta.get_field(fieldname)
					self.assertIsNotNone(df, f"{doctype}.{fieldname} is missing")
					self.assertFalse(
						df.get("is_custom_field"), f"{doctype}.{fieldname} is no longer standard"
					)
					self.assertEqual(df.fieldtype, fieldtype)
					self.assertEqual(df.options or None, options)

	def test_no_standard_company_field(self):
		for doctype in NO_STANDARD_COMPANY:
			with self.subTest(doctype=doctype):
				df = frappe.get_meta(doctype).get_field("company")
				self.assertTrue(
					df is None or df.get("is_custom_field"),
					f"Marley now ships {doctype}.company; replace the custom field with a patch (spec 11)",
				)
