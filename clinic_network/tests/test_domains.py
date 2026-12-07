"""Custom domains: a clinic adds its own domain with only a DNS change (spec 3.1, 12 Phase 2;
specs/003-provisioning US4). DNS and TLS go through adapters; tests use fakes."""

from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import redis
from frappe.sessions import hash_sid
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import add_days, add_to_date, now_datetime
from frappe.utils.password import check_password, get_decrypted_password, set_encrypted_password

from clinic_network import domains, lifecycle, passwords, provisioning, sessions, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.provisioning_helpers import PLATFORM_DOMAIN, configure, confirmed_signup, mailbox

RECORDS: dict[str, list[str]] = {}
REAL_TXT_RECORDS = domains.txt_records  # DomainCase replaces it with fake_txt
CLAIM = "Clinic Domain Claim"
HOLD = "Clinic Reset Hold"
PASSWORD = "Synthetic-Domain-Pass-4-Tests!"


def fake_txt(name):
	return list(RECORDS.get(name, []))


def broken_resolver(name):
	"""A `clinic_dns_resolver` hook with a bug."""
	raise KeyError("synthetic resolver bug")


def domains_unreachable(name):
	"""Clinics' domains give no answer; the platform's own resolver works (the control lookup)."""
	if name.startswith(domains.TXT_PREFIX):
		raise domains.DnsLookupFailed(name)
	return []


@contextmanager
def domain_mail():
	"""Captures the emails the domain jobs send (domains._send_mail)."""
	sent = []

	def capture(recipients, subject, message):
		sent.append({"to": recipients, "subject": subject, "message": message})

	with patch.object(domains, "_send_mail", side_effect=capture):
		yield sent


def own_domain(label: str) -> str:
	return f"{label}-{frappe.generate_hash(length=6).lower()}.example"


@contextmanager
def archived(company: str):
	"""`company` is Archived (purged, or about to be); every other clinic is as it is."""
	real = lifecycle.status_of
	status = patch.object(
		lifecycle, "status_of", side_effect=lambda c: lifecycle.ARCHIVED if c == company else real(c)
	)
	with status:
		yield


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
		for target in (
			patch.object(domains, "txt_records", side_effect=fake_txt),
			patch.object(domains, "_commit"),
		):
			target.start()
			self.addCleanup(target.stop)

	def add(self, user, domain):
		with set_user(user):
			return domains.add_domain(domain)

	def check(self, user, domain):
		with set_user(user), patch("frappe.enqueue"):
			return domains.check_domain(domain)

	def publish(self, domain, company):
		RECORDS[domains.txt_name(domain)] = [domains.verification_token(company, domain)]

	def verified(self, label, user=None, company=None):
		domain = own_domain(label)
		self.add(user or self.admin_a, domain)
		self.publish(domain, company or self.f.A.company)
		self.check(user or self.admin_a, domain)
		return domain


class TestAddingDomains(DomainCase):
	def test_admin_claims_a_domain_and_gets_the_record_to_publish(self):
		domain = own_domain("www.a")
		result = self.add(self.admin_a, domain.upper())
		claim = frappe.get_doc(CLAIM, {"domain": domain})
		self.assertEqual((claim.company, claim.status), (self.f.A.company, "Pending"))
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))  # a claim reserves nothing
		self.assertEqual(result["txt_name"], f"_clinic-verify.{domain}")
		self.assertEqual(result["txt_value"], domains.verification_token(self.f.A.company, domain))
		self.assertTrue(result["txt_value"].startswith("clinic-verify="))
		self.assertIn("Keep this record published", result["note"])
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
		for domain in [
			self.f.B.domain,  # verified, another clinic's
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

	def test_a_pending_claim_reserves_nothing_and_the_first_to_verify_wins(self):
		contested = own_domain("contested")
		self.add(self.admin_b, contested)  # B claims a domain it can't verify
		self.add(self.admin_a, contested)  # the real owner can still claim it
		self.publish(contested, self.f.A.company)
		self.assertTrue(self.check(self.admin_a, contested)["dns_verified"])
		self.assertEqual(frappe.db.get_value("Clinic Domain", contested, "company"), self.f.A.company)
		self.assertFalse(frappe.db.exists(CLAIM, {"domain": contested, "company": self.f.B.company}))
		with self.assertRaises(frappe.ValidationError):
			self.add(self.admin_b, contested)  # now taken

	def test_pending_claims_are_capped_per_clinic(self):
		pending = frappe.db.count(CLAIM, {"company": self.f.A.company, "status": "Pending"})
		for i in range(domains.PENDING_CLAIMS_PER_CLINIC - pending):
			self.add(self.admin_a, own_domain(f"cap{i}"))
		with self.assertRaises(frappe.ValidationError):
			self.add(self.admin_a, own_domain("one-too-many"))

	def test_only_clinic_admins_manage_domains(self):
		for user in (self.f.A.staff, self.f.platform, "Guest"):
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError), set_user(user):
				domains.add_domain(own_domain("nope"))
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError), set_user(user):
				domains.list_domains()

	def test_a_clinic_that_cannot_write_cannot_add_check_or_remove(self):
		domain = own_domain("suspended")
		self.add(self.admin_a, domain)
		self.publish(domain, self.f.A.company)
		with patch("clinic_network.lifecycle.can", return_value=False), set_user(self.admin_a):
			for call in (domains.add_domain, domains.check_domain, domains.remove_domain):
				with self.subTest(call=call.__name__), self.assertRaises(frappe.PermissionError):
					call(domain)
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))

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

	def test_errors_never_repeat_markup(self):
		payload = "<img src=x onerror=alert(1)>.example"
		with set_user(self.admin_a):
			for call in (domains.add_domain, domains.check_domain, domains.remove_domain):
				with self.subTest(call=call.__name__), self.assertRaises(frappe.ValidationError) as caught:
					call(payload)
				self.assertNotIn("<img", str(caught.exception))
				frappe.clear_messages()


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
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))

	def test_hourly_job_verifies_pending_claims(self):
		domain, other = own_domain("hourly"), own_domain("hourly-unpublished")
		self.add(self.admin_a, domain)
		self.add(self.admin_a, other)
		self.publish(domain, self.f.A.company)
		with patch("frappe.enqueue"):
			domains.verify_pending()
		self.assertEqual(frappe.db.get_value("Clinic Domain", domain, "dns_verified"), 1)
		self.assertFalse(frappe.db.exists("Clinic Domain", other))
		self.assertTrue(frappe.db.get_value(CLAIM, {"domain": other}, "last_checked_on"))

	def test_a_pending_claim_of_an_archived_clinic_never_verifies(self):
		# Archived is final (purged, or about to be). A claim that verified would give the clinic a
		# host again, after the purge too. Nothing is looked up; the claim expires like any other.
		a = self.f.A.company
		domain = own_domain("archived-claim")
		self.add(self.admin_a, domain)
		self.publish(domain, a)
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		with (
			archived(a),
			patch("frappe.enqueue") as enqueue,
			patch.object(domains, "txt_records", side_effect=fake_txt) as lookup,
		):
			self.assertFalse(domains.verify_claim(frappe.get_doc(CLAIM, claim)))
			domains.verify_pending()  # the hourly job
			lookup.assert_not_called()
			self.assertFalse(frappe.db.exists("Clinic Domain", domain))
			self.assertIsNone(tenancy.clinic_for_host(domain))
			self.assertEqual(frappe.db.get_value(CLAIM, claim, "status"), "Pending")
			enqueue.assert_not_called()  # no certificate request
			self.assertFalse(frappe.db.exists("Error Log", {"reference_name": claim}))
			frappe.db.set_value(CLAIM, claim, "creation", add_days(now_datetime(), -8), update_modified=False)
			domains.verify_pending()
		self.assertFalse(frappe.db.exists(CLAIM, claim))
		# another clinic's claim on the same domain verifies as before
		self.add(self.admin_b, domain)
		self.publish(domain, self.f.B.company)
		with archived(a):
			self.check(self.admin_b, domain)
		self.assertEqual(tenancy.clinic_for_host(domain), self.f.B.company)

	def test_hourly_job_stops_at_its_time_budget(self):
		self.add(self.admin_a, own_domain("budget"))
		with patch.object(domains, "JOB_BUDGET_SECONDS", -1), patch.object(domains, "verify_claim") as verify:
			domains.verify_pending()
		verify.assert_not_called()

	def test_a_check_that_fails_queues_nothing_for_the_commit(self):
		# e.g. the certificate request that a verification queues for after the commit
		def after_commit():
			raise AssertionError("ran for a check that was undone")

		def queue_then_fail():
			frappe.db.after_commit.add(after_commit)
			raise RuntimeError("synthetic failure")

		domains._isolated("synthetic", queue_then_fail)
		self.assertNotIn(after_commit, frappe.db.after_commit._functions)
		self.assertTrue(frappe.db.exists("Error Log", {"reference_name": "synthetic"}))

	def test_unverified_claims_expire(self):
		old, recent = own_domain("old"), own_domain("recent")
		self.add(self.admin_b, old)
		self.add(self.admin_b, recent)
		frappe.db.set_value(
			CLAIM, {"domain": old}, "creation", add_days(now_datetime(), -8), update_modified=False
		)
		with patch("frappe.enqueue"):
			domains.verify_pending()
		self.assertFalse(frappe.db.exists(CLAIM, {"domain": old}))
		self.assertTrue(frappe.db.exists(CLAIM, {"domain": recent}))

	def test_remove_own_claim_or_domain_but_not_the_primary(self):
		pending, verified = own_domain("remove"), self.verified("remove-verified")
		self.add(self.admin_a, pending)
		with set_user(self.admin_a):
			domains.remove_domain(pending)
			domains.remove_domain(verified)
			with self.assertRaises(frappe.ValidationError):
				domains.remove_domain(self.f.A.domain)
		self.assertFalse(frappe.db.exists(CLAIM, {"domain": pending}))
		self.assertFalse(frappe.db.exists("Clinic Domain", verified))
		self.assertFalse(frappe.db.exists(CLAIM, {"domain": verified}))


