"""Custom domains: a clinic adds its own domain with only a DNS change (spec 3.1, 12 Phase 2;
specs/003-provisioning US4). DNS and TLS go through adapters; tests use fakes."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import add_days, now_datetime

from clinic_network import domains, provisioning, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.provisioning_helpers import PLATFORM_DOMAIN, configure

RECORDS: dict[str, list[str]] = {}


def fake_txt(name):
	return list(RECORDS.get(name, []))


def own_domain(label: str) -> str:
	return f"{label}-{frappe.generate_hash(length=6).lower()}.example"


class DomainCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		provisioning.ensure_setup()
		cls.admin_a = make_user("clinic-admin-a@clinic-a.test", ["Clinic Admin"])
		grant_clinic(cls.admin_a, cls.f.A.company)
		cls.admin_b = make_user("clinic-admin-b@clinic-b.test", ["Clinic Admin"])
		grant_clinic(cls.admin_b, cls.f.B.company)
		tenancy.clear_membership_cache()

	def setUp(self):
		configure()
		RECORDS.clear()
		patcher = patch.object(domains, "txt_records", side_effect=fake_txt)
		patcher.start()
		self.addCleanup(patcher.stop)
		commit = patch.object(domains, "_commit")
		commit.start()
		self.addCleanup(commit.stop)

	def add(self, user, domain):
		with set_user(user):
			return domains.add_domain(domain)

	def publish(self, domain, company):
		RECORDS[domains.txt_name(domain)] = [domains.verification_token(company, domain)]


class TestAddingDomains(DomainCase):
	def test_admin_adds_a_domain_and_gets_the_record_to_publish(self):
		domain = own_domain("www.a")
		result = self.add(self.admin_a, domain.upper())
		doc = frappe.get_doc("Clinic Domain", domain)
		self.assertEqual(
			(doc.company, doc.dns_verified, doc.is_primary, doc.tls_status),
			(self.f.A.company, 0, 0, "Pending"),
		)
		self.assertEqual(result["txt_name"], f"_clinic-verify.{domain}")
		self.assertEqual(result["txt_value"], domains.verification_token(self.f.A.company, domain))
		self.assertTrue(result["txt_value"].startswith("clinic-verify="))
		self.assertIsNone(tenancy.clinic_for_host(domain))

	def test_tokens_differ_per_clinic_and_domain(self):
		d1, d2 = own_domain("one"), own_domain("two")
		tokens = {
			domains.verification_token(self.f.A.company, d1),
			domains.verification_token(self.f.B.company, d1),
			domains.verification_token(self.f.A.company, d2),
		}
		self.assertEqual(len(tokens), 3)

	def test_refused_hosts(self):
		pending_b = own_domain("pending.b")
		self.add(self.admin_b, pending_b)
		for domain in [
			self.f.B.domain,  # verified, another clinic's
			pending_b,  # pending, another clinic's
			self.f.A.domain,  # already the clinic's own
			f"someone.{PLATFORM_DOMAIN}",
			PLATFORM_DOMAIN,
			"10.0.0.1",
			"[::1]",
			"localhost",
			"bad_host.example",
			"-a.example",
			"a." + "b" * 64 + ".example",
			"",
		]:
			with self.subTest(domain=domain), self.assertRaises(frappe.ValidationError):
				self.add(self.admin_a, domain)

	def test_only_clinic_admins_add_domains(self):
		for user in (self.f.A.staff, self.f.platform, "Guest"):
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				self.add(user, own_domain("nope"))

	def test_a_clinic_that_cannot_write_cannot_add(self):
		with (
			patch("clinic_network.lifecycle.can", return_value=False),
			self.assertRaises(frappe.PermissionError),
		):
			self.add(self.admin_a, own_domain("suspended"))

	def test_listing_shows_only_the_clinics_domains(self):
		a, b = own_domain("list.a"), own_domain("list.b")
		self.add(self.admin_a, a)
		self.add(self.admin_b, b)
		with set_user(self.admin_a):
			listed = {d["domain"]: d for d in domains.list_domains()}
		self.assertIn(a, listed)
		self.assertIn(self.f.A.domain, listed)
		self.assertNotIn(b, listed)
		self.assertNotIn(self.f.B.domain, listed)
		self.assertEqual(listed[a]["txt_value"], domains.verification_token(self.f.A.company, a))
		self.assertNotIn("txt_value", listed[self.f.A.domain])  # verified: nothing to publish


class TestVerification(DomainCase):
	def test_missing_or_foreign_token_leaves_the_domain_unverified(self):
		domain = own_domain("verify")
		self.add(self.admin_a, domain)
		with patch("frappe.enqueue") as enqueue, set_user(self.admin_a):
			self.assertFalse(domains.check_domain(domain)["dns_verified"])
			self.publish(domain, self.f.B.company)  # B's token for A's domain
			self.assertFalse(domains.check_domain(domain)["dns_verified"])
			self.publish(domain, self.f.A.company)
			self.assertTrue(domains.check_domain(domain)["dns_verified"])
		self.assertEqual(tenancy.clinic_for_host(domain), self.f.A.company)
		enqueue.assert_called_once()
		args, kwargs = enqueue.call_args
		self.assertEqual(args[0], "clinic_network.domains.request_certificate")
		self.assertEqual(kwargs["domain"], domain)
		self.assertTrue(kwargs["enqueue_after_commit"])

	def test_another_clinic_cannot_check_or_remove_a_domain(self):
		domain = own_domain("theirs")
		self.add(self.admin_a, domain)
		self.publish(domain, self.f.A.company)
		with set_user(self.admin_b):
			with self.assertRaises(frappe.DoesNotExistError):
				domains.check_domain(domain)
			with self.assertRaises(frappe.DoesNotExistError):
				domains.remove_domain(domain)
		self.assertEqual(frappe.db.get_value("Clinic Domain", domain, "dns_verified"), 0)

	def test_hourly_job_verifies_pending_domains(self):
		domain, other = own_domain("hourly"), own_domain("hourly-unpublished")
		self.add(self.admin_a, domain)
		self.add(self.admin_a, other)
		self.publish(domain, self.f.A.company)
		with patch("frappe.enqueue"):
			domains.verify_pending()
		self.assertEqual(frappe.db.get_value("Clinic Domain", domain, "dns_verified"), 1)
		self.assertEqual(frappe.db.get_value("Clinic Domain", other, "dns_verified"), 0)

	def test_unverified_claims_expire(self):
		old, recent = own_domain("old"), own_domain("recent")
		self.add(self.admin_b, old)
		self.add(self.admin_b, recent)
		frappe.db.set_value(
			"Clinic Domain", old, "creation", add_days(now_datetime(), -8), update_modified=False
		)
		with patch("frappe.enqueue"):
			domains.verify_pending()
		self.assertFalse(frappe.db.exists("Clinic Domain", old))
		self.assertTrue(frappe.db.exists("Clinic Domain", recent))
		self.assertTrue(frappe.db.exists("Clinic Domain", self.f.B.domain))  # verified ones stay
		self.add(self.admin_a, old)  # the expired claim no longer blocks the real owner

	def test_remove_own_unverified_domain_but_not_the_primary(self):
		domain = own_domain("remove")
		self.add(self.admin_a, domain)
		with set_user(self.admin_a):
			domains.remove_domain(domain)
			with self.assertRaises(frappe.ValidationError):
				domains.remove_domain(self.f.A.domain)
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))


class TestCertificates(DomainCase):
	def verified(self, label):
		domain = own_domain(label)
		self.add(self.admin_a, domain)
		self.publish(domain, self.f.A.company)
		with patch("frappe.enqueue"), set_user(self.admin_a):
			domains.check_domain(domain)
		return domain

	def test_active_certificate_makes_the_domain_primary(self):
		domain = self.verified("tls")
		with patch.object(domains, "_issuer", return_value=lambda d: "Active"):
			domains.request_certificate(domain)
		self.assertEqual(
			frappe.db.get_value("Clinic Domain", domain, ["tls_status", "is_primary"]), ("Active", 1)
		)
		self.assertEqual(frappe.db.get_value("Clinic Domain", self.f.A.domain, "is_primary"), 0)
		self.assertEqual(tenancy.clinic_for_host(self.f.A.domain), self.f.A.company)  # still resolves

	def test_failed_certificate_is_reported(self):
		domain = self.verified("tls-failed")
		with patch.object(domains, "_issuer", return_value=lambda d: "Failed"):
			domains.request_certificate(domain)
		self.assertEqual(
			frappe.db.get_value("Clinic Domain", domain, ["tls_status", "is_primary"]), ("Failed", 0)
		)
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": self.f.platform, "document_name": domain})
		)

	def test_default_issuer_waits_for_a_person(self):
		domain = self.verified("tls-manual")
		domains.request_certificate(domain)
		self.assertEqual(frappe.db.get_value("Clinic Domain", domain, "tls_status"), "Pending")
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": self.f.platform, "document_name": domain})
		)
		with set_user(self.admin_a), self.assertRaises(frappe.PermissionError):
			domains.set_tls_status(domain, "Active")
		with set_user(self.f.platform):
			domains.set_tls_status(domain, "Active")
		self.assertEqual(
			frappe.db.get_value("Clinic Domain", domain, ["tls_status", "is_primary"]), ("Active", 1)
		)

	def test_issuer_hook_is_used(self):
		with patch(
			"frappe.get_hooks",
			return_value=[
				"clinic_network.domains.manual_tls_issuer",
				"clinic_network.tests.test_domains.fake_txt",
			],
		):
			self.assertIs(domains._issuer(), fake_txt)


class TestClinicDomainGuards(DomainCase):
	def insert(self, domain, company=None):
		return frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": domain, "company": company or self.f.A.company}
		).insert()

	def test_company_cannot_change(self):
		doc = self.insert(own_domain("move"))
		doc.company = self.f.B.company
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_platform_domain_and_reserved_labels_are_refused_for_everyone(self):
		for domain in (PLATFORM_DOMAIN, f"www.{PLATFORM_DOMAIN}", f"admin.{PLATFORM_DOMAIN}"):
			with self.subTest(domain=domain), self.assertRaises(frappe.ValidationError):
				self.insert(domain)

	def test_malformed_hosts_are_refused(self):
		for domain in ("bad_host.example", "10.0.0.1", "nodot", "a..b.example"):
			with self.subTest(domain=domain), self.assertRaises(frappe.ValidationError):
				self.insert(domain)
