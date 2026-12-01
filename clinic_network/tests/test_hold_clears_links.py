"""A clinic domain that goes on hold cancels the links already sent to mailboxes on it (spec 3.1;
specs/003-provisioning, held domains).

While a domain is held (`domains.suspect_domains`), using a link is refused. Without more, a link
sent before the hold would work again once the hold ends (the domain verifies again, or a Platform
Admin deletes its Clinic Reset Hold), although the mailbox may have changed hands meanwhile. Each
hold-start path is tested: a staff invite, a new clinic's activation link and a set-password key
sent before the hold are refused after it ends. Links of other clinics and on other domains are
untouched. Synthetic data only.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.tests.classes.context_managers import set_user
from frappe.utils.data import sha256_hash
from frappe.utils.password import check_password

from clinic_network import domains, provisioning, staff, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_user
from clinic_network.tests.provisioning_helpers import configure, confirmed_signup, mailbox, run_job
from clinic_network.tests.test_domains import (
	HOLD,
	PASSWORD,
	RECORDS,
	DomainCase,
	domain_mail,
	domains_unreachable,
	own_domain,
)
from clinic_network.tests.test_staff import INVALID, Mailbox, clear_limits, make_staff_clinic, on_host

INVITE = "Clinic Staff Invite"
SIGNUP = "Clinic Signup"
INVALID_KEY = "The reset password link has either been used before or is invalid"


def key_of(link: str) -> str:
	return parse_qs(urlsplit(link).query)["key"][0]


class TestHoldClearsLinks(DomainCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		configure()
		# clinics with platform subdomains, as provisioned clinics have: S holds the domain that
		# goes on hold, T is another clinic
		cls.S, cls.T = make_staff_clinic("S"), make_staff_clinic("T")

	def setUp(self):
		super().setUp()
		frappe.db.savepoint("hold_links")
		self.addCleanup(tenancy.clear_membership_cache)
		self.addCleanup(tenancy.clear_domain_cache)
		self.addCleanup(frappe.db.rollback, save_point="hold_links")
		clear_limits()
		self.invite_mail = Mailbox()
		mail = patch.object(staff, "_send_mail", side_effect=self.invite_mail)
		mail.start()
		self.addCleanup(mail.stop)
		self.domain = self.verified("held", user=self.S.admin, company=self.S.company)

	# --- the links sent before the hold ----------------------------------------------------------

	def invite(self, clinic, email: str) -> str:
		with set_user(clinic.admin):
			staff.invite(email, "Ina", ["Physician"])
		return self.invite_mail.token_for(email)

	def signup(self, email: str):
		with mailbox() as box:
			name = confirmed_signup(box, email=email)
			run_job(name)
		host, token = box.activation_for(email)
		return frappe._dict(
			name=name, company=frappe.db.get_value(SIGNUP, name, "company"), host=host, token=token
		)

	def reset_key(self, user: str) -> str:
		return key_of(frappe.get_doc("User", user)._reset_password())

	def send_links(self, signups: bool = True) -> frappe._dict:
		"""Links sent to mailboxes on the domain (`held`) and elsewhere (`kept`), before any hold."""
		tag, domain = frappe.generate_hash(length=6).lower(), self.domain
		staff_on_domain = make_user(f"staff-{tag}@{domain}", ["Physician"])
		grant_clinic(staff_on_domain, self.S.company)
		tenancy.clear_membership_cache()
		links = frappe._dict(
			held_invites=[
				(self.S, self.invite(self.S, f"new-{tag}@{domain}")),
				(self.S, self.invite(self.S, f"sub-{tag}@mail.{domain}")),  # a subdomain's mailbox
				# another clinic's invite to a mailbox on the domain: the mailbox is what's in doubt
				(self.T, self.invite(self.T, f"t-{tag}@{domain}")),
			],
			kept_invites=[
				(self.T, self.invite(self.T, f"t-{tag}@elsewhere.example")),
				(self.S, self.invite(self.S, f"look-{tag}@not{domain}")),  # names that only look alike
				(self.S, self.invite(self.S, f"look-{tag}@{domain}.example")),
			],
			held_keys=[(staff_on_domain, self.reset_key(staff_on_domain))],
			kept_keys=[
				(self.S.member, self.reset_key(self.S.member)),
				(self.T.member, self.reset_key(self.T.member)),
			],
		)
		if signups:
			links.held_signup = self.signup(f"admin-{tag}@{domain}")
			links.kept_signup = self.signup(f"admin-{tag}@kept.example")
		return links

	# --- after the hold has ended ------------------------------------------------------------------

	def activate(self, company: str, token: str, host: str | None = None) -> str:
		with on_host(company, host), set_user("Guest"):
			return provisioning.activate(token)

	def assert_refused(self, company: str, token: str, host: str | None = None):
		with self.assertRaises(frappe.ValidationError) as caught:
			self.activate(company, token, host)
		self.assertEqual(str(caught.exception), INVALID)
		frappe.clear_messages()

	def assert_links_cancelled(self, links):
		self.assertNotIn(self.domain, domains.suspect_domains())  # the hold is over
		for clinic, token in links.held_invites:
			with self.subTest(invite=token[:6]):
				row = frappe.db.get_value(INVITE, {"token_hash": provisioning._hash(token)})
				self.assertIsNone(row)
				self.assert_refused(clinic.company, token)
		# the clinic admin's list is unchanged: still Pending, same expiry; a resend sends a new link
		pending = [
			row
			for row in frappe.get_all(INVITE, filters={"status": "Pending"}, fields=["email", "expires_on"])
			if domains.on_domain(row.email, self.domain)
		]
		self.assertEqual(len(pending), len(links.held_invites))
		self.assertTrue(all(row.expires_on for row in pending))
		for user, key in links.held_keys:
			with self.subTest(user=user):
				self.assertFalse(frappe.db.get_value("User", {"reset_password_key": sha256_hash(key)}))
				answer = provisioning_update_password(key)
				self.assertEqual(answer, INVALID_KEY)
				with self.assertRaises(frappe.AuthenticationError):
					check_password(user, PASSWORD)
		if links.get("held_signup"):
			signup = links.held_signup
			self.assertEqual(
				frappe.db.get_value(SIGNUP, signup.name, ["activation_hash", "activation_expires_on"]),
				(None, None),
			)
			self.assert_refused(signup.company, signup.token, signup.host)

	def assert_links_kept(self, links):
		for _clinic, token in links.kept_invites:
			with self.subTest(invite=token[:6]):
				self.assertTrue(frappe.db.get_value(INVITE, {"token_hash": provisioning._hash(token)}))
		for user, key in links.kept_keys:
			with self.subTest(user=user):
				self.assertEqual(frappe.db.get_value("User", {"reset_password_key": sha256_hash(key)}), user)
		if links.get("kept_signup"):
			signup = links.kept_signup
			self.assertEqual(
				frappe.db.get_value(SIGNUP, signup.name, "activation_hash"), provisioning._hash(signup.token)
			)
		# and they still work
		clinic, token = links.kept_invites[0]
		self.assertTrue(self.activate(clinic.company, token).startswith("/update-password?key="))

	# --- each way a hold starts --------------------------------------------------------------------

	def test_the_first_failed_check_cancels_the_links_sent_before_it(self):
		links = self.send_links()
		saved = dict(RECORDS)
		RECORDS.clear()
		domains.recheck_verified()  # the record is gone: on hold
		self.assertIn(self.domain, domains.suspect_domains())
		told = self.notices(self.f.platform, self.domain)
		self.assertTrue(any("stopped verifying" in s and "5 links" in s for s in told), told)
		RECORDS.update(saved)
		domains.recheck_verified()  # back within the grace period: the hold ends, no Clinic Reset Hold
		self.assertFalse(frappe.db.exists(HOLD, self.domain))
		self.assert_links_cancelled(links)
		self.assert_links_kept(links)

	def test_a_domain_whose_dns_stops_answering_cancels_the_links_sent_before(self):
		links = self.send_links(signups=False)
		with patch.object(domains, "txt_records", side_effect=domains_unreachable):
			domains.recheck_verified()
		self.assertIn(self.domain, domains.suspect_domains())
		domains.recheck_verified()  # it answers again, with its record
		self.assert_links_cancelled(links)
		self.assert_links_kept(links)

	def test_links_are_cancelled_even_when_no_user_is_on_the_domain(self):
		# pending invites have no User yet: the clearing doesn't wait for one
		tag = frappe.generate_hash(length=6).lower()
		token = self.invite(self.S, f"only-invite-{tag}@{self.domain}")
		saved = dict(RECORDS)
		RECORDS.clear()
		domains.recheck_verified()
		told = self.notices(self.f.platform, self.domain)
		self.assertTrue(any("stopped verifying" in s and "1 link already sent" in s for s in told), told)
		self.assertFalse(any("users" in s for s in told), told)  # no user is on it: no "0 users"
		RECORDS.update(saved)
		domains.recheck_verified()
		self.assert_refused(self.S.company, token)

	def test_a_reset_hold_on_removal_cancels_the_links_sent_before_it(self):
		# the record went since the last check, and the clinic admin removes the domain: the
		# Clinic Reset Hold is the first hold
		links = self.send_links(signups=False)
		del RECORDS[domains.txt_name(self.domain)]
		with set_user(self.S.admin):
			domains.remove_domain(self.domain)
		self.assertTrue(frappe.db.exists(HOLD, self.domain))
		told = self.notices(self.f.platform, self.domain)
		self.assertTrue(any("on hold" in s and "4 links" in s for s in told), told)
		with set_user(self.f.platform):
			frappe.delete_doc(HOLD, self.domain)  # a Platform Admin lifts it
		self.assert_links_cancelled(links)
		self.assert_links_kept(links)

	def test_a_reset_hold_made_by_hand_cancels_the_links_sent_before_it(self):
		links = self.send_links(signups=False)
		hold = {"doctype": HOLD, "domain": self.domain, "company": self.S.company}
		frappe.get_doc({**hold, "withdrawn_on": frappe.utils.now_datetime()}).insert()  # as Administrator
		self.assertIn(self.domain, domains.suspect_domains())
		with set_user(self.f.platform):
			frappe.delete_doc(HOLD, self.domain)
		self.assert_links_cancelled(links)
		self.assert_links_kept(links)

	def test_a_withdrawal_after_the_grace_period_keeps_the_links_cancelled(self):
		# the links went at the first failed check; the withdrawal's hold finds none left
		links = self.send_links(signups=False)
		claim = frappe.db.get_value("Clinic Domain Claim", {"domain": self.domain}, "name")
		RECORDS.clear()
		domains.recheck_verified()
		self.overdue(claim)
		with domain_mail():
			domains.recheck_verified()
		self.assertFalse(frappe.db.exists("Clinic Domain", self.domain))
		self.assertTrue(frappe.db.exists(HOLD, self.domain))
		with set_user(self.f.platform):
			frappe.delete_doc(HOLD, self.domain)
		self.assert_links_cancelled(links)
		self.assert_links_kept(links)

	def overdue(self, claim):
		failing_since = frappe.utils.add_to_date(
			frappe.utils.now_datetime(), hours=-(domains.RECHECK_GRACE_HOURS + 1)
		)
		frappe.db.set_value(
			"Clinic Domain Claim",
			claim,
			{"failures": domains.RECHECK_FAILURES, "failing_since": failing_since},
		)

	def notices(self, user, domain):
		return frappe.get_all(
			"Notification Log",
			filters={"for_user": user, "subject": ["like", f"%{domain}%"]},
			pluck="subject",
		)


def provisioning_update_password(key: str) -> str:
	"""Frappe's update_password through clinic_network's override, as a guest with the key."""
	from clinic_network import passwords

	with set_user("Guest"):
		answer = passwords.update_password(new_password=PASSWORD, key=key)
	frappe.local.response.pop("http_status_code", None)
	return answer