class TestRecheck(DomainCase):
	def test_lapsed_domain_is_withdrawn_after_the_grace_period(self):
		self.undo_afterwards()
		for other in frappe.get_all("Clinic Domain", filters={"company": self.f.A.company}, pluck="name"):
			if domains.platform_label(other):  # another module's fixture: this clinic has none here
				frappe.db.set_value("Clinic Domain", other, "dns_verified", 0)
		staff = self.session_of(self.f.A.staff)
		domain = self.verified("lapse")
		with patch.object(domains, "_issuer", return_value=lambda d: "Active"):
			domains.request_certificate(domain)  # primary now
		RECORDS.clear()  # the clinic no longer publishes its record
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		for _day in range(domains.RECHECK_FAILURES):
			domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))  # failures, but within 72 h
		failing_since = add_to_date(now_datetime(), hours=-(domains.RECHECK_GRACE_HOURS + 1))
		frappe.db.set_value(CLAIM, claim, "failing_since", failing_since)
		domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(frappe.db.exists(CLAIM, claim))
		self.assertEqual(frappe.db.get_value("Clinic Domain", self.f.A.domain, "is_primary"), 1)
		# it was the clinic's primary domain: most sessions were on it, and may have been sent to
		# whoever holds it now
		self.assertFalse(self.has_session(staff))
		for user in (self.admin_a, self.f.platform):  # the clinic, and the platform (nginx, certificate)
			with self.subTest(user=user):
				self.assertTrue(
					frappe.db.exists(
						"Notification Log", {"for_user": user, "document_name": self.f.A.company}
					)
				)

	def test_a_dns_outage_does_not_count_against_a_domain(self):
		domain, pending = self.verified("outage"), own_domain("outage-pending")
		self.add(self.admin_a, pending)
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		failing_since = add_to_date(now_datetime(), hours=-(domains.RECHECK_GRACE_HOURS + 1))
		frappe.db.set_value(
			CLAIM, claim, {"failures": domains.RECHECK_FAILURES, "failing_since": failing_since}
		)
		with patch.object(domains, "txt_records", side_effect=domains.DnsLookupFailed("synthetic outage")):
			domains.recheck_verified()
			self.assertFalse(self.check(self.admin_a, pending)["dns_verified"])  # no error, just not verified
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))  # one more real failure would withdraw it
		self.assertEqual(frappe.db.get_value(CLAIM, claim, "failures"), domains.RECHECK_FAILURES)

	def test_a_domain_whose_dns_stays_unreachable_is_withdrawn_after_two_weeks(self):
		domain = self.verified("lame")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.recheck_verified()
			self.assertTrue(frappe.db.get_value(CLAIM, claim, "unreachable_since"))
			almost = add_to_date(now_datetime(), days=-(domains.UNREACHABLE_DAYS - 1))
			frappe.db.set_value(CLAIM, claim, "unreachable_since", almost)
			domains.recheck_verified()
			self.assertTrue(frappe.db.exists("Clinic Domain", domain))
			long_ago = add_to_date(now_datetime(), days=-(domains.UNREACHABLE_DAYS + 1))
			frappe.db.set_value(CLAIM, claim, "unreachable_since", long_ago)
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(frappe.db.exists(CLAIM, claim))
		# the clinic is told what happened: its DNS, not its verification record
		subjects = frappe.get_all(
			"Notification Log",
			filters={
				"for_user": self.admin_a,
				"document_name": self.f.A.company,
				"subject": ["like", f"%{domain}%"],
			},
			pluck="subject",
		)
		self.assertTrue(subjects)
		self.assertTrue(all("DNS no longer answers" in subject for subject in subjects), subjects)
		self.assertFalse(any("verification record" in subject for subject in subjects), subjects)

	def test_a_platform_dns_outage_never_withdraws_domains(self):
		# The platform's own resolver is down: every lookup fails, the control lookup included.
		domain = self.verified("resolver-down")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		outage = patch.object(domains, "txt_records", side_effect=domains.DnsLookupFailed("resolver down"))
		with outage:
			domains.recheck_verified()
			self.assertIsNone(frappe.db.get_value(CLAIM, claim, "unreachable_since"))  # not even counted
			long_ago = add_to_date(now_datetime(), days=-(domains.UNREACHABLE_DAYS + 1))
			frappe.db.set_value(CLAIM, claim, "unreachable_since", long_ago)  # a spell that began earlier
			domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		self.assertTrue(frappe.db.exists(CLAIM, claim))

	def undo_afterwards(self):
		"""These tests change the fixture clinic's domains: put everything back for the next test."""
		savepoint = f"test_{frappe.generate_hash(length=10)}"
		frappe.db.savepoint(savepoint)

		def undo():
			frappe.db.rollback(save_point=savepoint)
			tenancy.clear_domain_cache()

		self.addCleanup(undo)

	def only_domain(self, label):
		"""A verified domain that is clinic A's only one (a clinic set up by hand, with no platform
		subdomain), and its claim."""
		self.undo_afterwards()
		domain = self.verified(label)
		others = frappe.get_all(
			"Clinic Domain", filters={"company": self.f.A.company, "name": ["!=", domain]}, pluck="name"
		)
		for other in others:
			frappe.db.set_value("Clinic Domain", other, "dns_verified", 0)
		tenancy.clear_domain_cache()
		return domain, frappe.db.get_value(CLAIM, {"domain": domain}, "name")

	def overdue(self, claim, unreachable=False):
		"""The claim's domain is due for withdrawal at the next re-check."""
		if unreachable:
			long_ago = add_to_date(now_datetime(), days=-(domains.UNREACHABLE_DAYS + 1))
			frappe.db.set_value(CLAIM, claim, "unreachable_since", long_ago)
		else:
			failing_since = add_to_date(now_datetime(), hours=-(domains.RECHECK_GRACE_HOURS + 1))
			frappe.db.set_value(
				CLAIM, claim, {"failures": domains.RECHECK_FAILURES, "failing_since": failing_since}
			)

	def notices(self, user, domain):
		return frappe.get_all(
			"Notification Log",
			filters={"for_user": user, "subject": ["like", f"%{domain}%"]},
			pluck="subject",
		)

	def test_a_clinics_only_domain_is_kept_for_a_bounded_grace_period_then_withdrawn(self):
		# A lapsed domain can be registered again by someone else, who would then receive the
		# clinic's logins. Keeping it for ever "so the clinic stays reachable" is not an option.
		domain, claim = self.only_domain("only")
		RECORDS.clear()  # its record is gone
		self.overdue(claim)
		with domain_mail() as mail:
			domains.recheck_verified()
		# kept for now, and the count is not started again
		self.assertEqual(tenancy.clinic_for_host(domain), self.f.A.company)
		failures, failing_since, due = frappe.db.get_value(
			CLAIM, claim, ["failures", "failing_since", "withdrawal_due_since"]
		)
		self.assertGreater(failures, domains.RECHECK_FAILURES)
		self.assertTrue(failing_since and due)
		# the platform and the clinic are told, the clinic by email too (it may be unable to sign in)
		self.assertTrue(self.notices(self.f.platform, domain))
		self.assertTrue(self.notices(self.admin_a, domain))
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertFalse([m for m in mail if self.admin_b in m["to"]])  # another clinic hears nothing
		self.assertFalse(self.notices(self.admin_b, domain))
		self.assertIn(domains.txt_name(domain), notice["message"])
		self.assertIn(domains.verification_token(self.f.A.company, domain), notice["message"])
		self.assertIn(f"{domains.ONLY_DOMAIN_GRACE_DAYS} days", notice["message"])

		# the next days: still kept, and nobody is told again
		told = len(self.notices(self.f.platform, domain)), len(self.notices(self.admin_a, domain))
		with domain_mail() as mail:
			domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		self.assertEqual(
			(len(self.notices(self.f.platform, domain)), len(self.notices(self.admin_a, domain))), told
		)
		self.assertFalse(mail)

		# the grace period is over: the clinic gets a platform subdomain and the domain is withdrawn
		almost = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS - 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", almost)
		domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with domain_mail() as mail:
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(frappe.db.exists(CLAIM, claim))
		self.assertIsNone(tenancy.clinic_for_host(domain))
		(subdomain,) = frappe.get_all(
			"Clinic Domain", filters={"company": self.f.A.company, "dns_verified": 1}, pluck="name"
		)
		label = domains.platform_label(subdomain)
		self.assertTrue(label and provisioning._SLUG.fullmatch(label), subdomain)
		self.assertEqual(frappe.db.get_value("Clinic Domain", subdomain, "is_primary"), 1)
		self.assertEqual(tenancy.clinic_for_host(subdomain), self.f.A.company)
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertFalse([m for m in mail if self.admin_b in m["to"]])
		self.assertFalse(self.notices(self.admin_b, domain))
		self.assertIn(f"https://{subdomain}", notice["message"])  # where the clinic is now
		self.assertTrue(any(subdomain in subject for subject in self.notices(self.f.platform, domain)))

	def verified_domains(self, company):
		return frappe.get_all("Clinic Domain", filters={"company": company, "dns_verified": 1}, pluck="name")

	def test_an_only_domains_last_days_start_with_a_platform_address(self):
		# Everyone is signed out on the first of the last days. With no other address they could
		# only sign in again on the domain that may be in other hands by now.
		domain, claim = self.only_domain("only-early")
		company = self.f.A.company
		self.assertIsNone(passwords.platform_subdomain(company))
		RECORDS.clear()
		self.overdue(claim)
		with domain_mail() as mail:
			domains.recheck_verified()
		(subdomain,) = [name for name in self.verified_domains(company) if name != domain]
		label = domains.platform_label(subdomain)
		self.assertTrue(label and provisioning._SLUG.fullmatch(label), subdomain)
		self.assertEqual(passwords.platform_subdomain(company), subdomain)  # links with a secret go there
		self.assertEqual(tenancy.clinic_for_host(subdomain), company)
		self.assertEqual(tenancy.clinic_for_host(domain), company)  # its own domain is kept for now
		self.assertFalse(frappe.db.get_value("Clinic Domain", subdomain, "is_primary"))
		# the clinic is told the address by email and in the app, and so is the platform
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertIn(f"https://{subdomain}", notice["message"])
		self.assertTrue(any(subdomain in subject for subject in self.notices(self.admin_a, domain)))
		self.assertTrue(any(subdomain in subject for subject in self.notices(self.f.platform, domain)))

		# The clinic has two verified domains now, and still its 7 days: no second address either.
		domains.recheck_verified()
		almost = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS - 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", almost)
		domains.recheck_verified()
		self.assertEqual(sorted(self.verified_domains(company)), sorted([domain, subdomain]))

		# the days are over: the same address is the clinic's only and primary one
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with domain_mail() as mail:
			domains.recheck_verified()
		self.assertEqual(self.verified_domains(company), [subdomain])
		self.assertEqual(frappe.db.get_value("Clinic Domain", subdomain, "is_primary"), 1)
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertIn(f"https://{subdomain}", notice["message"])

	def nested_name(self) -> str:
		"""A verified name deeper under the platform, created by hand for clinic A: the wildcard
		record and certificate cover <label>.<platform> only, so it is no address that works."""
		label = f"nested-{frappe.generate_hash(length=6).lower()}"
		return self.by_hand(f"deep.{label}.{PLATFORM_DOMAIN}")[0]

	def test_a_name_deeper_under_the_platform_is_neither_its_subdomain_nor_another_address(self):
		# One rule everywhere: where links with a secret go, whether a failing domain is the
		# clinic's only address, and what becomes primary at a withdrawal.
		domain, claim = self.only_domain("only-nested")
		company = self.f.A.company
		nested = self.nested_name()
		self.assertIsNone(passwords.platform_subdomain(company))
		self.assertIsNone(domains.platform_subdomain(company))
		RECORDS.clear()
		self.overdue(claim)
		with domain_mail() as mail:
			domains.recheck_verified()
		# the nested name is no other address: the clinic's domain is kept for its last 7 days...
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		self.assertTrue(frappe.db.get_value(CLAIM, claim, "withdrawal_due_since"))
		# ...and the clinic gets a real platform subdomain on the first of them, and is told
		(subdomain,) = [name for name in self.verified_domains(company) if name not in (domain, nested)]
		self.assertEqual(subdomain, f"{domains.platform_label(subdomain)}.{PLATFORM_DOMAIN}")
		self.assertEqual(domains.platform_subdomain(company), subdomain)
		self.assertEqual(passwords.platform_subdomain(company), subdomain)
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertIn(f"https://{subdomain}", notice["message"])

		# the days are over: that subdomain is primary, never the nested name
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertEqual(sorted(self.verified_domains(company)), sorted([subdomain, nested]))
		self.assertEqual(frappe.db.get_value("Clinic Domain", subdomain, "is_primary"), 1)
		self.assertFalse(frappe.db.get_value("Clinic Domain", nested, "is_primary"))

	def test_a_nested_name_never_becomes_primary_when_a_primary_domain_is_withdrawn(self):
		# The clinic has a second domain of its own, so the first is withdrawn at once and another
		# becomes primary: the second own domain, although the nested name is older.
		domain, claim = self.only_domain("first-own")
		company = self.f.A.company
		nested = self.nested_name()
		second = self.verified("second-own")
		domains._make_primary(frappe.get_doc("Clinic Domain", domain))
		RECORDS.pop(domains.txt_name(domain))  # only the first one's record is gone
		self.overdue(claim)
		domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertEqual(frappe.db.get_value("Clinic Domain", second, "is_primary"), 1)
		self.assertFalse(frappe.db.get_value("Clinic Domain", nested, "is_primary"))
		self.assertEqual(domains._primary_after_withdrawal(company), second)
		# with nothing but the nested name left, nothing is offered as primary
		frappe.db.set_value("Clinic Domain", second, "dns_verified", 0)
		self.assertIsNone(domains._primary_after_withdrawal(company))

	def test_the_platform_domain_can_be_moved_by_hand_in_the_documented_order(self):
		# contracts/provisioning.md, "Moving the platform domain": the form refuses the change
		# while clinics have subdomains, so the setting is written directly and each subdomain is
		# replaced, never saved (a save would take the old one for the clinic's own domain).
		self.undo_afterwards()
		company, new_base = self.f.A.company, "moved-platform.test"
		old = domains._assign_platform_subdomain(company)
		domains._make_primary(frappe.get_doc("Clinic Domain", old))
		label = domains.platform_label(old)
		claims = frappe.db.count(CLAIM)
		frappe.db.set_single_value(domains.SETTINGS, "platform_domain", new_base)
		self.addCleanup(frappe.clear_document_cache, domains.SETTINGS, domains.SETTINGS)
		self.assertEqual(domains.platform_domain(), new_base)
		new = f"{label}.{new_base}"
		moved = {"doctype": "Clinic Domain", "domain": new, "company": company, "dns_verified": 1}
		frappe.get_doc({**moved, "tls_status": domains.TLS_ACTIVE}).insert()
		frappe.delete_doc("Clinic Domain", old)
		domains._make_primary(frappe.get_doc("Clinic Domain", new))
		self.assertEqual(passwords.platform_subdomain(company), new)
		self.assertEqual(tenancy.clinic_for_host(new), company)
		self.assertIsNone(tenancy.clinic_for_host(old))
		self.assertEqual(frappe.db.get_value("Clinic Domain", new, "is_primary"), 1)
		self.assertEqual(frappe.db.count(CLAIM), claims)  # nobody is asked for a verification record

	def test_without_a_platform_domain_the_last_days_start_with_no_other_address(self):
		domain, claim = self.only_domain("only-alone")
		RECORDS.clear()
		self.overdue(claim)
		with patch.object(domains, "platform_domain", return_value=""), domain_mail() as mail:
			domains.recheck_verified()
		self.assertEqual(self.verified_domains(self.f.A.company), [domain])
		self.assertTrue(frappe.db.get_value(CLAIM, claim, "withdrawal_due_since"))
		(notice,) = [m for m in mail if self.admin_a in m["to"]]
		self.assertNotIn("https://", notice["message"])

	def test_an_only_domain_whose_dns_stays_unreachable_gets_the_same_grace_period(self):
		domain, claim = self.only_domain("only-lame")
		self.overdue(claim, unreachable=True)
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			with domain_mail() as mail:
				domains.recheck_verified()
			self.assertTrue(frappe.db.exists("Clinic Domain", domain))
			self.assertTrue(frappe.db.get_value(CLAIM, claim, "unreachable_since"))  # not started again
			(notice,) = [m for m in mail if self.admin_a in m["to"]]
			self.assertIn("DNS no longer answers", notice["message"])
			over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
			frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))

	def test_republishing_the_record_ends_the_grace_period(self):
		domain, claim = self.only_domain("only-back")
		saved = dict(RECORDS)
		RECORDS.clear()
		self.overdue(claim)
		domains.recheck_verified()
		self.assertTrue(frappe.db.get_value(CLAIM, claim, "withdrawal_due_since"))
		RECORDS.update(saved)
		domains.recheck_verified()
		self.assertEqual(
			frappe.db.get_value(CLAIM, claim, ["failures", "failing_since", "withdrawal_due_since"]),
			(0, None, None),
		)
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		self.assertIn(domain, domains.suspect_domains())  # its mail stays on hold: see the next test
		# the platform address it was given on the first of those days stays, as a second address
		self.assertEqual(len(self.verified_domains(self.f.A.company)), 2)

	def test_an_only_domain_is_withdrawn_even_when_no_subdomain_can_be_given(self):
		# No platform domain is configured: the clinic is left without an address (a Platform Admin
		# has to add one) rather than on a domain that may be in someone else's hands.
		domain, claim = self.only_domain("only-bare")
		RECORDS.clear()
		self.overdue(claim)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with patch.object(domains, "platform_domain", return_value=""):
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(
			frappe.get_all("Clinic Domain", filters={"company": self.f.A.company, "dns_verified": 1})
		)
		self.assertTrue(any("no address" in subject for subject in self.notices(self.f.platform, domain)))

	def test_the_subdomain_given_to_a_clinic_is_free_and_allowed(self):
		self.undo_afterwards()
		base = domains._slug_base(self.f.A.company)
		self.assertTrue(provisioning._SLUG.fullmatch(base), base)
		first = domains._assign_platform_subdomain(self.f.A.company)
		self.assertEqual(first, f"{base}.{PLATFORM_DOMAIN}")
		second = domains._assign_platform_subdomain(self.f.A.company)  # the plain name is taken now
		self.assertNotEqual(second, first)
		self.assertTrue(provisioning._SLUG.fullmatch(domains.platform_label(second)), second)

	def test_a_name_that_looks_like_the_platforms_gets_a_neutral_subdomain(self):
		# "support-1a2b3c.<platform>" would look like an address of the platform itself
		self.undo_afterwards()
		with patch.object(domains, "_slug_base", return_value="support"):  # a reserved label
			reserved = domains._assign_platform_subdomain(self.f.A.company)
		self.assertTrue(domains.platform_label(reserved).startswith("clinic-"), reserved)
		configure(brand_names="Acme")
		with patch.object(domains, "_slug_base", return_value="acme-clinic"):  # a brand name
			brand = domains._assign_platform_subdomain(self.f.A.company)
		self.assertTrue(domains.platform_label(brand).startswith("clinic-"), brand)

	def test_the_subdomain_never_takes_an_address_a_signup_has_claimed(self):
		self.undo_afterwards()
		base = domains._slug_base(self.f.A.company)
		with mailbox() as box:
			confirmed_signup(box, slug=base)  # confirmed, not provisioned yet: no Clinic Domain
		given = domains._assign_platform_subdomain(self.f.A.company)
		self.assertNotEqual(given, f"{base}.{PLATFORM_DOMAIN}")

	def test_a_timeout_after_the_deadline_does_not_withdraw_the_domain(self):
		# The record may be back by then. A lookup that times out is no evidence either way: only a
		# definite "no record", or the 14 days without any answer, withdraws a domain.
		domain, claim = self.only_domain("timeout")
		RECORDS.clear()
		self.overdue(claim)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		domains.recheck_verified()  # a definite answer: the record is not there
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))

	def on_the_domain(self, domain, local="admin"):
		"""A Clinic Admin of clinic A whose mailbox is on `domain`."""
		user = make_user(f"{local}@{domain}", ["Clinic Admin"])
		grant_clinic(user, self.f.A.company)
		tenancy.clear_membership_cache()
		return user

	def withdrawn(self, label):
		"""Clinic A's only domain, withdrawn after its grace period, with an admin whose mailbox is
		on it and a set-password key that admin was sent just before. Returns (domain, user, key)."""
		domain, claim = self.only_domain(label)
		user = self.on_the_domain(domain)
		link = frappe.get_doc("User", user)._reset_password()
		RECORDS.clear()
		self.overdue(claim)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with domain_mail():
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		return domain, user, parse_qs(urlsplit(link).query)["key"][0]

	def test_notices_never_go_to_mailboxes_on_the_lapsed_domain(self):
		# Whoever registered the lapsed domain receives its mail too: the record to publish and the
		# clinic's new address must not go there.
		domain, claim = self.only_domain("mx")
		exposed = {self.on_the_domain(domain), self.on_the_domain(f"mail.{domain}", "office")}
		RECORDS.clear()
		self.overdue(claim)
		with domain_mail() as mail:
			domains.recheck_verified()
		(notice,) = mail
		self.assertIn(self.admin_a, notice["to"])
		self.assertFalse(exposed & set(notice["to"]))
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("2 of the clinic's admins" in subject for subject in told), told)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with domain_mail() as mail:
			domains.recheck_verified()
		(notice,) = mail
		self.assertIn(self.admin_a, notice["to"])
		self.assertFalse(exposed & set(notice["to"]))

	def test_withdrawal_puts_set_password_links_on_hold_for_the_domains_mailboxes(self):
		# The withdrawal gives the clinic a platform subdomain, where Forgot Password works: without
		# a hold, whoever holds the lapsed domain's mail could reset its users' passwords there.
		domain, exposed, early_key = self.withdrawn("hold")
		self.assertEqual(frappe.db.get_value(HOLD, domain, "company"), self.f.A.company)
		self.assertEqual(passwords.held_domain(exposed), domain)
		self.assertIsNone(passwords.held_domain(self.admin_a))
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("on hold" in subject for subject in told), told)

		user = frappe.get_doc("User", exposed)
		stored = user.reset_password_key
		with patch.object(user, "password_reset_mail") as reset_mail:
			self.assertIsNone(user._reset_password(send_email=True))  # Forgot Password: nothing is sent
		reset_mail.assert_not_called()
		self.assertEqual(frappe.db.get_value("User", exposed, "reset_password_key"), stored)  # no new key
		with self.assertRaises(frappe.ValidationError):
			user._reset_password()  # a caller that wants the link (a welcome email) is told why not

		# a key sent before the withdrawal no longer works either
		answer = passwords.update_password(new_password=PASSWORD, key=early_key)
		frappe.local.response.pop("http_status_code", None)
		self.assertIn("invalid", answer)
		with self.assertRaises(frappe.AuthenticationError):
			check_password(exposed, PASSWORD)

		self.assertTrue(frappe.get_doc("User", self.admin_a)._reset_password())  # others are not held

		with set_user(self.f.A.staff), self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(HOLD, domain)  # not the clinic's to lift
		with set_user(self.f.platform):
			frappe.delete_doc(HOLD, domain)  # a Platform Admin has checked the addresses
		self.assertTrue(frappe.get_doc("User", exposed)._reset_password())

	def test_any_withdrawn_domain_puts_its_mailboxes_on_hold(self):
		# a clinic that still has its platform subdomain: Forgot Password works there all along
		self.undo_afterwards()
		domain = self.verified("lapse-hold")
		staff = self.session_of(self.f.A.staff)
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		RECORDS.clear()
		self.overdue(claim)
		domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertTrue(frappe.db.exists(HOLD, domain))
		self.assertTrue(self.has_session(staff))  # not the primary domain: nobody is signed out

	def test_removing_a_domain_that_no_longer_verifies_keeps_its_mailboxes_on_hold(self):
		# Tidying up a dead second domain must not reopen Forgot Password for its mailboxes.
		self.undo_afterwards()
		failing, lapsed, healthy = self.verified("gone-a"), self.verified("gone-b"), self.verified("kept")
		exposed = self.on_the_domain(failing)
		saved = dict(RECORDS)
		del RECORDS[domains.txt_name(failing)]
		domains.recheck_verified()  # `failing` has failed a check
		del RECORDS[domains.txt_name(lapsed)]  # `lapsed` stopped verifying since the last check
		with set_user(self.admin_a):
			for domain in (failing, lapsed, healthy):
				domains.remove_domain(domain)
		self.assertEqual(passwords.held_domain(exposed), failing)
		self.assertTrue(frappe.db.exists(HOLD, failing))
		self.assertTrue(frappe.db.exists(HOLD, lapsed))
		self.assertFalse(frappe.db.exists(HOLD, healthy))  # it verified when it was removed
		self.assertTrue(any("on hold" in subject for subject in self.notices(self.f.platform, failing)))
		RECORDS.update(saved)

	def test_a_domain_that_leaves_without_a_claim_is_held_unless_it_verifies(self):
		# domains.hold_unless_verifying: for a verified domain that leaves its clinic with no claim
		# to delete (the purge of a clinic whose domain was verified by hand). The rule is
		# hold_on_removal's: no hold only if the clinic's record is published at that moment.
		a = self.f.A.company
		published, missing, silent = own_domain("published"), own_domain("missing"), own_domain("silent")
		self.publish(published, a)
		self.publish(missing, self.f.B.company)  # another clinic's record proves nothing
		for domain in (published, missing, missing):  # twice: one hold, one notice
			domains.hold_unless_verifying(domain, a)
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.hold_unless_verifying(silent, a)  # no answer is no proof either
		self.assertFalse(frappe.db.exists(HOLD, published))
		for domain in (missing, silent):
			self.assertEqual(frappe.db.get_value(HOLD, domain, "company"), a, domain)
			self.assertEqual(len(self.notices(self.f.platform, domain)), 1, domain)
		self.assertLessEqual({missing, silent}, domains.suspect_domains())
		self.assertNotIn(published, domains.suspect_domains())

	def test_deleting_a_failing_claim_in_the_desk_keeps_the_hold(self):
		self.undo_afterwards()
		domain = self.verified("desk")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		RECORDS.clear()
		domains.recheck_verified()
		with set_user(self.f.platform):
			frappe.delete_doc(CLAIM, claim)
		self.assertIn(domain, domains.suspect_domains())

	def test_a_domain_that_verifies_again_after_days_stays_on_hold(self):
		# The record's value is public (passive DNS): whoever registered the lapsed domain can
		# publish it again. After days of failing, its reappearance proves nothing.
		self.undo_afterwards()
		domain = self.verified("copied")
		exposed = self.on_the_domain(domain)
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		saved = dict(RECORDS)
		RECORDS.clear()
		domains.recheck_verified()
		days_ago = add_to_date(now_datetime(), hours=-(domains.RECHECK_GRACE_HOURS + 8))
		frappe.db.set_value(CLAIM, claim, "failing_since", days_ago)
		RECORDS.update(saved)
		domains.recheck_verified()  # the record is back
		self.assertEqual(frappe.db.get_value(CLAIM, claim, ["failures", "failing_since"]), (0, None))
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))  # still the clinic's domain
		self.assertEqual(passwords.held_domain(exposed), domain)  # but its mail stays on hold
		self.assertTrue(frappe.db.exists(HOLD, domain))
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("verifies again" in subject for subject in told), told)

	def test_mail_to_a_suspect_domain_is_dropped_wherever_it_comes_from(self):
		# One place for every email the site sends: notifications, sign-in links, one-time codes.
		self.undo_afterwards()
		domain = self.verified("queue")
		RECORDS.clear()
		domains.recheck_verified()

		def queued(*recipients):
			mail = {"doctype": "Email Queue", "sender": "noreply@platform.test", "message": "Synthetic"}
			rows = [{"recipient": recipient} for recipient in recipients]
			doc = frappe.get_doc({**mail, "recipients": rows}).insert(ignore_permissions=True)
			return doc, [row.recipient for row in doc.recipients]

		_doc, kept = queued(f"reception@{domain}", "other@elsewhere.example", f"Dr X <x@mail.{domain}>")
		self.assertEqual(kept, ["other@elsewhere.example"])
		doc, kept = queued(f"reception@{domain}")
		self.assertEqual(kept, [])
		self.assertEqual(doc.status, "Error")  # nothing left to send

	def test_an_email_that_loses_some_of_its_recipients_says_how_many_and_on_which_domain(self):
		# Otherwise nothing shows why someone never got an email that the others received. No
		# addresses or display names in the note: a display name can be a patient's name.
		self.undo_afterwards()
		domain = self.verified("partial")
		RECORDS.clear()
		domains.recheck_verified()

		def queued(*recipients):
			mail = {"doctype": "Email Queue", "sender": "noreply@platform.test", "message": "Synthetic"}
			rows = [{"recipient": recipient} for recipient in recipients]
			return frappe.get_doc({**mail, "recipients": rows}).insert(ignore_permissions=True)

		doc = queued(f"reception@{domain}", "other@elsewhere.example", f"Dr X <x@mail.{domain}>")
		self.assertEqual([row.recipient for row in doc.recipients], ["other@elsewhere.example"])
		self.assertEqual(doc.status, "Not Sent")  # it still goes to the others
		self.assertIn("2 recipients", doc.error)
		self.assertIn(domain, doc.error)
		for private in ("reception@", "x@mail.", "Dr X", "other@elsewhere.example"):
			self.assertNotIn(private, doc.error)
		self.assertEqual(frappe.db.get_value("Email Queue", doc.name, "error"), doc.error)  # kept with it
		self.assertFalse(queued("other@elsewhere.example").error)  # nobody left out: no note
		doc = queued(f"reception@{domain}")  # nobody left: kept as an error, with the same kind of note
		self.assertEqual(doc.status, "Error")
		self.assertIn("1 recipient ", doc.error)
		self.assertNotIn("reception@", doc.error)

	def test_no_sign_in_link_by_email_for_a_suspect_domain(self):
		# Frappe's "Login with email link": the key in the email signs its user in on any host
		# where they may sign in, with no password.
		self.undo_afterwards()
		domain = self.verified("link")
		exposed = self.on_the_domain(domain)
		# What a request runs: the last override listed. An app installed after clinic_network may
		# override these too; it must call through to ours (specs/051-override-chain-tests).
		overrides = frappe.get_hooks("override_whitelisted_methods")
		endpoint = {}
		for upstream in ("send_login_link", "login_via_key"):
			method = f"frappe.www.login.{upstream}"
			self.assertIn(f"clinic_network.passwords.{upstream}", overrides[method])
			endpoint[upstream] = frappe.get_attr(frappe.override_whitelisted_method(method))
		key = frappe.generate_hash()
		frappe.cache.set_value(f"one_time_login_key:{key}", exposed, expires_in_sec=600)  # sent earlier
		RECORDS.clear()
		domains.recheck_verified()
		# Our check runs, whoever's override comes first: a later app may refuse the same way. An
		# override that skips ours fails at the link for admin_a or at the 403 below.
		with patch("clinic_network.passwords.held_domain", wraps=passwords.held_domain) as ours:
			with patch("frappe.www.login.send_login_link") as upstream_send:
				endpoint["send_login_link"](exposed)
				upstream_send.assert_not_called()
				endpoint["send_login_link"](self.admin_a)
				upstream_send.assert_called_once_with(self.admin_a)
			with (
				patch("frappe.www.login.login_via_key") as upstream_login,
				patch("frappe.respond_as_web_page") as refused,
			):
				endpoint["login_via_key"](key)
		self.assertEqual([c.args[0] for c in ours.call_args_list], [exposed, self.admin_a, exposed])
		upstream_login.assert_not_called()
		self.assertEqual(refused.call_args.kwargs["http_status_code"], 403)
		self.assertIsNone(frappe.cache.get_value(f"one_time_login_key:{key}"))  # and the key is spent

	def test_a_resolver_error_counts_as_no_answer(self):
		# An error nobody expected must not leave the domain trusted for ever.
		import dns.resolver

		with patch("dns.resolver.resolve", side_effect=dns.resolver.YXDOMAIN()):
			with self.assertRaises(domains.DnsLookupFailed):
				REAL_TXT_RECORDS("synthetic.example")
		with patch("dns.resolver.resolve", side_effect=dns.resolver.NXDOMAIN()):
			self.assertEqual(REAL_TXT_RECORDS("synthetic.example"), [])  # a definite "no such name"
		hooks = frappe.get_hooks

		def with_broken_resolver(hook=None, *args, **kwargs):
			if hook == "clinic_dns_resolver":
				return ["clinic_network.tests.test_domains.broken_resolver"]
			return hooks(hook, *args, **kwargs)

		with patch.object(frappe, "get_hooks", side_effect=with_broken_resolver):
			with self.assertRaises(domains.DnsLookupFailed):
				REAL_TXT_RECORDS("synthetic.example")

	def test_a_platform_admin_can_run_the_daily_check_by_hand(self):
		# Scheduled Job Type → Execute runs it as that person, who can't create these records
		domain, claim = self.only_domain("by-hand")
		RECORDS.clear()
		self.overdue(claim)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		with set_user(self.f.platform), domain_mail():
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertTrue(frappe.db.exists(HOLD, domain))
		self.assertTrue(
			frappe.get_all("Clinic Domain", filters={"company": self.f.A.company, "dns_verified": 1})
		)

	def test_an_ended_session_does_not_come_back_from_the_cache(self):
		# A request in flight reads the row before the delete is committed and writes the session
		# back into the cache: the cache entry is removed again once the commit has run.
		self.undo_afterwards()
		sid_hash = self.session_of(self.f.A.staff)
		queued = len(frappe.db.after_commit)
		sessions.end_sessions([self.f.A.staff])
		frappe.cache.hset("session", sid_hash, {"user": self.f.A.staff})  # the request in flight
		after_commit = list(frappe.db.after_commit._functions)[queued:]
		self.assertTrue(after_commit)
		for callback in after_commit:
			callback()
			frappe.db.after_commit._functions.remove(callback)
		self.assertIsNone(frappe.cache.hget("session", sid_hash))

	def test_a_session_that_is_only_in_the_cache_is_ended_too(self):
		# Frappe trusts the cache: a session whose row is gone (or was never read back) still works
		# from there. Sessions are dropped from the cache by user, now and after the commit.
		self.undo_afterwards()
		cached_only, other = hash_sid(frappe.generate_hash()), hash_sid(frappe.generate_hash())
		frappe.cache.hset("session", cached_only, {"user": self.f.A.staff})
		frappe.cache.hset("session", other, {"user": self.f.B.staff})
		self.addCleanup(frappe.cache.hdel, "session", other)
		queued = len(frappe.db.after_commit)
		sessions.end_sessions([self.f.A.staff])
		self.assertIsNone(frappe.cache.hget("session", cached_only))
		self.assertIsNotNone(frappe.cache.hget("session", other))  # another clinic's user
		frappe.cache.hset("session", cached_only, {"user": self.f.A.staff})  # written back meanwhile
		for callback in list(frappe.db.after_commit._functions)[queued:]:
			callback()
			frappe.db.after_commit._functions.remove(callback)
		self.assertIsNone(frappe.cache.hget("session", cached_only))

	def oauth_of(self, user):
		"""(bearer token, authorization code) of `user` for a synthetic OAuth client."""
		client = frappe.db.get_value("OAuth Client", {"app_name": "Synthetic client"}, "name")
		if not client:
			values = {
				"app_name": "Synthetic client",
				"scopes": "all",
				"default_redirect_uri": "http://localhost",
			}
			client = frappe.get_doc(
				{"doctype": "OAuth Client", **values, "redirect_uris": "http://localhost"}
			)
			client = client.insert().name
		shared = {"client": client, "user": user, "scopes": "all"}
		token = {"access_token": frappe.generate_hash(), "refresh_token": frappe.generate_hash()}
		token = {**token, "expires_in": 3600, "status": "Active"}
		token = frappe.get_doc({"doctype": "OAuth Bearer Token", **shared, **token})
		code = {"authorization_code": frappe.generate_hash(), "validity": "Valid"}
		code = frappe.get_doc({"doctype": "OAuth Authorization Code", **shared, **code})
		return token.insert().name, code.insert().name

	def test_a_failing_only_domain_revokes_the_clinics_oauth_tokens(self):
		# an app a member authorised, pointed at the lapsed domain, sent its bearer token there too
		domain, claim = self.only_domain("oauth")
		(token, code), (other_token, other_code) = (
			self.oauth_of(self.f.A.staff),
			self.oauth_of(self.f.B.staff),
		)
		RECORDS.clear()
		self.overdue(claim)
		domains.recheck_verified()
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))
		self.assertEqual(frappe.db.get_value("OAuth Bearer Token", token, "status"), "Revoked")
		self.assertEqual(frappe.db.get_value("OAuth Authorization Code", code, "validity"), "Invalid")
		self.assertEqual(frappe.db.get_value("OAuth Bearer Token", other_token, "status"), "Active")
		self.assertEqual(frappe.db.get_value("OAuth Authorization Code", other_code, "validity"), "Valid")

	# --- domains a Platform Admin created by hand (no claim until now) ------------------------------

	def by_hand(self, domain=None, **values):
		"""A verified Clinic Domain of clinic A inserted directly, as a Platform Admin does in the
		desk. Returns (domain, its claim's name or None, the emails that went out)."""
		domain = domain or own_domain("by-hand")
		doc = {"doctype": "Clinic Domain", "domain": domain, "company": self.f.A.company, "dns_verified": 1}
		with domain_mail() as mail:
			frappe.get_doc({**doc, **values}).insert()
		return (
			domain,
			frappe.db.get_value(CLAIM, {"domain": domain, "company": self.f.A.company}, "name"),
			mail,
		)

	def test_a_domain_created_by_hand_gets_a_claim_and_a_notice_period(self):
		# Without a claim it was never re-checked: no withdrawal, no hold, whatever happened to it.
		self.undo_afterwards()
		domain, claim, _mail = self.by_hand()
		status, check_from, failures, failing_since = frappe.db.get_value(
			CLAIM, claim, ["status", "check_from", "failures", "failing_since"]
		)
		self.assertEqual((status, failures or 0, failing_since), ("Verified", 0, None))
		days = (frappe.utils.get_datetime(check_from) - now_datetime()).total_seconds() / 86400
		self.assertAlmostEqual(days, domains.HAND_SET_NOTICE_DAYS, delta=0.1)
		self.assertNotIn(domain, domains.suspect_domains())
		# not for a platform subdomain (the wildcard record covers it), nor before it is verified
		_sub, no_claim, _mail = self.by_hand(
			f"by-hand-{frappe.generate_hash(length=6).lower()}.{PLATFORM_DOMAIN}"
		)
		self.assertIsNone(no_claim)
		unverified, no_claim, _mail = self.by_hand(dns_verified=0)
		self.assertIsNone(no_claim)
		doc = frappe.get_doc("Clinic Domain", unverified)
		doc.dns_verified = 1
		with domain_mail():
			doc.save()
		self.assertTrue(frappe.db.exists(CLAIM, {"domain": unverified}))
		# a domain a clinic verified itself keeps the claim it has, with no notice period
		verified = self.verified("own-claim")
		self.assertEqual(frappe.db.count(CLAIM, {"domain": verified}), 1)
		self.assertIsNone(frappe.db.get_value(CLAIM, {"domain": verified}, "check_from"))

	def test_the_record_to_publish_never_goes_to_a_mailbox_on_the_domain(self):
		# If the domain has already changed hands, whoever holds it now would receive the value,
		# publish it and be verified.
		self.undo_afterwards()
		domain = own_domain("notice")
		exposed = {self.on_the_domain(domain), self.on_the_domain(f"mail.{domain}", "office")}
		_domain, _claim, mail = self.by_hand(domain)
		(notice,) = mail
		self.assertIn(self.admin_a, notice["to"])
		self.assertFalse(exposed & set(notice["to"]))
		record = domains.txt_name(domain), domains.verification_token(self.f.A.company, domain)
		for part in (*record, f"{domains.HAND_SET_NOTICE_DAYS} days"):
			self.assertIn(part, notice["message"])
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("2 of the clinic's admins" in s and record[1] in s for s in told), told)
		self.assertFalse(self.notices(self.admin_b, domain))  # another clinic hears nothing
		self.assertTrue(self.notices(self.admin_a, domain))  # in the app, for those who can sign in

	def test_when_every_admin_is_on_the_domain_the_platform_is_told_to_reach_the_clinic(self):
		self.undo_afterwards()
		domain = own_domain("all-on-it")
		only_admin = self.on_the_domain(domain)
		with patch.object(domains, "_clinic_admins", return_value=[only_admin]):
			_domain, _claim, mail = self.by_hand(domain)
		self.assertFalse(mail)  # nobody to email safely
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("None of the clinic's admins could be emailed" in s for s in told), told)
		self.assertTrue(any(domains.verification_token(self.f.A.company, domain) in s for s in told), told)

	def test_nothing_counts_against_a_hand_created_domain_during_its_notice_period(self):
		# Its clinic was never asked for a record: a check that finds none says nothing yet.
		self.undo_afterwards()
		domain, claim, _mail = self.by_hand()
		exposed = self.on_the_domain(domain)
		domains.recheck_verified()  # no record
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.recheck_verified()  # no answer
		state = ["failures", "failing_since", "unreachable_since", "withdrawal_due_since"]
		failures, *clocks = frappe.db.get_value(CLAIM, claim, state)
		self.assertEqual((failures or 0, clocks), (0, [None, None, None]))
		self.assertTrue(frappe.db.get_value(CLAIM, claim, "last_checked_on"))  # it was looked at
		self.assertIsNone(passwords.held_domain(exposed))
		self.assertFalse(self.notices(self.f.platform, f"{domain} ("))  # no "stopped verifying"

	def test_a_hand_created_domain_removed_during_its_notice_is_checked_like_any_other(self):
		# Removed without ever having shown a record, it may be in other hands: a person looks.
		self.undo_afterwards()
		unproven, _claim, _mail = self.by_hand()
		proven, _claim, _mail = self.by_hand()
		self.publish(proven, self.f.A.company)
		with set_user(self.admin_a):
			domains.remove_domain(unproven)
			domains.remove_domain(proven)
		self.assertTrue(frappe.db.exists(HOLD, unproven))
		self.assertFalse(frappe.db.exists(HOLD, proven))

	def test_seeing_the_record_ends_the_notice_period(self):
		self.undo_afterwards()
		domain, claim, _mail = self.by_hand()
		exposed = self.on_the_domain(domain)
		self.publish(domain, self.f.A.company)
		domains.recheck_verified()
		self.assertIsNone(frappe.db.get_value(CLAIM, claim, "check_from"))
		del RECORDS[domains.txt_name(domain)]
		domains.recheck_verified()  # from now on a missing record counts, as for any domain
		self.assertEqual(frappe.db.get_value(CLAIM, claim, "failures"), 1)
		self.assertEqual(passwords.held_domain(exposed), domain)

	def test_after_its_notice_period_a_hand_created_domain_is_checked_until_withdrawal(self):
		# The case the withdrawal was decided for: a clinic set up by hand with one domain of its
		# own, which someone else may hold by now.
		self.undo_afterwards()
		for other in frappe.get_all("Clinic Domain", filters={"company": self.f.A.company}, pluck="name"):
			frappe.db.set_value("Clinic Domain", other, "dns_verified", 0)
		tenancy.clear_domain_cache()
		domain, claim, _mail = self.by_hand(is_primary=0)
		exposed = self.on_the_domain(domain)
		staff = self.session_of(self.f.A.staff)
		frappe.db.set_value(CLAIM, claim, "check_from", add_to_date(now_datetime(), days=-1))
		with domain_mail():
			domains.recheck_verified()  # the first check that counts: no record
			self.assertEqual(frappe.db.get_value(CLAIM, claim, "failures"), 1)
			self.assertEqual(passwords.held_domain(exposed), domain)  # suspect: its mail is on hold
			self.assertTrue(self.has_session(staff))
			self.overdue(claim)
			domains.recheck_verified()  # three failures over 72 hours: its last days begin
			self.assertTrue(frappe.db.get_value(CLAIM, claim, "withdrawal_due_since"))
			self.assertFalse(self.has_session(staff))
			self.assertEqual(tenancy.clinic_for_host(domain), self.f.A.company)
			over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
			frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(frappe.db.exists(CLAIM, claim))
		self.assertIsNone(tenancy.clinic_for_host(domain))
		self.assertTrue(frappe.db.exists(HOLD, domain))
		(subdomain,) = frappe.get_all(
			"Clinic Domain", filters={"company": self.f.A.company, "dns_verified": 1}, pluck="name"
		)
		self.assertTrue(domains.platform_label(subdomain), subdomain)

	def test_the_patch_gives_existing_hand_created_domains_a_claim_without_starting_a_clock(self):
		from clinic_network.patches.v2_0 import claims_for_hand_created_domains as patch_module

		self.undo_afterwards()
		domain, claim, _mail = self.by_hand()
		frappe.db.delete(CLAIM, {"name": claim})  # as before this change: a domain without a claim
		claimed = self.verified("already-claimed")
		before = frappe.db.get_value(CLAIM, {"domain": claimed}, ["name", "modified", "check_from"])
		with domain_mail() as mail:
			patch_module.execute()
			patch_module.execute()  # safe to run again
		self.assertEqual(frappe.db.count(CLAIM, {"domain": domain}), 1)
		state = ["status", "failures", "failing_since", "unreachable_since", "withdrawal_due_since"]
		status, failures, *clocks = frappe.db.get_value(CLAIM, {"domain": domain}, state)
		self.assertEqual((status, failures or 0, clocks), ("Verified", 0, [None, None, None]))
		self.assertGreater(
			frappe.utils.get_datetime(frappe.db.get_value(CLAIM, {"domain": domain}, "check_from")),
			now_datetime(),
		)
		self.assertNotIn(domain, domains.suspect_domains())
		self.assertTrue([m for m in mail if domain in m["subject"]])  # its clinic is told what to publish
		after = frappe.db.get_value(CLAIM, {"domain": claimed}, ["name", "modified", "check_from"])
		self.assertEqual(after, before)  # a domain that has its claim is left alone
		domains.recheck_verified()  # the first daily check after the patch starts nothing either
		self.assertNotIn(domain, domains.suspect_domains())

	def test_a_pending_claim_becomes_the_claim_of_a_domain_then_created_by_hand(self):
		# The clinic added the domain and couldn't publish the record; support then created the
		# Clinic Domain by hand. Left Pending, the claim expired and the domain was never checked.
		self.undo_afterwards()
		domain = own_domain("pending-first")
		self.add(self.admin_a, domain)
		self.add(self.admin_b, domain)
		_domain, claim, mail = self.by_hand(domain)
		status, check_from = frappe.db.get_value(CLAIM, claim, ["status", "check_from"])
		self.assertEqual(status, "Verified")
		days = (frappe.utils.get_datetime(check_from) - now_datetime()).total_seconds() / 86400
		self.assertAlmostEqual(days, domains.HAND_SET_NOTICE_DAYS, delta=0.1)
		self.assertTrue([m for m in mail if domain in m["subject"]])  # told which record to publish
		self.assertEqual(frappe.db.count(CLAIM, {"domain": domain}), 1)  # the other clinic's is gone
		self.assertFalse(frappe.db.exists(HOLD, domain))
		# the hourly job neither expires it nor fails on it
		frappe.db.set_value(CLAIM, claim, "creation", add_days(now_datetime(), -8), update_modified=False)
		self.publish(domain, self.f.A.company)
		with patch("frappe.enqueue"):
			domains.verify_pending()
		self.assertTrue(frappe.db.exists(CLAIM, claim))
		self.assertFalse(frappe.db.exists("Error Log", {"reference_name": claim}))
		domains.recheck_verified()  # and the daily check covers it
		self.assertIsNone(frappe.db.get_value(CLAIM, claim, "check_from"))

	def test_an_archived_clinics_domain_gets_no_claim_and_no_new_address(self):
		# Archived (purged or about to be): nobody is left to publish a record or to be given an
		# address.
		domain, claim = self.only_domain("archived")
		RECORDS.clear()
		self.overdue(claim)
		# A second domain, verified and without a claim: a row from before Clinic Domain refused a
		# new or newly verified one for an Archived clinic (validate_clinic_domain).
		other = own_domain("by-hand")
		unverified = {"doctype": "Clinic Domain", "domain": other, "company": self.f.A.company}
		frappe.get_doc(unverified).insert()
		frappe.db.set_value("Clinic Domain", other, "dns_verified", 1)
		with patch.object(lifecycle, "status_of", return_value=lifecycle.ARCHIVED), domain_mail() as mail:
			frappe.get_doc("Clinic Domain", other).save()  # a later save, or the backfill patch
			self.assertFalse(frappe.db.exists(CLAIM, {"domain": other}))
			frappe.db.set_value("Clinic Domain", other, "dns_verified", 0)
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))  # withdrawn, without more days
		self.assertTrue(frappe.db.exists(HOLD, domain))
		self.assertFalse(
			frappe.get_all("Clinic Domain", filters={"company": self.f.A.company, "dns_verified": 1})
		)
		self.assertEqual(mail, [])
		self.assertTrue(any("withdrawn" in subject for subject in self.notices(self.f.platform, domain)))

	# --- the session cache is best effort: the deleted rows are what ends the sessions -------------

	def run_after_commit(self, queued: int) -> None:
		for callback in list(frappe.db.after_commit._functions)[queued:]:
			callback()
			frappe.db.after_commit._functions.remove(callback)

	def test_a_cache_outage_neither_undoes_nor_stops_the_daily_check(self):
		_domain, claim = self.only_domain("cache-down")
		staff = self.session_of(self.f.A.staff)
		RECORDS.clear()
		self.overdue(claim)
		queued = len(frappe.db.after_commit)
		down = redis.exceptions.ConnectionError("synthetic outage")
		with (
			patch.object(frappe.cache, "hgetall", side_effect=down),
			patch.object(frappe.cache, "hscan_iter", side_effect=down),
			domain_mail(),
		):
			domains.recheck_verified()
			# the domain's check was kept (its last days began), not rolled back and logged
			self.assertTrue(frappe.db.get_value(CLAIM, claim, "withdrawal_due_since"))
			self.assertFalse(frappe.db.exists("Error Log", {"reference_name": claim}))
			self.run_after_commit(queued)  # and the commit's callbacks don't raise either
		table = frappe.qb.DocType("Sessions")
		self.assertFalse(frappe.qb.from_(table).select(table.sid).where(table.sid == staff).run())
		# the sessions whose rows were deleted are dropped without the scan
		self.assertIsNone(frappe.cache.hget("session", staff))

	def test_one_unreadable_cache_entry_stops_nothing(self):
		# e.g. a session cached by code that no longer imports: it can't be unpickled
		self.undo_afterwards()
		key, broken = frappe.cache.make_key("session"), hash_sid(frappe.generate_hash())
		frappe.cache.execute_command("HSET", key, broken, b"not a pickle")
		self.addCleanup(frappe.cache.execute_command, "HDEL", key, broken)
		cached_only = hash_sid(frappe.generate_hash())
		frappe.cache.hset("session", cached_only, {"user": self.f.A.staff})
		sessions.end_sessions([self.f.A.staff])
		self.assertIsNone(frappe.cache.hget("session", cached_only))

	def test_whatever_fails_in_the_cache_the_callback_after_the_commit_never_raises(self):
		# Frappe runs these callbacks unguarded: one that raises stops the daily job after its
		# commit and drops the callbacks queued behind it.
		self.undo_afterwards()
		queued = len(frappe.db.after_commit)
		sessions.end_sessions([self.f.A.staff])
		with patch.object(frappe.cache, "hdel", side_effect=RuntimeError("synthetic")):
			self.run_after_commit(queued)

	def test_the_cache_is_scanned_once_however_many_members_the_clinic_has(self):
		# each scan reads every session of every clinic on the site
		self.undo_afterwards()
		sids = [self.session_of(user) for user in (self.f.A.staff, self.f.A.client, self.admin_a)]
		queued = len(frappe.db.after_commit)
		scan = patch.object(sessions, "_cached_sessions_of", wraps=sessions._cached_sessions_of)
		with patch.object(domains, "MEMBER_CHUNK", 1), patch.object(sessions, "CHUNK", 1), scan as scanned:
			domains._end_access(self.f.A.company)
			self.assertEqual(scanned.call_count, 1)
			self.run_after_commit(queued)
			self.assertEqual(scanned.call_count, 2)
		self.assertFalse(any(self.has_session(sid) for sid in sids))

	def test_sessions_are_deleted_a_chunk_of_users_at_a_time(self):
		# a clinic can have thousands of members: not one statement (and one lock set) for them all
		self.undo_afterwards()
		users = [self.f.A.staff, self.f.A.client, self.admin_a, self.f.B.staff, self.admin_b]
		sids = [self.session_of(user) for user in users]
		with patch.object(sessions, "CHUNK", 2), patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			sessions.end_sessions(users)
		deletes = [str(call.args[0]) for call in sql.call_args_list if call.args]
		deletes = [query for query in deletes if query.lstrip().upper().startswith("DELETE")]
		self.assertEqual(len([query for query in deletes if "Sessions" in query]), 3)  # 2 + 2 + 1 users
		self.assertFalse(any(self.has_session(sid) for sid in sids))

	def test_ending_a_clinics_access_stays_far_below_the_write_cap(self):
		# Frappe refuses a transaction past MAX_WRITES_PER_TRANSACTION, which would fail the
		# domain's check every day. Worst case here: every member has a session and an API key.
		self.undo_afterwards()
		members = [self.f.A.staff, self.f.A.client, self.admin_a]
		for user in members:
			self.session_of(user)
			self.api_key_of(user)
		before = frappe.db.transaction_writes
		domains._end_access(self.f.A.company)
		per_member = (frappe.db.transaction_writes - before) / len(members)
		self.assertLess(per_member * 20_000, frappe.db.MAX_WRITES_PER_TRANSACTION, per_member)

	def session_of(self, user) -> str:
		"""A stored session of `user` (as frappe.sessions.Session.insert_session_record)."""
		sid_hash = hash_sid(frappe.generate_hash())
		table = frappe.qb.DocType("Sessions")
		frappe.qb.into(table).columns(
			table.sessiondata, table.user, table.lastupdate, table.sid, table.status
		).insert(("{}", user, now_datetime(), sid_hash, "Active")).run()
		frappe.cache.hset("session", sid_hash, {"user": user})
		return sid_hash

	def has_session(self, sid_hash) -> bool:
		table = frappe.qb.DocType("Sessions")
		stored = frappe.qb.from_(table).select(table.sid).where(table.sid == sid_hash).run()
		return bool(stored) or frappe.cache.hget("session", sid_hash) is not None

	def api_key_of(self, user) -> str:
		frappe.db.set_value("User", user, "api_key", frappe.generate_hash(length=15))
		set_encrypted_password("User", user, frappe.generate_hash(length=15), "api_secret")
		return user

	def has_api_key(self, user) -> bool:
		secret = get_decrypted_password("User", user, "api_secret", raise_exception=False)
		return bool(frappe.db.get_value("User", user, "api_key") or secret)

	def test_a_failing_only_domain_ends_the_clinics_sessions_and_api_keys(self):
		# Staff who opened an old bookmark, and integrations still pointed at the domain, sent their
		# session cookie or API key to whoever holds it now. Neither is tied to a host: both would
		# work on any address of the clinic.
		domain, claim = self.only_domain("sessions")
		people = self.f.A.staff, self.f.A.client, self.f.B.staff
		staff, client, other = (self.session_of(user) for user in people)
		for user in people:
			self.api_key_of(user)
		RECORDS.clear()
		self.overdue(claim)
		logged_out = {"operation": "Logout", "user": ["in", list(people)]}
		earlier = frappe.get_all("Activity Log", filters=logged_out, pluck="name")
		domains.recheck_verified()  # the first of the last days
		# as when Frappe ends a session, each user it ended one for has a "logged out" row
		rows = frappe.get_all("Activity Log", filters=logged_out, fields=["name", "user"])
		self.assertEqual(
			sorted(row.user for row in rows if row.name not in earlier),
			sorted([self.f.A.staff, self.f.A.client]),
		)
		self.assertFalse(self.has_session(staff))
		self.assertFalse(self.has_session(client))  # portal clients are members too
		self.assertTrue(self.has_session(other))  # another clinic is untouched
		self.assertEqual([self.has_api_key(user) for user in people], [False, False, True])

		# and again at the withdrawal, for whatever was started in between
		staff, client = self.session_of(self.f.A.staff), self.session_of(self.f.A.client)
		self.api_key_of(self.f.A.staff)
		over = add_to_date(now_datetime(), days=-(domains.ONLY_DOMAIN_GRACE_DAYS + 1))
		frappe.db.set_value(CLAIM, claim, "withdrawal_due_since", over)
		domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", domain))
		self.assertFalse(self.has_session(staff) or self.has_session(client))
		self.assertTrue(self.has_session(other))
		self.assertEqual([self.has_api_key(user) for user in people], [False, False, True])

	def test_a_domain_that_stops_verifying_puts_its_mailboxes_on_hold_until_it_verifies_again(self):
		# A set-password link sent to a mailbox on a lapsed domain works on any host where its user
		# may sign in: the hold can't wait for the withdrawal, days later.
		self.undo_afterwards()
		domain = self.verified("failing")
		exposed = self.on_the_domain(domain)
		saved = dict(RECORDS)
		self.assertIsNone(passwords.held_domain(exposed))
		RECORDS.clear()
		domains.recheck_verified()  # the first failed check: the record is gone
		self.assertTrue(frappe.db.exists("Clinic Domain", domain))  # far from withdrawn
		self.assertEqual(passwords.held_domain(exposed), domain)
		self.assertEqual(passwords.held_domain(f"new.person@mail.{domain}"), domain)  # no user yet
		self.assertIsNone(passwords.held_domain(self.admin_a))
		told = self.notices(self.f.platform, domain)
		self.assertTrue(any("stopped verifying" in s and "1 users" in s for s in told), told)

		user = frappe.get_doc("User", exposed)
		with patch.object(user, "password_reset_mail") as reset_mail:
			self.assertIsNone(user._reset_password(send_email=True))  # Forgot Password
		reset_mail.assert_not_called()
		invited = {"doctype": "User", "email": f"invited@{domain}", "first_name": "Invited"}
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({**invited, "send_welcome_email": 1}).insert()  # an invitation
		activation = frappe._dict(name="synthetic", email=f"admin@{domain}", clinic_name="Synthetic")
		with mailbox() as box, self.assertRaises(frappe.ValidationError):
			provisioning._send_activation(activation, f"synthetic.{PLATFORM_DOMAIN}")
		self.assertFalse(box.sent)

		domains.recheck_verified()
		self.assertEqual(len(self.notices(self.f.platform, domain)), len(told))  # told once

		RECORDS.update(saved)
		domains.recheck_verified()  # the record is back: the domain is the clinic's again
		self.assertIsNone(passwords.held_domain(exposed))
		self.assertTrue(frappe.get_doc("User", exposed)._reset_password())

	def test_a_domain_whose_dns_stops_answering_puts_its_mailboxes_on_hold(self):
		self.undo_afterwards()
		domain = self.verified("dark")
		exposed = self.on_the_domain(domain)
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.recheck_verified()
		self.assertEqual(passwords.held_domain(exposed), domain)
		domains.recheck_verified()  # it answers again, with its record
		self.assertIsNone(passwords.held_domain(exposed))

	def test_a_contact_who_left_the_clinic_is_not_told(self):
		self.undo_afterwards()
		former = make_user("former-contact@elsewhere.example", ["Clinic Admin"])
		account = frappe.db.get_value("Clinic Account", {"company": self.f.A.company}, "name")
		frappe.db.set_value("Clinic Account", account, "primary_contact", former)
		self.assertNotIn(former, domains._clinic_admins(self.f.A.company))
		grant_clinic(former, self.f.A.company)
		tenancy.clear_membership_cache()
		self.assertIn(former, domains._clinic_admins(self.f.A.company))

	def test_the_control_lookup_needs_a_name_outside_the_platform(self):
		# The platform's own name can come from a local zone or a cache while the resolver reaches
		# nothing else: then a failed lookup of a clinic's domain still says nothing about it.
		domain = self.verified("control")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")

		def only_the_platform_answers(name):
			if name == PLATFORM_DOMAIN:
				return []
			raise domains.DnsLookupFailed(name)

		with patch.object(domains, "txt_records", side_effect=only_the_platform_answers):
			domains.recheck_verified()
		self.assertIsNone(frappe.db.get_value(CLAIM, claim, "unreachable_since"))

		def one_outside_name_answers(name):
			if name in (PLATFORM_DOMAIN, domains.CONTROL_NAMES[-1]):
				return []
			raise domains.DnsLookupFailed(name)

		with patch.object(domains, "txt_records", side_effect=one_outside_name_answers):
			domains.recheck_verified()
		self.assertTrue(frappe.db.get_value(CLAIM, claim, "unreachable_since"))

	def test_an_answer_ends_an_unreachable_spell(self):
		domain = self.verified("back")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		frappe.db.set_value(CLAIM, claim, "unreachable_since", add_to_date(now_datetime(), days=-10))
		domains.recheck_verified()  # the record is published and DNS answers
		self.assertIsNone(frappe.db.get_value(CLAIM, claim, "unreachable_since"))

	def test_a_republished_record_resets_the_count(self):
		domain = self.verified("flaky")
		claim = frappe.db.get_value(CLAIM, {"domain": domain}, "name")
		saved = dict(RECORDS)
		RECORDS.clear()
		domains.recheck_verified()
		self.assertEqual(frappe.db.get_value(CLAIM, claim, "failures"), 1)
		RECORDS.update(saved)
		domains.recheck_verified()
		self.assertEqual(frappe.db.get_value(CLAIM, claim, ["failures", "failing_since"]), (0, None))


