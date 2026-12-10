"""Signup and provisioning (spec 3.1, 3.5, 5.1; specs/003-provisioning US1-US3).

Signup is a public, unauthenticated surface: these tests try to enumerate accounts, claim
existing slugs and Companies, replay tokens and leave half-made clinics behind.
"""

import hashlib
import importlib
import pkgutil
from contextlib import nullcontext
from itertools import combinations
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import add_to_date, now_datetime

from clinic_network import api, crypto, domains, lifecycle, provisioning, tenancy, transaction
from clinic_network.tests.fixtures import make_two_clinics
from clinic_network.tests.provisioning_helpers import (
	PLATFORM_DOMAIN,
	bulk_release,
	configure,
	confirmed_signup,
	guest_signup,
	guest_verify,
	mailbox,
	run_job,
	signup_by_slug,
	signup_values,
	unique_slug,
)

INVALID_LINK = "This link is invalid or has expired."


class ProvisioningCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		provisioning.ensure_setup()
		configure()

	def setUp(self):
		configure()
		frappe.cache.delete_keys("clinic_network:signup_mail:")


class TestSlugs(ProvisioningCase):
	def test_valid_slugs_are_normalised(self):
		for raw, expected in {" My-Clinic ": "my-clinic", "abc": "abc", "a1b2-c3": "a1b2-c3"}.items():
			with self.subTest(raw=raw):
				self.assertEqual(provisioning.check_slug(raw), expected)

	def test_malformed_and_reserved_slugs_are_refused(self):
		for slug in [
			"",
			"ab",
			"-abc",
			"abc-",
			"a_bc",
			"a.bc",
			"a bc",
			"xn--abc",
			"ab--cd",
			"x" * 41,
			"über",
			"www",
			"admin",
			"api",
			"platform",
			"mail",
			"signup",
			"mta-sts",
			"wpad",
			"sso",
			"payments",
			"m",
		]:
			with self.subTest(slug=slug), self.assertRaises(provisioning.SlugUnavailable):
				provisioning.check_slug(slug)

	def test_reserved_slugs_from_settings(self):
		configure(reserved_slugs="acme-health\nOther-Name")
		for slug in ("acme-health", "other-name"):
			with self.subTest(slug=slug), self.assertRaises(provisioning.SlugUnavailable):
				provisioning.check_slug(slug)

	def test_brand_names_are_reserved_in_slugs_and_clinic_names(self):
		configure(brand_names="Lumen")
		for slug in ("lumen", "lumen-care", "mylumen"):
			with self.subTest(slug=slug), self.assertRaises(provisioning.SlugUnavailable):
				provisioning.check_slug(slug)
		with mailbox(), self.assertRaises(frappe.ValidationError):
			guest_signup(**signup_values(clinic_name="The LUMEN Care Clinic"))

	def test_slug_of_an_existing_domain_is_taken(self):
		slug = unique_slug()
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": f"{slug}.{PLATFORM_DOMAIN}", "company": self.f.A.company}
		).insert()
		with self.assertRaises(provisioning.SlugUnavailable):
			provisioning.check_slug(slug)

	def test_slug_of_a_confirmed_signup_is_taken(self):
		with mailbox() as box:
			signup = confirmed_signup(box)
		with self.assertRaises(provisioning.SlugUnavailable):
			provisioning.check_slug(frappe.db.get_value("Clinic Signup", signup, "slug"))


