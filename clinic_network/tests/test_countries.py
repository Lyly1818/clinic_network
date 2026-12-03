"""Country profiles, the clinic's Information Officer and breach notices (specs/037-za-country).
Synthetic data only (constitution V)."""

import frappe
from frappe.tests.classes.context_managers import patch_hooks, set_user
from frappe.utils import add_to_date, get_datetime, now_datetime

from clinic_network import countries, gdpr, scope, tenancy
from clinic_network.tests.data_helpers import make_admin, on_host
from clinic_network.tests.fixtures import grant_clinic, make_company, make_user
from clinic_network.tests.harness import visible_names
from clinic_network.tests.test_gdpr import GDPRTestCase, _as_admin

ZA = "South Africa"
UPSTREAM = ("Patient Encounter", "Patient Appointment", "Vital Signs", "Lab Test", "Clinical Procedure")


class CountryTestCase(GDPRTestCase):
	"""Clinics A and B (United States, no profile) and a South African clinic Z, made after the
	ZA profile exists, so its Clinic Account insert applies the profile."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		countries.ensure_profiles()
		company = make_company("Synthetic ZA Practice", "SZAP")
		frappe.db.set_value("Company", company, "country", ZA)
		if not frappe.db.exists("Clinic Account", company):
			frappe.get_doc(
				{
					"doctype": "Clinic Account",
					"clinic_name": "Synthetic ZA",
					"company": company,
					"status": "Active",
				}
			).insert()
		cls.z = frappe._dict(company=company)
		cls.admin["Z"] = make_admin("Z", company)
		frappe.get_doc("User", cls.admin["Z"]).add_roles("Healthcare Administrator")
		cls.staff_z = make_user("staff-z@clinic-z.test", ["Physician"])
		grant_clinic(cls.staff_z, company)
		frappe.db.set_value("Clinic Account", company, "primary_contact", cls.admin["Z"])
		tenancy.clear_membership_cache()

	def set_profile(self, **values):
		before = frappe.db.get_value(countries.PROFILE, ZA, list(values), as_dict=True)
		frappe.db.set_value(countries.PROFILE, ZA, values)
		self.addCleanup(frappe.db.set_value, countries.PROFILE, ZA, before)

	def rules(self, company):
		return {
			r.document_type: r
			for r in frappe.get_all(
				gdpr.RETENTION,
				filters={"company": company, "disabled": 0},
				fields=["name", "document_type", "retention_years", "counted_from", "country", "legal_basis"],
			)
		}


class TestProfile(CountryTestCase):
	def test_the_za_profile_ships_with_its_values(self):
		p = frappe.get_doc(countries.PROFILE, ZA)
		self.assertEqual(
			(
				p.currency,
				p.time_zone,
				p.minor_age,
				p.law_name,
				p.authority_notice_hours,
				p.consent_template_set,
			),
			("ZAR", "Africa/Johannesburg", 18, "POPIA", 72, "ZA"),
		)
		self.assertEqual(p.regulator_name, "Information Regulator (South Africa)")
		rows = {r.document_type: r for r in p.retention_defaults}
		self.assertEqual(set(rows), set(UPSTREAM))
		for row in rows.values():
			self.assertEqual((row.retention_years, row.counted_from), (6, "Patient's last record"))
			self.assertIn("HPCSA", row.legal_basis)

	def test_migrate_never_overwrites_an_edited_profile(self):
		self.set_profile(minor_age=16, regulator_contact="Synthetic: by the regulator's portal")
		countries.ensure_profiles()
		p = frappe.get_doc(countries.PROFILE, ZA)
		self.assertEqual((p.minor_age, p.regulator_contact), (16, "Synthetic: by the regulator's portal"))

	def profile(self, **values):
		return frappe.get_doc(
			{
				"doctype": countries.PROFILE,
				"country": "Kenya",
				"law_name": "Synthetic Act",
				"regulator_name": "Synthetic Regulator",
				"authority_notice_hours": 72,
				"currency": "USD",
				"time_zone": "Africa/Nairobi",
				"minor_age": 18,
				**values,
			}
		)

	def test_impossible_values_are_refused(self):
		row = {"retention_years": 5, "counted_from": "Record created", "legal_basis": "Synthetic"}
		for values in (
			{"time_zone": "Mars/Olympus_Mons"},
			{"minor_age": -1},
			{"minor_age": 22},
			{"authority_notice_hours": 0},
			{"retention_defaults": [{"document_type": "Country", **row}]},
			{"retention_defaults": [{"document_type": "Vital Signs", **row, "retention_years": -1}]},
			{"retention_defaults": [{"document_type": "Vital Signs", **row}] * 2},
		):
			with self.subTest(values=values), self.assertRaises(frappe.ValidationError):
				self.profile(**values).insert()

	def test_a_valid_profile_is_accepted(self):
		doc = self.profile(
			country="Ghana",
			time_zone="Africa/Accra",
			retention_defaults=[
				{
					"document_type": "Vital Signs",
					"retention_years": 5,
					"counted_from": "Record created",
					"legal_basis": "Synthetic",
				}
			],
		).insert()
		self.assertEqual(doc.name, "Ghana")

	def test_clinic_members_cant_read_profiles(self):
		self.assertNotIn(ZA, visible_names(self.admin["Z"], countries.PROFILE))
		self.assertNotIn(ZA, visible_names(self.admin["A"], countries.PROFILE))
		with on_host(self.z.company, self.admin["Z"]):
			self.assertFalse(frappe.has_permission(countries.PROFILE, "read", doc=ZA))
		with set_user(self.f.platform):
			self.assertTrue(frappe.has_permission(countries.PROFILE, "read", doc=ZA))
			frappe.get_doc(countries.PROFILE, ZA)

	def test_classification(self):
		self.assertEqual(scope.scope_of(countries.PROFILE), "platform")
		self.assertEqual(scope.scope_of(countries.DEFAULT_ROW), "via_parent")


class TestApplyProfile(CountryTestCase):
	def test_a_south_african_clinic_gets_its_retention_rules(self):
		rules = self.rules(self.z.company)
		self.assertTrue(set(UPSTREAM) <= set(rules))
		rule = rules["Vital Signs"]
		self.assertEqual(
			(rule.retention_years, rule.counted_from, rule.country), (6, "Patient's last record", ZA)
		)

	def test_a_rule_the_clinic_disabled_stays_off(self):
		rule = self.rules(self.z.company)["Clinical Procedure"]
		self.addCleanup(frappe.db.set_value, gdpr.RETENTION, rule.name, "disabled", 0)
		with on_host(self.z.company, self.admin["Z"]):
			doc = frappe.get_doc(gdpr.RETENTION, rule.name)
			doc.disabled = 1
			doc.save()
		countries.apply_profile(self.z.company)
		self.assertNotIn("Clinical Procedure", self.rules(self.z.company))
		self.assertEqual(
			frappe.db.count(
				gdpr.RETENTION, {"company": self.z.company, "document_type": "Clinical Procedure"}
			),
			1,
		)

	def test_applying_again_keeps_the_clinics_own_rules(self):
		frappe.delete_doc(gdpr.RETENTION, self.rules(self.z.company)["Lab Test"].name)
		own = _as_admin(
			self.z,
			self.admin["Z"],
			{
				"doctype": gdpr.RETENTION,
				"document_type": "Lab Test",
				"retention_years": 10,
				"counted_from": "Record created",
				"country": ZA,
				"legal_basis": "Synthetic: the clinic's own choice",
			},
		)
		self.assertEqual(countries.apply_profile(self.z.company), [])
		rules = self.rules(self.z.company)
		self.assertEqual((rules["Lab Test"].name, rules["Lab Test"].retention_years), (own.name, 10))
		active = {"company": self.z.company, "document_type": "Lab Test", "disabled": 0}
		self.assertEqual(frappe.db.count(gdpr.RETENTION, active), 1)

	def test_a_clinic_in_a_country_without_a_profile_gets_none(self):
		self.assertEqual(countries.apply_profile(self.f.A.company), [])

	def test_an_apps_default_is_applied_and_the_profile_wins(self):
		hook = {
			ZA: [
				{"document_type": "Patient", "retention_years": 3, "counted_from": "Record created"},
				{"document_type": "Lab Test", "retention_years": 20, "counted_from": "Record created"},
			]
		}
		with patch_hooks({"clinic_retention_defaults": hook}):
			defaults = countries.retention_defaults(ZA)
			self.assertEqual(defaults["Lab Test"]["retention_years"], 6)
			self.assertEqual(defaults["Patient"]["retention_years"], 3)
			self.assertEqual(defaults["Patient"]["legal_basis"], "POPIA")  # none given: the law
			made = countries.apply_profile(self.z.company)
		self.assertEqual([frappe.db.get_value(gdpr.RETENTION, n, "document_type") for n in made], ["Patient"])

	def test_only_platform_staff_reapply(self):
		with set_user(self.f.platform):
			self.assertEqual(countries.reapply_profile(self.z.company), [])
		with on_host(self.z.company, self.admin["Z"]), self.assertRaises(frappe.PermissionError):
			countries.reapply_profile(self.z.company)


class TestInformationOfficer(CountryTestCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_value("Clinic Account", self.z.company, "information_officer", None)

	def set_as_admin(self, user, company=None, admin=None):
		with on_host(company or self.z.company, admin or self.admin["Z"]):
			return countries.set_information_officer(user)

	def test_the_clinics_admin_names_a_staff_member(self):
		self.assertEqual(countries.information_officer(self.z.company), self.admin["Z"])  # primary contact
		self.set_as_admin(self.staff_z)
		self.assertEqual(
			frappe.db.get_value("Clinic Account", self.z.company, "information_officer"), self.staff_z
		)
		self.assertEqual(countries.information_officer(self.z.company), self.staff_z)

	def test_another_clinics_user_or_a_non_member_is_refused(self):
		stranger = make_user("stranger@nowhere.test", ["Physician"])
		for user in (self.admin["A"], stranger, "Administrator", self.f.platform):
			with self.subTest(user=user), self.assertRaises(frappe.ValidationError):
				self.set_as_admin(user)
			with (
				self.subTest(form=user),
				set_user(self.f.platform),
				self.assertRaises(frappe.ValidationError),
			):
				account = frappe.get_doc("Clinic Account", self.z.company)
				account.information_officer = user
				account.save()

	def test_only_the_clinics_admin_on_its_address_sets_it(self):
		for company, user in (
			(self.z.company, self.staff_z),  # staff, not admin
			(self.z.company, self.admin["A"]),  # another clinic's admin on this address
			(self.f.A.company, self.admin["Z"]),  # this admin on another address
		):
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				self.set_as_admin(self.staff_z, company=company, admin=user)
		with set_user(self.f.platform), self.assertRaises(frappe.PermissionError):
			countries.set_information_officer(self.staff_z)

	def test_a_portal_client_of_the_clinic_is_refused(self):
		client = make_user("client-z@clinic-z.test", [], user_type="Website User")
		if not frappe.db.exists("Patient", {"user_id": client}):
			frappe.get_doc(
				{
					"doctype": "Patient",
					"first_name": "Portal Patient Z",
					"sex": "Female",
					"company": self.z.company,
					"user_id": client,
				}
			).insert()
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(client), {self.z.company})
		with self.assertRaises(frappe.ValidationError):
			self.set_as_admin(client)

	def test_a_disabled_primary_contact_acts_for_nobody(self):
		frappe.db.set_value("User", self.admin["Z"], "enabled", 0)
		self.addCleanup(frappe.db.set_value, "User", self.admin["Z"], "enabled", 1)
		self.assertIsNone(countries.information_officer(self.z.company))

	def test_a_deactivated_officer_falls_back_to_the_primary_contact(self):
		self.set_as_admin(self.staff_z)
		frappe.db.set_value("User", self.staff_z, "enabled", 0)
		self.addCleanup(frappe.db.set_value, "User", self.staff_z, "enabled", 1)
		self.assertEqual(countries.information_officer(self.z.company), self.admin["Z"])
		# the account still saves: the officer is checked only when it changes
		with set_user(self.f.platform):
			account = frappe.get_doc("Clinic Account", self.z.company)
			account.clinic_name = "Synthetic ZA"
			account.save()


class TestBreachNotices(CountryTestCase):
	def breach(self, key="Z", **values):
		clinic = self.z if key == "Z" else self.f[key]
		return _as_admin(
			clinic,
			self.admin[key],
			{
				"doctype": gdpr.BREACH,
				"detected_on": add_to_date(now_datetime(), hours=-2),
				"description": "Synthetic: a laptop was left on a train.",
				"data_affected": "Synthetic: appointment times",
				"people_affected": 4,
				**values,
			},
		)

	def test_a_south_african_breach_runs_on_the_profiles_hours(self):
		self.set_profile(authority_notice_hours=48)
		record = self.breach()
		self.assertEqual(
			get_datetime(record.authority_deadline), add_to_date(get_datetime(record.aware_on), hours=48)
		)
		other = self.breach("A")
		self.assertEqual(
			get_datetime(other.authority_deadline), add_to_date(get_datetime(other.aware_on), hours=72)
		)

	def test_the_notice_carries_the_regulator_the_officer_and_the_facts_escaped(self):
		self.set_profile(regulator_contact="Synthetic: by the breach form at regulator.test")
		with on_host(self.z.company, self.admin["Z"]):
			countries.set_information_officer(self.staff_z)
		record = self.breach(
			consequences="Synthetic: calls & texts may follow",
			recommendations="Synthetic: ignore calls about appointments",
			unauthorised_party="Synthetic: unknown finder<script>alert(1)</script>",
			actions="Synthetic: the laptop was wiped remotely",
		)
		with on_host(self.z.company, self.admin["Z"]):
			html = gdpr.breach_notice(record.name, "authority")
			people = gdpr.breach_notice(record.name, "people")
		for text in (
			"Information Regulator (South Africa)",
			"Synthetic: by the breach form at regulator.test",
			"POPIA",
			self.staff_z,
			"Synthetic: appointment times",
			"Synthetic: calls &amp; texts may follow",
			"Synthetic: ignore calls about appointments",
			"Synthetic: unknown finder",
			"Synthetic: the laptop was wiped remotely",
		):
			self.assertIn(text, html)
		self.assertNotIn("<script>", html + people)
		self.assertIn("Synthetic: ignore calls about appointments", people)
		with on_host(self.z.company, self.admin["Z"]), self.assertRaises(frappe.ValidationError):
			gdpr.breach_notice(record.name, "press")

	def test_the_regulator_and_officer_names_are_escaped(self):
		self.set_profile(regulator_name="Synthetic <b>Regulator</b>")
		frappe.db.set_value("User", self.staff_z, "first_name", "Officer <i>Z</i>")
		with on_host(self.z.company, self.admin["Z"]):
			countries.set_information_officer(self.staff_z)
			html = gdpr.breach_notice(self.breach().name, "authority")
		self.assertIn("Synthetic &lt;b&gt;Regulator&lt;/b&gt;", html)
		self.assertNotIn("<b>", html)
		self.assertNotIn("<i>", html)

	def test_a_settled_deadline_isnt_rewritten(self):
		record = self.breach(authority_notification="Required")
		deadline = get_datetime(record.authority_deadline)
		with on_host(self.z.company, self.admin["Z"]):
			record.authority_notified_on = now_datetime()
			record.save()
		self.set_profile(authority_notice_hours=24)
		with on_host(self.z.company, self.admin["Z"]):
			record.reload()
			record.authority_reference = "Synthetic-REF-1"
			record.save()
		self.assertEqual(get_datetime(record.authority_deadline), deadline)

	def test_another_clinic_cant_have_the_notice(self):
		record = self.breach()
		with on_host(self.f.A.company, self.admin["A"]), self.assertRaises(frappe.PermissionError):
			gdpr.breach_notice(record.name, "authority")
		with on_host(self.f.A.company, self.admin["A"]), self.assertRaises(frappe.PermissionError):
			gdpr.breach_notice("no-such-record", "authority")

	def test_the_platforms_notice_names_the_regulator_and_reaches_the_officer(self):
		with on_host(self.z.company, self.admin["Z"]):
			countries.set_information_officer(self.staff_z)
		with set_user(self.f.platform):
			incident = frappe.get_doc(
				{
					"doctype": gdpr.INCIDENT,
					"title": "Synthetic incident",
					"detected_on": add_to_date(now_datetime(), hours=-5),
					"description": "Synthetic: a misdirected backup was readable for an hour.",
					"clinics": [{"company": self.z.company, "people_affected": 2}],
				}
			).insert()
			(record,) = gdpr.notify_breach(incident.name)
		alerts = frappe.get_all(
			"Notification Log",
			filters={"document_type": gdpr.BREACH, "document_name": record},
			fields=["for_user", "email_content"],
		)
		self.assertIn(self.staff_z, {a.for_user for a in alerts})
		self.assertIn("Information Regulator (South Africa)", alerts[0].email_content)