class TestCertificates(DomainCase):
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
		hooks = ["clinic_network.domains.manual_tls_issuer", "clinic_network.tests.test_domains.fake_txt"]
		with patch("frappe.get_hooks", return_value=hooks):
			self.assertIs(domains._issuer(), fake_txt)


class TestClinicDomainGuards(DomainCase):
	def insert(self, domain, company=None, **values):
		return frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": domain, "company": company or self.f.A.company, **values}
		).insert()

	def test_an_archived_clinic_gets_no_verified_domain_from_anyone(self):
		# Archived is final (purged, or about to be): nothing gives the clinic a host again, a
		# Platform Admin in the desk included. An unverified row resolves to nothing: the purge
		# keeps the clinic's platform address that way, and a move of the platform domain inserts it.
		a = self.f.A.company
		kept = self.insert(own_domain("kept"))  # unverified, from before
		label = f"late-{frappe.generate_hash(length=6).lower()}"
		late = (own_domain("late"), f"{label}.{PLATFORM_DOMAIN}")
		with archived(a), set_user(self.f.platform):
			for domain in late:
				with (
					self.subTest(domain=domain),
					self.assertRaisesRegex(frappe.ValidationError, "verified domain"),
				):
					self.insert(domain, dns_verified=1)
				self.assertFalse(frappe.db.exists("Clinic Domain", domain))
			for name in (kept.name, self.insert(late[1]).name):  # the second: a moved platform address
				doc = frappe.get_doc("Clinic Domain", name)
				doc.dns_verified = 1
				with (
					self.subTest(verifies=name),
					self.assertRaisesRegex(frappe.ValidationError, "verified domain"),
				):
					doc.save()
				doc.reload()
				doc.tls_status = domains.TLS_FAILED
				doc.save()  # any other change
			theirs = self.insert(own_domain("another-clinic"), self.f.B.company, dns_verified=1)
		tenancy.clear_domain_cache()
		for host in (kept.name, late[1]):
			self.assertIsNone(tenancy.clinic_for_host(host), host)
		self.assertFalse(frappe.db.exists(CLAIM, {"company": a, "domain": ["in", [kept.name, *late]]}))
		self.assertEqual(tenancy.clinic_for_host(theirs.name), self.f.B.company)

	def test_an_archived_clinic_gets_no_new_domain_of_its_own(self):
		# Not an unverified one either. Once the clinic is purged nothing removes such a row, and a
		# domain that has a Clinic Domain verifies for no other clinic ("already in use"): its real
		# owner would be locked out. An address under the platform domain is no clinic's to claim,
		# so that one is accepted unverified: a move of the platform domain inserts it.
		a, b = self.f.A.company, self.f.B.company
		late = own_domain("late")
		moved = f"moved-{frappe.generate_hash(length=6).lower()}.{PLATFORM_DOMAIN}"
		with archived(a), set_user(self.f.platform):
			with self.assertRaisesRegex(frappe.ValidationError, "new domain"):
				self.insert(late)
			self.insert(moved)
			theirs = self.insert(own_domain("another-clinic"), b)  # every other clinic: as before
		self.assertFalse(frappe.db.exists("Clinic Domain", late))
		self.assertEqual(frappe.db.get_value("Clinic Domain", theirs.name, "company"), b)
		tenancy.clear_domain_cache()
		self.assertIsNone(tenancy.clinic_for_host(moved))
		# so the domain stays free for the clinic that owns it
		self.add(self.admin_b, late)
		self.publish(late, b)
		with archived(a):
			self.check(self.admin_b, late)
		self.assertEqual(tenancy.clinic_for_host(late), b)

	def test_company_cannot_change(self):
		doc = self.insert(own_domain("move"))
		doc.company = self.f.B.company
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_domain_cannot_be_edited(self):
		doc = self.insert(own_domain("fixed"))
		for value in (f"www.{PLATFORM_DOMAIN}", PLATFORM_DOMAIN, own_domain("other")):
			doc.domain = value
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				doc.save()

	def test_platform_domain_and_reserved_labels_are_refused_for_everyone(self):
		configure(brand_names="Lumen")
		for domain in (
			PLATFORM_DOMAIN,
			f"www.{PLATFORM_DOMAIN}",
			f"admin.{PLATFORM_DOMAIN}",
			f"mta-sts.{PLATFORM_DOMAIN}",
			f"lumen.{PLATFORM_DOMAIN}",
		):
			with self.subTest(domain=domain), self.assertRaises(frappe.ValidationError):
				self.insert(domain)

	def test_malformed_hosts_are_refused(self):
		for domain in ("bad_host.example", "10.0.0.1", "nodot", "a..b.example"):
			with self.subTest(domain=domain), self.assertRaises(frappe.ValidationError):
				self.insert(domain)