class TestSignup(ProvisioningCase):
	def test_signup_records_a_pending_request_and_emails_a_link_only(self):
		values = signup_values()
		companies = frappe.db.count("Company")
		with mailbox() as box:
			guest_signup(**values)
		signup = signup_by_slug(values["slug"])
		self.assertEqual(signup.status, "Pending")
		self.assertEqual(signup.email, values["email"])
		self.assertFalse(signup.claimed_slug)
		self.assertFalse(signup.company)
		token = box.token_for(values["email"])
		self.assertIn(
			f"https://{PLATFORM_DOMAIN}/clinic-signup-verify?token=", box.to(values["email"])[0]["message"]
		)
		# only the token's hash is stored
		self.assertEqual(signup.token_hash, hashlib.sha256(token.encode()).hexdigest())
		self.assertNotIn(token, frappe.as_json(signup.as_dict()))
		self.assertEqual(frappe.db.count("Company"), companies)
		self.assertFalse(frappe.db.exists("User", values["email"]))
		self.assertFalse(frappe.db.exists("Clinic Domain", f"{values['slug']}.{PLATFORM_DOMAIN}"))

	def test_existing_account_gets_the_same_response_and_a_notice(self):
		new, existing = signup_values(), signup_values(email=self.f.A.staff)
		with mailbox() as box:
			response_new = guest_signup(**new)
			response_existing = guest_signup(**existing)
		self.assertEqual(response_new, response_existing)
		self.assertFalse(frappe.db.exists("Clinic Signup", {"email": self.f.A.staff}))
		(notice,) = box.to(self.f.A.staff)
		self.assertNotIn("token=", notice["message"])

	def test_email_is_case_insensitive_for_existing_accounts(self):
		with mailbox() as box:
			guest_signup(**signup_values(email=self.f.A.staff.upper()))
		self.assertFalse(frappe.db.exists("Clinic Signup", {"email": self.f.A.staff}))
		self.assertEqual(len(box.to(self.f.A.staff)), 1)

	def test_emails_per_address_are_capped_with_the_same_response(self):
		email = f"capped-{frappe.generate_hash(length=8)}@example.test"
		with mailbox() as box:
			responses = [
				guest_signup(**signup_values(email=email)) for _ in range(provisioning.MAILS_PER_ADDRESS + 2)
			]
		self.assertEqual(len(set(map(frappe.as_json, responses))), 1)
		self.assertEqual(len(box.to(email)), provisioning.MAILS_PER_ADDRESS)
		self.assertEqual(frappe.db.count("Clinic Signup", {"email": email}), provisioning.MAILS_PER_ADDRESS)

	def test_unavailable_slug_is_refused(self):
		with mailbox(), self.assertRaises(provisioning.SlugUnavailable):
			guest_signup(**signup_values(slug="admin"))

	def test_pending_signups_claim_nothing(self):
		slug = unique_slug()
		with mailbox():
			guest_signup(**signup_values(slug=slug))
			guest_signup(**signup_values(slug=slug, email=f"second@{slug}.example"))
		self.assertEqual(frappe.db.count("Clinic Signup", {"slug": slug, "status": "Pending"}), 2)

	def test_invalid_input_is_refused(self):
		cases = [
			{"email": "not-an-email"},
			{"clinic_name": "<script>alert(1)</script>"},
			{"clinic_name": "x"},
			{"clinic_name": "y" * 81},
			{"first_name": ""},
			{"country": "Atlantis"},
			{"country": "Italy"},  # not open for signup
		]
		for overrides in cases:
			with self.subTest(overrides=overrides), mailbox(), self.assertRaises(frappe.ValidationError):
				guest_signup(**signup_values(**overrides))

	def test_a_refused_name_says_which_field_and_what_a_name_may_hold(self):
		"""The old answer, "Enter your first and last name.", sent a tester back to fields they had
		filled: their names had a digit."""
		for overrides, field in (
			({"first_name": "Tes1"}, "your first name"),
			({"last_name": "Tester1"}, "your last name"),
			({"first_name": "A" * 61}, "your first name"),
		):
			with self.subTest(overrides=overrides), mailbox():
				with self.assertRaises(frappe.ValidationError) as caught:
					guest_signup(**signup_values(**overrides))
				self.assertIn(f"Check {field}: use letters only", str(caught.exception))
				self.assertIn("up to 60 characters", str(caught.exception))
		with mailbox(), self.assertRaises(frappe.ValidationError) as caught:
			guest_signup(**signup_values(first_name="  "))
		self.assertEqual(str(caught.exception), "Enter your first name.")
		frappe.clear_messages()

	def test_clinic_names_are_normalised_and_mixed_scripts_refused(self):
		fullwidth = "".join(chr(0xFEE0 + ord(c)) if c != " " else c for c in "Sunny  Clinic")
		values = signup_values(clinic_name=fullwidth)  # NFKC folds it to "Sunny Clinic"
		with mailbox():
			guest_signup(**values)
		self.assertEqual(signup_by_slug(values["slug"]).clinic_name, "Sunny Clinic")
		# Cyrillic Es, Greek Alpha among Latin letters
		for name in ("\u0421linic Look-alike", "Clinic \u0391lpha"):
			with self.subTest(name=name), mailbox(), self.assertRaises(frappe.ValidationError):
				guest_signup(**signup_values(clinic_name=name))
		self.assertEqual(provisioning.scripts_of("\u6771\u4eac\u30af\u30ea\u30cb\u30c3\u30af"), {"CJK"})

	def test_challenge_adapter_is_checked(self):
		verifier = lambda token, ip: token == "passed"  # noqa: E731
		with patch.object(provisioning, "_challenge_verifier", return_value=verifier), mailbox() as box:
			refused = signup_values()
			with self.assertRaises(frappe.ValidationError):
				guest_signup(**refused, challenge="failed")
			accepted = signup_values()
			guest_signup(**accepted, challenge="passed")
		self.assertFalse(frappe.db.exists("Clinic Signup", {"slug": refused["slug"]}))
		self.assertEqual(box.to(refused["email"]), [])
		self.assertTrue(frappe.db.exists("Clinic Signup", {"slug": accepted["slug"]}))

	def test_signup_is_off_until_a_person_switches_it_on(self):
		self.assertEqual(
			frappe.get_meta("Clinic Provisioning Settings").get_field("signup_enabled").default, "0"
		)

	def test_ipv6_addresses_are_counted_per_64(self):
		self.assertEqual(provisioning.ip_bucket("2001:db8:1:2::1"), "2001:db8:1:2::/64")
		self.assertEqual(provisioning.ip_bucket("2001:db8:1:2:ffff::9"), "2001:db8:1:2::/64")
		self.assertNotEqual(provisioning.ip_bucket("2001:db8:1:3::1"), "2001:db8:1:2::/64")
		self.assertEqual(provisioning.ip_bucket("203.0.113.7"), "203.0.113.7")
		self.assertEqual(provisioning.ip_bucket("::ffff:203.0.113.7"), "203.0.113.7")
		self.assertEqual(provisioning.ip_bucket(None), "unknown")

	def test_signup_is_refused_on_a_clinic_host(self):
		frappe.local.clinic_company = self.f.A.company
		try:
			with patch.object(tenancy, "in_request", return_value=True), mailbox() as box:
				with self.assertRaises(frappe.PermissionError):
					guest_signup(**signup_values())
				with self.assertRaises(frappe.PermissionError):
					guest_verify("whatever")
		finally:
			frappe.local.clinic_company = None
		self.assertEqual(box.sent, [])

	def test_signup_is_refused_when_off_or_unconfigured(self):
		configure(signup_enabled=0)
		unconfigured = patch.object(domains, "platform_domain", return_value="")
		for case in (nullcontext(), unconfigured):
			with case, mailbox() as box, self.assertRaises(frappe.ValidationError):
				guest_signup(**signup_values())
			self.assertEqual(box.sent, [])
			configure()

	def test_the_platform_domain_cant_be_changed_under_the_clinics(self):
		# Their subdomains would turn into "own" domains: no activation or support access there,
		# and each asked for a verification record, then withdrawn.
		self.assertTrue(frappe.db.exists("Clinic Domain", {"domain": ["like", f"%.{PLATFORM_DOMAIN}"]}))
		for value in ("other-platform.test", ""):
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				configure(platform_domain=value)
		configure(platform_domain=PLATFORM_DOMAIN.upper())  # the same domain, written differently

	def test_unconfirmed_signups_expire_and_are_deleted_later(self):
		with mailbox():
			expired, old, fresh = (signup_values() for _ in range(3))
			for values in (expired, old, fresh):
				guest_signup(**values)
		past = add_to_date(now_datetime(), hours=-1)
		frappe.db.set_value("Clinic Signup", {"slug": expired["slug"]}, "token_expires_on", past)
		frappe.db.set_value(
			"Clinic Signup",
			{"slug": old["slug"]},
			{"token_expires_on": past, "creation": add_to_date(now_datetime(), days=-31)},
			update_modified=False,
		)
		provisioning.expire_signups()
		doc = signup_by_slug(expired["slug"])
		self.assertEqual((doc.status, doc.token_hash), ("Expired", None))
		self.assertFalse(frappe.db.exists("Clinic Signup", {"slug": old["slug"]}))
		# gone for good: no Deleted Document copy of the name, email, address and IP
		self.assertFalse(frappe.get_all("Deleted Document", filters={"data": ["like", f"%{old['email']}%"]}))
		self.assertEqual(signup_by_slug(fresh["slug"]).status, "Pending")


