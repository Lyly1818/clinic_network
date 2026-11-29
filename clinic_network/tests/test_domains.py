"""Custom domains: a clinic adds its own domain with only a DNS change (spec 3.1, 12 Phase 2;
specs/003-provisioning US4). DNS and TLS go through adapters; tests use fakes."""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import add_days, add_to_date, now_datetime

from clinic_network import domains, provisioning, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user
from clinic_network.tests.provisioning_helpers import PLATFORM_DOMAIN, configure

RECORDS: dict[str, list[str]] = {}
CLAIM = "Clinic Domain Claim"


def fake_txt(name):
	return list(RECORDS.get(name, []))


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
		self.assertIn(f"https://{subdomain}", notice["message"])  # where the clinic is now
		self.assertTrue(any(subdomain in subject for subject in self.notices(self.f.platform, domain)))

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
		with patch.object(domains, "_slug_base", return_value="admin"):  # a reserved label
			third = domains._assign_platform_subdomain(self.f.A.company)
		self.assertNotEqual(domains.platform_label(third), "admin")
		self.assertFalse(domains.is_reserved(domains.platform_label(third)))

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
	def insert(self, domain, company=None):
		return frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": domain, "company": company or self.f.A.company}
		).insert()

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