class TestConfirmation(ProvisioningCase):
	def test_confirmation_claims_and_queues_the_job_once(self):
		values = signup_values()
		with mailbox() as box:
			guest_signup(**values)
			token = box.token_for(values["email"])
			with patch("frappe.enqueue") as enqueue:
				guest_verify(token)
				with self.assertRaisesRegex(frappe.ValidationError, INVALID_LINK):
					guest_verify(token)  # single use
		signup = signup_by_slug(values["slug"])
		self.assertEqual(signup.status, "Verified")
		self.assertEqual(signup.claimed_slug, values["slug"])
		self.assertEqual(signup.company, values["clinic_name"])
		self.assertFalse(signup.token_hash)
		enqueue.assert_called_once()
		args, kwargs = enqueue.call_args
		self.assertEqual(args[0], "clinic_network.provisioning.provision")
		self.assertEqual(kwargs["signup"], signup.name)
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertTrue(kwargs["deduplicate"])
		self.assertEqual(kwargs["job_id"], f"clinic-provision-{signup.name}")

	def test_wrong_and_expired_tokens_get_one_answer(self):
		values = signup_values()
		with mailbox() as box:
			guest_signup(**values)
		token = box.token_for(values["email"])
		signup = signup_by_slug(values["slug"])
		frappe.db.set_value(
			"Clinic Signup", signup.name, "token_expires_on", add_to_date(now_datetime(), hours=-1)
		)
		with patch("frappe.enqueue") as enqueue:
			for attempt in ("", "x" * 43, token):
				with (
					self.subTest(token=attempt),
					self.assertRaisesRegex(frappe.ValidationError, INVALID_LINK),
				):
					guest_verify(attempt)
		enqueue.assert_not_called()
		self.assertEqual(signup_by_slug(values["slug"]).status, "Pending")

	def test_only_the_first_confirmation_claims_a_slug(self):
		slug = unique_slug()
		first, second = signup_values(slug=slug), signup_values(slug=slug, email=f"second@{slug}.example")
		with mailbox() as box:
			guest_signup(**first)
			guest_signup(**second)
			with patch("frappe.enqueue") as enqueue:
				guest_verify(box.token_for(first["email"]))
				with self.assertRaises(provisioning.SlugUnavailable):
					guest_verify(box.token_for(second["email"]))
		self.assertEqual(enqueue.call_count, 1)
		self.assertEqual(frappe.db.count("Clinic Signup", {"claimed_slug": slug}), 1)
		self.assertEqual(
			frappe.db.get_value("Clinic Signup", {"email": second["email"]}, "status"), "Pending"
		)

	def test_confirmations_over_the_platform_cap_are_held_for_a_platform_admin(self):
		since = add_to_date(now_datetime(), hours=-1)
		queued = frappe.db.count(
			"Clinic Signup", {"status": ["in", provisioning.QUEUED], "verified_on": [">=", since]}
		)
		configure(max_clinics_per_hour=queued + 1)
		frappe.cache.delete_keys("clinic_network:signup_hold_reported")
		first, second = signup_values(), signup_values()
		with mailbox() as box:
			guest_signup(**first)
			guest_signup(**second)
			with patch("frappe.enqueue") as enqueue:
				guest_verify(box.token_for(first["email"]))
				guest_verify(box.token_for(second["email"]))
		self.assertEqual(enqueue.call_count, 1)
		held = signup_by_slug(second["slug"])
		self.assertEqual(held.status, "Held")
		self.assertEqual(held.claimed_slug, second["slug"])  # its address stays reserved meanwhile
		self.assertTrue(
			frappe.db.exists(
				"Notification Log", {"for_user": self.f.platform, "document_type": "Clinic Signup"}
			)
		)
		with set_user(self.f.platform), patch("frappe.enqueue") as enqueue:
			provisioning.retry(held.name)
		enqueue.assert_called_once()
		self.assertEqual(signup_by_slug(second["slug"]).status, "Verified")

	def test_a_country_closed_since_the_signup_cannot_confirm(self):
		values = signup_values(country="Germany")
		with mailbox() as box:
			guest_signup(**values)
			configure(signup_countries="United States")
			with patch("frappe.enqueue") as enqueue, self.assertRaises(frappe.ValidationError):
				guest_verify(box.token_for(values["email"]))
		enqueue.assert_not_called()
		self.assertEqual(signup_by_slug(values["slug"]).status, "Pending")

	def test_an_existing_company_name_is_never_claimed(self):
		with mailbox() as box:
			signup = confirmed_signup(box, clinic_name=self.f.A.company)
		slug = frappe.db.get_value("Clinic Signup", signup, "slug")
		self.assertEqual(
			frappe.db.get_value("Clinic Signup", signup, "company"), f"{self.f.A.company} ({slug})"
		)

	def test_an_email_that_became_an_account_cannot_confirm(self):
		values = signup_values()
		with mailbox() as box:
			guest_signup(**values)
			frappe.get_doc({"doctype": "User", "email": values["email"], "first_name": "Late"}).insert()
			with patch("frappe.enqueue") as enqueue, self.assertRaises(frappe.ValidationError):
				guest_verify(box.token_for(values["email"]))
		enqueue.assert_not_called()


class TestProvisioning(ProvisioningCase):
	def provisioned(self, **overrides):
		with mailbox() as box:
			name = confirmed_signup(box, **overrides)
			run_job(name)
		signup = frappe.get_doc("Clinic Signup", name)
		return signup, box

	def test_job_builds_the_clinic(self):
		signup, _box = self.provisioned()
		company, domain = signup.company, f"{signup.slug}.{PLATFORM_DOMAIN}"
		self.assertEqual(signup.status, "Provisioned")
		self.assertTrue(signup.provisioned_on)
		self.assertTrue(frappe.db.exists("Company", company))

		account = frappe.get_doc("Clinic Account", company)
		# the default plan, Profile, has no trial (A1c; a chosen plan's trial: test_signup_plans)
		self.assertEqual((account.plan_code, account.status), ("Profile", lifecycle.ACTIVE))
		self.assertEqual(account.clinic_name, signup.clinic_name)
		self.assertEqual(account.primary_contact, signup.email)
		(event,) = frappe.get_all(
			"Clinic Lifecycle Event",
			filters={"company": company},
			fields=["from_status", "to_status", "source", "reason"],
		)
		self.assertEqual((event.from_status or "", event.to_status, event.source), ("", "Active", "Signup"))
		self.assertIn(signup.name, event.reason)

		domain_doc = frappe.get_doc("Clinic Domain", domain)
		self.assertEqual(
			(domain_doc.company, domain_doc.is_primary, domain_doc.dns_verified, domain_doc.tls_status),
			(company, 1, 1, "Active"),
		)
		self.assertEqual(tenancy.clinic_for_host(domain), company)

		(unit,) = frappe.get_all(
			"Healthcare Service Unit",
			filters={"company": company, "is_group": 1, "parent_healthcare_service_unit": ["is", "set"]},
			fields=["name", "is_virtual"],
		)
		self.assertEqual(unit.is_virtual, 1)
		self.assertEqual(frappe.db.count("Healthcare Practitioner", {"company": company}), 1)

		roles = set(frappe.get_roles(signup.email))
		self.assertTrue({"Clinic Admin", "Healthcare Administrator"} <= roles)
		self.assertFalse(roles & {"System Manager", "Administrator", "Platform Admin", "Platform Billing"})
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(signup.email), frozenset({company}))
		with set_user(signup.email):
			self.assertEqual(frappe.defaults.get_user_default("Company"), company)

	def test_physical_location_gets_its_address(self):
		signup, _box = self.provisioned(address_line1="1 Synthetic Street", city="Testville", pincode="12345")
		(unit,) = frappe.get_all(
			"Healthcare Service Unit",
			filters={
				"company": signup.company,
				"is_group": 1,
				"parent_healthcare_service_unit": ["is", "set"],
			},
			fields=["name", "is_virtual"],
		)
		self.assertEqual(unit.is_virtual, 0)
		addresses = frappe.get_all(
			"Dynamic Link",
			filters={
				"parenttype": "Address",
				"link_doctype": "Healthcare Service Unit",
				"link_name": unit.name,
			},
			pluck="parent",
		)
		self.assertEqual(len(addresses), 1)
		self.assertEqual(frappe.db.get_value("Address", addresses[0], "company"), signup.company)

	def test_clinic_account_exists_before_any_clinic_user(self):
		seen = []
		original = tenancy.validate_user_permission

		def recording(doc, method=None):
			seen.append(doc.for_value in tenancy.clinic_companies())
			return original(doc, method)

		with patch.object(tenancy, "validate_user_permission", side_effect=recording):
			signup, _box = self.provisioned()
		self.assertTrue(seen)
		self.assertTrue(all(seen))
		account_created = frappe.db.get_value("Clinic Account", signup.company, "creation")
		self.assertLessEqual(account_created, frappe.db.get_value("User", signup.email, "creation"))

	def test_data_key_works_for_the_clinic_only(self):
		signup, _box = self.provisioned()
		value = api.encrypt("synthetic value", signup.company)
		self.assertEqual(api.decrypt(value, signup.company), "synthetic value")
		with self.assertRaises(crypto.ClinicDecryptionError):
			api.decrypt(value, self.f.A.company)

	def test_activation_link_is_on_the_clinic_address_and_only_its_hash_is_stored(self):
		signup, box = self.provisioned()
		host, token = box.activation_for(signup.email)
		self.assertEqual(host, f"{signup.slug}.{PLATFORM_DOMAIN}")
		self.assertGreaterEqual(len(token), 43)  # 256 bits, URL-safe base64
		self.assertEqual(signup.activation_hash, hashlib.sha256(token.encode()).hexdigest())
		self.assertNotIn(token, frappe.as_json(signup.as_dict()))
		days_left = (frappe.utils.get_datetime(signup.activation_expires_on) - now_datetime()).days
		self.assertIn(days_left, (6, 7))
		# no Frappe reset key exists until the link is used: its 20 minutes start at the click
		self.assertFalse(frappe.db.get_value("User", signup.email, "reset_password_key"))
		self.assertNotIn("update-password", box.to(signup.email)[0]["message"])

	def test_admin_sees_only_their_clinic(self):
		signup, _box = self.provisioned()
		tenancy.clear_membership_cache()
		with set_user(signup.email):
			practitioners = set(frappe.get_list("Healthcare Practitioner", pluck="name"))
		own = set(
			frappe.get_all("Healthcare Practitioner", filters={"company": signup.company}, pluck="name")
		)
		self.assertEqual(practitioners, own)
		self.assertNotIn(self.f.A.practitioner, practitioners)

	def test_a_second_run_changes_nothing(self):
		signup, _box = self.provisioned()
		counts = lambda: (  # noqa: E731
			frappe.db.count("Company", {"name": signup.company}),
			frappe.db.count("Clinic Lifecycle Event", {"company": signup.company}),
			frappe.db.count("Healthcare Practitioner", {"company": signup.company}),
			frappe.db.count("Healthcare Service Unit", {"company": signup.company}),
			frappe.db.count("User Permission", {"for_value": signup.company}),
		)
		before = counts()
		with mailbox() as box:
			run_job(signup.name)
		self.assertEqual(counts(), before)
		self.assertEqual(box.sent, [])

	def test_an_existing_company_is_never_adopted(self):
		from clinic_network.tests.fixtures import make_company

		with mailbox() as box:
			name = confirmed_signup(box)
			claimed = frappe.db.get_value("Clinic Signup", name, "company")
			make_company(
				claimed, frappe.generate_hash(length=6).upper()
			)  # created by someone else after the claim
			run_job(name)
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Failed")
		self.assertFalse(frappe.db.exists("Clinic Account", claimed))

	def test_open_countries_provision_without_a_commit(self):
		# The commit guard is on during the build: a regional setup that changed the schema would
		# fail the signup. United States has a regional setup, Germany none.
		for country in ("United States", "Germany"):
			with self.subTest(country=country):
				signup, _box = self.provisioned(country=country)
				self.assertEqual((signup.status, signup.error), ("Provisioned", None))

	def test_regional_fields_are_created_only_for_open_countries(self):
		with (
			patch("erpnext.regional.united_states.setup.make_custom_fields") as us,
			patch("erpnext.regional.italy.setup.make_custom_fields") as italy,
		):
			provisioning.ensure_regional_fields()
		us.assert_called_once()
		italy.assert_not_called()

	def test_conflicting_regions_cannot_be_open_together(self):
		for pair in ("Italy\nUnited Arab Emirates", "United States\nSouth Africa\nUnited Arab Emirates"):
			with self.subTest(pair=pair), self.assertRaises(frappe.ValidationError):
				configure(signup_countries=pair)
		with patch.object(provisioning, "ensure_regional_fields"):  # no schema change in this test
			configure(signup_countries="Italy\nSouth Africa")

	def test_conflicting_regions_match_the_pinned_erpnext(self):
		"""Upstream contract: which regional setups define the same Custom Field differently."""
		from clinic_network.clinic_network.doctype.clinic_provisioning_settings.clinic_provisioning_settings import (
			CONFLICTING_REGIONS,
		)

		def fields_of(module):
			with patch.object(module, "create_custom_fields") as create:
				module.make_custom_fields()
			found = {}
			for doctypes, fields in create.call_args.args[0].items():
				for doctype in (doctypes,) if isinstance(doctypes, str) else doctypes:
					for df in (fields,) if isinstance(fields, dict) else fields:
						found[(doctype, df["fieldname"])] = dict(df)
			return found

		regional = importlib.import_module("erpnext.regional")
		by_country = {}
		for info in pkgutil.iter_modules(regional.__path__):
			try:
				module = importlib.import_module(f"erpnext.regional.{info.name}.setup")
			except ImportError:
				continue
			if hasattr(module, "make_custom_fields"):
				by_country[info.name.replace("_", " ").title()] = fields_of(module)
		conflicts = {
			frozenset({a, b})
			for a, b in combinations(sorted(by_country), 2)
			if any(
				by_country[a][key] != by_country[b][key]
				for key in by_country[a].keys() & by_country[b].keys()
			)
		}
		self.assertEqual(conflicts, set(CONFLICTING_REGIONS))

	def test_a_country_closed_since_the_confirmation_is_not_provisioned(self):
		with mailbox() as box:
			name = confirmed_signup(box, country="Germany")
			configure(signup_countries="United States")
			run_job(name)
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Failed")
		self.assertFalse(frappe.db.exists("Company", frappe.db.get_value("Clinic Signup", name, "company")))

	def test_the_commit_guard_fires_every_time_and_a_swallowed_error_still_fails_the_build(self):
		original = provisioning._create_company

		def swallowing(doc):
			for _attempt in range(2):
				try:
					frappe.db.commit()
				except provisioning.CommitDuringBuild:
					frappe.clear_messages()
				else:
					raise AssertionError("a commit went through during the build")
			return original(doc)

		with mailbox() as box:
			name = confirmed_signup(box)
			with patch.object(provisioning, "_create_company", side_effect=swallowing):
				run_job(name)
		signup = frappe.get_doc("Clinic Signup", name)
		self.assertEqual(signup.status, "Failed")
		self.assertIn("CommitDuringBuild", signup.error)

	def test_a_tree_rebuild_that_would_commit_fails_the_build_cleanly(self):
		# ERPNext rebuilds the whole Account tree for every new Company with Frappe's
		# commit-on-many-writes switched on: past max_writes_per_transaction it commits.
		original = provisioning._create_company

		def rebuilding(doc):
			company = original(doc)
			frappe.db.auto_commit_on_many_writes = 1  # as frappe.utils.nestedset.rebuild_tree does
			frappe.db.transaction_writes = frappe.db.MAX_WRITES_PER_TRANSACTION + 1
			frappe.db.set_value("Company", company, "phone_no", "000")  # the write that tips it over
			raise AssertionError("the commit went through")

		with mailbox() as box:
			name = confirmed_signup(box)
			with patch.object(provisioning, "_create_company", side_effect=rebuilding):
				run_job(name)
		signup = frappe.get_doc("Clinic Signup", name)
		self.assertEqual(signup.status, "Failed")
		self.assertIn("CommitDuringBuild", signup.error)
		self.assertFalse(frappe.db.auto_commit_on_many_writes)  # not left on for what follows
		self.assertFalse(frappe.flags.clinic_provisioning_build)

	def test_a_job_that_never_finishes_is_given_up_after_three_attempts(self):
		with mailbox() as box:
			name = confirmed_signup(box)
		frappe.db.set_value("Clinic Signup", name, "attempts", provisioning.MAX_ATTEMPTS)  # killed workers
		with patch.object(provisioning, "_build") as build:
			run_job(name)
		build.assert_not_called()
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Failed")
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": self.f.platform, "document_name": name})
		)
		with set_user(self.f.platform), patch("frappe.enqueue"):
			provisioning.retry(name)  # a person looked: the count starts again
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, ["status", "attempts"]), ("Verified", 0))

	def held(self, box, **values):
		name = confirmed_signup(box, **values)
		frappe.db.set_value("Clinic Signup", name, "status", "Held")
		return name

	def test_held_signups_can_be_released_together(self):
		with mailbox() as box:
			names = [self.held(box) for _ in range(2)]
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			provisioning.release_held()
		with mailbox() as box, set_user(self.f.platform):
			with self.assertRaises(frappe.ValidationError):
				provisioning.release_held()  # everything, by accident: refused
			self.assertEqual(frappe.db.get_value("Clinic Signup", names[0], "status"), "Held")
			self.assertGreaterEqual(bulk_release(all=1)[0], 2)
		for name in names:
			status, slug, email = frappe.db.get_value(
				"Clinic Signup", name, ["status", "claimed_slug", "email"]
			)
			self.assertEqual((status, slug), ("Released", None))
			(notice,) = box.to(email)  # told to sign up again
			self.assertIn("sign up again", notice["message"])

	def test_held_signups_can_be_released_by_window_network_or_email_domain(self):
		with mailbox() as box:
			same_net = self.held(box, email=f"a-{unique_slug()}@flood.example")
			same_domain = self.held(box, email=f"b-{unique_slug()}@flood.example")
			same_net_too = self.held(box)
			old = self.held(box)
		frappe.db.set_value("Clinic Signup", same_net, "request_ip", "2001:db8:9:9::1")
		frappe.db.set_value("Clinic Signup", same_net_too, "request_ip", "2001:db8:9:9::beef")
		frappe.db.set_value("Clinic Signup", same_domain, "request_ip", "203.0.113.9")
		frappe.db.set_value("Clinic Signup", old, "verified_on", add_to_date(now_datetime(), days=-3))
		names = (same_net, same_net_too, same_domain, old)
		statuses = lambda: tuple(frappe.db.get_value("Clinic Signup", n, "status") for n in names)  # noqa: E731
		with mailbox(), set_user(self.f.platform):
			bulk_release(ip="2001:db8:9:9::77")  # one IPv6 /64
			self.assertEqual(statuses(), ("Released", "Released", "Held", "Held"))
			bulk_release(email_domain="FLOOD.example")
			self.assertEqual(statuses(), ("Released", "Released", "Released", "Held"))
			bulk_release(since=str(add_to_date(now_datetime(), days=-1)))  # nothing recent is left
			self.assertEqual(statuses()[3], "Held")
			bulk_release(until=str(add_to_date(now_datetime(), days=-1)))
			self.assertEqual(statuses()[3], "Released")

	def status(self, name):
		return frappe.db.get_value("Clinic Signup", name, "status")

	def bulk_notices(self):
		return frappe.get_all(
			"Notification Log",
			filters={"for_user": self.f.platform, "subject": ["like", "Bulk release finished%"]},
			pluck="subject",
		)

	def test_bulk_release_runs_in_the_background_in_chunks(self):
		# After a flood there can be thousands: one request transaction would hit the web worker's
		# timeout or Frappe's write limit.
		with mailbox() as box:
			names = [self.held(box, email=f"{i}-{unique_slug()}@chunks.example") for i in range(5)]
		with mailbox(), set_user(self.f.platform), patch.object(provisioning, "RELEASE_CHUNK", 2):
			with patch("frappe.enqueue") as enqueue:
				self.assertEqual(provisioning.release_held(email_domain="chunks.example"), 5)
			self.assertEqual({self.status(name) for name in names}, {"Held"})  # nothing in the request
			self.assertEqual(enqueue.call_args.args[0], "clinic_network.provisioning.release_held_job")
			self.assertEqual(enqueue.call_args.kwargs["queue"], "long")
			_count, commits = bulk_release(email_domain="chunks.example")
		self.assertEqual(commits.call_count, 4)  # one per chunk (2 + 2 + 1), then the report
		self.assertEqual({self.status(name) for name in names}, {"Released"})

	def test_bulk_release_leaves_changed_rows_alone_and_reports(self):
		with mailbox() as box:
			retried, failed, gone, held = (
				self.held(box, email=f"{i}-{unique_slug()}@changed.example") for i in range(4)
			)

		def meanwhile():  # between the request and the job
			frappe.db.set_value("Clinic Signup", retried, "status", "Verified")  # a person retried it
			frappe.db.set_value("Clinic Signup", failed, "status", "Failed")
			frappe.delete_doc("Clinic Signup", gone, force=True, ignore_permissions=True)

		before = len(self.bulk_notices())
		with mailbox() as box, set_user(self.f.platform):
			count, _commits = bulk_release(before_job=meanwhile, email_domain="changed.example")
		self.assertEqual(count, 4)
		# the bulk release is for held signups only: a failed one is a person's decision
		self.assertEqual(
			(self.status(retried), self.status(failed), self.status(held)), ("Verified", "Failed", "Released")
		)
		self.assertEqual(len(box.sent), 1)
		notices = self.bulk_notices()
		self.assertEqual(len(notices), before + 1)  # the Platform Admin who asked is told the outcome
		self.assertIn("1 released", notices[0])
		self.assertIn("3 left alone", notices[0])
		# a signup that is gone is not a failure: nothing to look at in the Error Log
		self.assertFalse(
			frappe.db.exists("Error Log", {"reference_doctype": "Clinic Signup", "reference_name": gone})
		)

	def test_one_row_that_fails_does_not_undo_the_batch(self):
		with mailbox() as box:
			first, bad, last = (self.held(box, email=f"{i}-{unique_slug()}@bad.example") for i in range(3))
		release = provisioning._release

		def flaky(doc):
			if doc.name == bad:
				raise RuntimeError("synthetic failure")
			return release(doc)

		with mailbox(), set_user(self.f.platform), patch.object(provisioning, "_release", side_effect=flaky):
			bulk_release(email_domain="bad.example")
		self.assertEqual(
			(self.status(first), self.status(bad), self.status(last)), ("Released", "Held", "Released")
		)
		self.assertTrue(
			frappe.db.exists("Error Log", {"reference_doctype": "Clinic Signup", "reference_name": bad})
		)
		self.assertIn("2 released", self.bulk_notices()[0])

	def test_a_record_missing_while_releasing_is_a_failure_like_any_other(self):
		# Only the signup itself being gone means there is nothing to release. Anything else that
		# isn't found while it is released (a linked record, say) is something to look into.
		with mailbox() as box:
			bad = self.held(box, email=f"x-{unique_slug()}@missing.example")

		def missing(doc):
			raise frappe.DoesNotExistError("synthetic: a linked record is gone")

		with (
			mailbox(),
			set_user(self.f.platform),
			patch.object(provisioning, "_release", side_effect=missing),
		):
			bulk_release(email_domain="missing.example")
		self.assertEqual(self.status(bad), "Held")
		self.assertTrue(
			frappe.db.exists("Error Log", {"reference_doctype": "Clinic Signup", "reference_name": bad})
		)

	def test_a_row_that_fails_queues_nothing_for_the_commit(self):
		# Frappe's own rollback to a savepoint keeps what the row queued (an after-commit job, say):
		# it would run at the chunk's commit for a release that was undone.
		with mailbox() as box:
			bad = self.held(box, email=f"x-{unique_slug()}@queued.example")

		def after_commit():
			raise AssertionError("ran for a release that was undone")

		def queue_then_fail(doc):
			frappe.db.after_commit.add(after_commit)
			raise RuntimeError("synthetic failure")

		failing = patch.object(provisioning, "_release", side_effect=queue_then_fail)
		with mailbox(), set_user(self.f.platform), failing:
			bulk_release(email_domain="queued.example")
		self.assertEqual(self.status(bad), "Held")
		self.assertNotIn(after_commit, frappe.db.after_commit._functions)

	def test_a_lost_transaction_costs_one_chunk_and_the_job_goes_on(self):
		# A deadlock undoes the whole transaction: the chunk so far. The earlier chunks are
		# committed and the later ones still run. Here a savepoint stands for each commit, and the
		# "deadlock" rolls back to the last one, as the server would to the transaction's start.
		with mailbox() as box:
			done, undone, lost, later = (
				self.held(box, email=f"{i}-{unique_slug()}@lost.example") for i in range(4)
			)
		names, release, chunk_start = [done, undone, lost, later], provisioning._release, "chunk_start"

		def commit():
			frappe.db.savepoint(chunk_start)

		def deadlock_on_one(doc):
			if doc.name == lost:
				frappe.db.rollback(save_point=chunk_start)
				raise transaction.TransactionLost(rolled_back=True)
			return release(doc)

		before = len(self.bulk_notices())
		with mailbox(), set_user(self.f.platform), patch.object(provisioning, "RELEASE_CHUNK", 1):
			provisioning._release_chunk([done])  # an earlier chunk, committed for good
		commit()
		with (
			mailbox(),
			set_user(self.f.platform),
			patch.object(provisioning, "RELEASE_CHUNK", 2),
			patch.object(provisioning, "_commit", side_effect=commit),
			patch.object(provisioning, "_release", side_effect=deadlock_on_one),
		):
			provisioning.release_held_job(names=names[1:], requested_by=self.f.platform)
		self.assertEqual(self.status(done), "Released")  # committed before the loss
		self.assertEqual((self.status(undone), self.status(lost)), ("Held", "Held"))  # the lost chunk
		self.assertEqual(self.status(later), "Released")  # the job went on
		notices = self.bulk_notices()
		self.assertEqual(len(notices), before + 1)
		self.assertIn("1 released, 2 left alone", notices[0])

	def test_a_transaction_that_cannot_be_rolled_back_ends_the_job(self):
		# The connection is gone: the transaction is lost and even the rollback fails. Nothing more
		# can be committed on it, so the job must end rather than go on to the next chunk.
		with mailbox() as box:
			lost, later = (self.held(box, email=f"{i}-{unique_slug()}@gone.example") for i in range(2))

		def lose_the_transaction(doc):
			raise transaction.TransactionLost(rolled_back=False)

		with mailbox(), set_user(self.f.platform), patch.object(provisioning, "RELEASE_CHUNK", 1):
			with (
				patch.object(provisioning, "_release", side_effect=lose_the_transaction),
				patch.object(frappe.db, "rollback", side_effect=RuntimeError("connection gone")),
				self.assertRaises(transaction.TransactionLost),
			):
				bulk_release(email_domain="gone.example")
		self.assertEqual((self.status(lost), self.status(later)), ("Held", "Held"))

	def test_bulk_release_refuses_an_invalid_ip(self):
		# "unknown" is what a signup without an address is counted under: as a filter it would match
		# every such row.
		with mailbox() as box:
			name = self.held(box)
		frappe.db.set_value("Clinic Signup", name, "request_ip", None)
		with set_user(self.f.platform), patch("frappe.enqueue") as enqueue:
			for ip in ("unknown", "not-an-ip", "203.0.113", " "):
				with self.subTest(ip=ip), self.assertRaises(frappe.ValidationError):
					provisioning.release_held(ip=ip)
		enqueue.assert_not_called()
		self.assertEqual(self.status(name), "Held")

	def test_release_goes_through_when_its_notice_cannot_be_sent(self):
		with mailbox() as box:
			name = self.held(box)
		no_mail = patch.object(
			provisioning, "_send_mail", side_effect=frappe.OutgoingEmailError("no account")
		)
		with set_user(self.f.platform), no_mail:
			provisioning.release(name)  # cleaning up must not depend on outgoing mail
		self.assertEqual(self.status(name), "Released")
		self.assertTrue(frappe.db.exists("Error Log", {"method": ["like", f"%{name}%release notice%"]}))

	def test_resend_is_offered_until_the_admin_has_a_password(self):
		signup, _box = self.provisioned()
		doc = frappe.get_doc("Clinic Signup", signup.name)
		doc.run_method("onload")
		self.assertTrue(doc.get_onload("awaits_activation"))
		# the link was used but the password never set (Frappe's 20 minutes ran out): still offered
		frappe.db.set_value("Clinic Signup", signup.name, "activated_on", now_datetime())
		doc = frappe.get_doc("Clinic Signup", signup.name)
		doc.run_method("onload")
		self.assertTrue(doc.get_onload("awaits_activation"))

		from frappe.utils.password import update_password

		update_password(signup.email, "Synthetic-Pass-4-Tests!")
		doc = frappe.get_doc("Clinic Signup", signup.name)
		doc.run_method("onload")
		self.assertFalse(doc.get_onload("awaits_activation"))

	def test_token_lookups_are_indexed(self):
		meta = frappe.get_meta("Clinic Signup")
		for field in ("token_hash", "activation_hash"):
			with self.subTest(field=field):
				self.assertTrue(meta.get_field(field).search_index)

	def test_platform_admin_resends_the_activation_link(self):
		signup, box = self.provisioned()
		_host, first = box.activation_for(signup.email)
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			provisioning.resend_activation(signup.name)
		# even when the clinic's primary domain is its own: whoever controls that domain's DNS
		# must not receive the token
		subdomain = f"{signup.slug}.{PLATFORM_DOMAIN}"
		frappe.db.set_value("Clinic Domain", subdomain, "is_primary", 0)
		frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": f"www.{signup.slug}.example",
				"company": signup.company,
				"is_primary": 1,
				"dns_verified": 1,
				"tls_status": "Active",
			}
		).insert()
		with mailbox() as again, set_user(self.f.platform):
			provisioning.resend_activation(signup.name)
		host, second = again.activation_for(signup.email)
		self.assertEqual(host, subdomain)
		self.assertNotEqual(first, second)
		signup.reload()
		self.assertEqual(
			signup.activation_hash, hashlib.sha256(second.encode()).hexdigest()
		)  # the old link is dead

		# without a verified platform subdomain nothing is sent (never a fallback to another domain)
		frappe.db.set_value("Clinic Domain", subdomain, "dns_verified", 0)
		with mailbox() as none, set_user(self.f.platform), self.assertRaises(frappe.ValidationError):
			provisioning.resend_activation(signup.name)
		self.assertEqual(none.sent, [])
		frappe.db.set_value("Clinic Domain", subdomain, "dns_verified", 1)

		from frappe.utils.password import update_password

		update_password(signup.email, "Synthetic-Pass-4-Tests!")
		with mailbox() as none, set_user(self.f.platform), self.assertRaises(frappe.ValidationError):
			provisioning.resend_activation(signup.name)
		self.assertEqual(none.sent, [])

	def test_the_build_fails_rather_than_send_a_link_elsewhere(self):
		with mailbox() as box:
			name = confirmed_signup(box)
			with patch("clinic_network.passwords.platform_subdomain", return_value=None):
				run_job(name)
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Failed")
		self.assertFalse([m for m in box.sent if "clinic-activate" in m["message"]])

	def test_released_slug_can_be_signed_up_again_but_never_a_clinics(self):
		from clinic_network.tests.fixtures import make_company

		with mailbox() as box:
			name = confirmed_signup(box)
			make_company(
				frappe.db.get_value("Clinic Signup", name, "company"), frappe.generate_hash(length=6).upper()
			)
			run_job(name)  # fails: the Company appeared
		slug = frappe.db.get_value("Clinic Signup", name, "slug")
		with self.assertRaises(provisioning.SlugUnavailable):
			provisioning.check_slug(slug)
		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			provisioning.release(name)
		with mailbox() as box, set_user(self.f.platform):
			provisioning.release(name)
		self.assertEqual(len(box.sent), 1)  # the signer is told to sign up again
		self.assertEqual(
			frappe.db.get_value("Clinic Signup", name, ["status", "claimed_slug", "company"]),
			("Released", None, None),
		)
		self.assertEqual(provisioning.check_slug(slug), slug)
		provisioned, _box = self.provisioned()
		with set_user(self.f.platform), self.assertRaises(frappe.ValidationError):
			provisioning.release(provisioned.name)

	def test_released_signups_are_deleted_after_the_retention_period(self):
		with mailbox() as box:
			name = confirmed_signup(box)
		frappe.db.set_value("Clinic Signup", name, "status", "Held")
		with mailbox(), set_user(self.f.platform):
			provisioning.release(name)
		old = add_to_date(now_datetime(), days=-(provisioning.SIGNUP_RETENTION_DAYS + 1))
		frappe.db.set_value("Clinic Signup", name, "creation", old, update_modified=False)
		provisioning.expire_signups()
		self.assertFalse(frappe.db.exists("Clinic Signup", name))
		self.assertFalse(
			frappe.db.exists("Deleted Document", {"deleted_doctype": "Clinic Signup", "deleted_name": name})
		)

	def test_a_lost_job_is_queued_again(self):
		with mailbox() as box:
			stale, fresh = confirmed_signup(box), confirmed_signup(box)
		two_hours_ago = add_to_date(now_datetime(), hours=-2)
		frappe.db.set_value("Clinic Signup", stale, "modified", two_hours_ago, update_modified=False)
		with patch("frappe.enqueue") as enqueue:
			provisioning.requeue_stale()
		queued = {call.kwargs["signup"]: call.kwargs for call in enqueue.call_args_list}
		self.assertIn(stale, queued)
		self.assertNotIn(fresh, queued)
		self.assertEqual(queued[stale]["job_id"], f"clinic-provision-{stale}")
		self.assertTrue(queued[stale]["deduplicate"])

	def test_only_platform_admins_retry(self):
		with self.assertRaises(frappe.PermissionError), set_user(self.f.A.staff):
			provisioning.retry("anything")


class TestPractitionerUserGuard(ProvisioningCase):
	"""Clinic admins hold Healthcare Administrator, which can write Healthcare Practitioner.user_id;
	Marley's own check would tell them whether another clinic's user exists or is disabled."""

	def link(self, user_id, company=...):
		values = {
			"doctype": "Healthcare Practitioner",
			"first_name": f"Linked {frappe.generate_hash(length=6)}",
			"user_id": user_id,
		}
		if company is not ...:
			values["company"] = company
		with set_user(self.f.A.staff):
			return frappe.get_doc(values).insert()

	def test_only_the_clinics_own_staff_can_be_linked_and_refusals_look_alike(self):
		messages = []
		# Without a company the record is stamped only after the permission check; an empty string
		# also skips Frappe's default from the user's Company permission.
		companies = (self.f.A.company, ..., "", None)
		for company in companies:
			for user_id in (self.f.B.staff, "nobody@nowhere.test", self.f.A.client, "Administrator"):
				with (
					self.subTest(user_id=user_id, company=company),
					self.assertRaises(frappe.PermissionError) as caught,
				):
					self.link(user_id, company)
				messages.append(str(caught.exception))
				frappe.clear_messages()
		self.assertEqual(len(messages), 16)
		self.assertEqual(len(set(messages)), 1)
		# The clinic's own staff pass the guard. (Marley then adds a User Permission, which only a
		# platform user may create, so the link itself is made by the platform for now.)
		own = make_user_in_clinic(self.f.A.company)
		practitioner = frappe.get_doc(
			{
				"doctype": "Healthcare Practitioner",
				"first_name": "Own",
				"company": self.f.A.company,
				"user_id": own,
			}
		)
		self.assertTrue(provisioning._practitioner_user_allowed(practitioner))
		practitioner.insert()  # as Administrator
		with set_user(self.f.A.staff):
			self.assertTrue(
				frappe.has_permission("Healthcare Practitioner", "write", doc=practitioner)
			)  # unchanged
			practitioner.user_id = self.f.B.staff  # changing an existing link is checked too
			with self.assertRaises(frappe.PermissionError):
				practitioner.save()
			frappe.clear_messages()


def make_user_in_clinic(company):
	from clinic_network.tests.fixtures import grant_clinic, make_user

	user = make_user(f"linked-{frappe.generate_hash(length=6).lower()}@clinic-a.test", ["Physician"])
	grant_clinic(user, company)
	tenancy.clear_membership_cache()
	return user


class TestProvisioningFailure(IntegrationTestCase):
	"""A real failure: the job's own commit and rollback, so fixtures are committed first."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		provisioning.ensure_setup()
		configure()
		frappe.db.commit()

	def test_failure_rolls_everything_back_and_is_reported_then_retry_completes(self):
		with mailbox() as box:
			name = confirmed_signup(box)
		frappe.db.commit()
		signup = frappe.get_doc("Clinic Signup", name)
		company, email = signup.company, signup.email

		with (
			mailbox() as box,
			patch.object(provisioning, "_create_practitioner", side_effect=RuntimeError("synthetic failure")),
		):
			provisioning.provision(name)
		signup.reload()
		self.assertEqual(signup.status, "Failed")
		self.assertIn("synthetic failure", signup.error)
		self.assertEqual(signup.attempts, 1)
		for doctype, filters in [
			("Company", {"name": company}),
			("Clinic Account", {"company": company}),
			("Clinic Lifecycle Event", {"company": company}),
			("Clinic Domain", {"company": company}),
			("Healthcare Service Unit", {"company": company}),
			("User", {"name": email}),
			("User Permission", {"for_value": company}),
		]:
			with self.subTest(doctype=doctype):
				self.assertFalse(frappe.db.exists(doctype, filters))
		self.assertEqual(box.sent, [])
		self.assertTrue(
			frappe.db.exists("Error Log", {"reference_doctype": "Clinic Signup", "reference_name": name})
		)
		self.assertTrue(
			frappe.db.exists(
				"Notification Log",
				{"for_user": self.f.platform, "document_type": "Clinic Signup", "document_name": name},
			)
		)

		with set_user(self.f.platform), patch("frappe.enqueue") as enqueue:
			provisioning.retry(name)
		enqueue.assert_called_once()
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Verified")
		with mailbox() as box:
			provisioning.provision(name)
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Provisioned")
		self.assertEqual(lifecycle.status_of(company), lifecycle.ACTIVE)  # Profile: no trial
		self.assertEqual(len(box.to(email)), 1)

	def test_a_commit_inside_the_company_insert_aborts_the_build(self):
		# ERPNext's regional setup can change the schema (DDL commits first) inside Company.insert.
		with mailbox() as box:
			name = confirmed_signup(box)
		frappe.db.commit()
		company = frappe.db.get_value("Clinic Signup", name, "company")
		ddl = lambda company, country: frappe.db.sql_ddl("select 1")  # noqa: E731
		with (
			mailbox(),
			patch("erpnext.setup.doctype.company.company.install_country_fixtures", side_effect=ddl),
		):
			provisioning.provision(name)
		self.assertEqual(frappe.db.get_value("Clinic Signup", name, "status"), "Failed")
		self.assertIn("CommitDuringBuild", frappe.db.get_value("Clinic Signup", name, "error"))
		self.assertFalse(frappe.db.exists("Company", company))
		self.assertFalse(frappe.db.exists("Clinic Account", {"company": company}))
