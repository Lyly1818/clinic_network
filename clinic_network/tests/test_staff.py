"""Clinic staff invites (spec 3.1, 3.2, 3.4, 4.2, 7; ADR-002 §3-4; specs/011-staff-invites).

A clinic admin invites staff to their own clinic only, with allowlisted roles; the invitee joins
through provisioning's single-use activation link; deactivation ends access at once; every change
is in the clinic's audit log. Synthetic data only; the two-clinic fixture plus two clinics of
this module that have platform subdomains (as provisioned clinics do).
"""

import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.auth import LoginManager
from frappe.tests import IntegrationTestCase
from frappe.tests.classes.context_managers import set_user
from frappe.utils import add_days, add_to_date, now_datetime
from frappe.utils.password import update_password

from clinic_network import provisioning, staff, tenancy
from clinic_network.tests.fixtures import (
	give_role_past_guards,
	grant_clinic,
	make_company,
	make_two_clinics,
	make_user,
)
from clinic_network.tests.provisioning_helpers import PLATFORM_DOMAIN, configure
from clinic_network.tests.test_tenancy import PASSWORD, EndToEndCase

INVITE = "Clinic Staff Invite"
AUDIT = "Clinic Audit Log"
INVALID = "This link is invalid or has expired."
CLINICS = {
	"S": {"company": "Staff Clinic S (Test)", "abbr": "SCS", "domain": f"staff-s.{PLATFORM_DOMAIN}"},
	"T": {"company": "Staff Clinic T (Test)", "abbr": "SCT", "domain": f"staff-t.{PLATFORM_DOMAIN}"},
}
INVITE_PATH = "/api/method/clinic_network.staff.invite"
DEACTIVATE_PATH = "/api/method/clinic_network.staff.deactivate"
ACTIVATE_PATH = "/api/method/clinic_network.provisioning.activate"
SET_PASSWORD = "/api/method/frappe.core.doctype.user.user.update_password"
WHOAMI = "/api/method/frappe.auth.get_logged_user"


def make_staff_clinic(key: str) -> frappe._dict:
	"""A clinic with its platform subdomain, a Clinic Admin, a staff member and a portal client."""
	spec = CLINICS[key]
	company = make_company(spec["company"], spec["abbr"])
	if not frappe.db.exists("Clinic Account", {"company": company}):
		frappe.get_doc(
			{"doctype": "Clinic Account", "clinic_name": f"Staff Clinic {key}", "company": company}
		).insert()
	if not frappe.db.exists("Clinic Domain", spec["domain"]):
		frappe.get_doc(
			{
				"doctype": "Clinic Domain",
				"domain": spec["domain"],
				"company": company,
				"is_primary": 1,
				"dns_verified": 1,
				"tls_status": "Active",
			}
		).insert()
	slug = key.lower()
	admin = make_user(f"admin-{slug}@staff-{slug}.test", ["Clinic Admin", "Healthcare Administrator"])
	grant_clinic(admin, company)
	member = make_user(f"member-{slug}@staff-{slug}.test", ["Physician"])
	grant_clinic(member, company)
	client = make_user(f"client-{slug}@staff-{slug}.test", [], user_type="Website User")
	if not frappe.db.exists("Patient", {"user_id": client}):
		frappe.get_doc(
			{
				"doctype": "Patient",
				"first_name": f"Portal Client {key}",
				"sex": "Female",
				"company": company,
				"user_id": client,
			}
		).insert()
	tenancy.clear_membership_cache()
	return frappe._dict(
		key=key, company=company, host=spec["domain"], admin=admin, member=member, client=client
	)


def masked(email: str) -> str:
	"""How audit rows name an invitee: the invite outlives nothing, the audit row outlives the invite."""
	local, domain = email.split("@", 1)
	return f"{local[0]}***@{domain}"


def new_email(prefix: str = "invitee") -> str:
	return f"{prefix}-{frappe.generate_hash(length=8).lower()}@invited.example"


class Mailbox:
	"""Captures what staff.py emails (staff._send_mail)."""

	def __init__(self):
		self.sent: list[dict] = []

	def __call__(self, recipient, subject, message):
		self.sent.append({"to": recipient, "subject": subject, "message": message})

	def to(self, recipient) -> list[dict]:
		return [m for m in self.sent if m["to"] == recipient]

	def links_to(self, recipient) -> list[tuple[str, str]]:
		"""(host, token) of each activation link sent to `recipient`, oldest first."""
		found = [
			link
			for m in self.to(recipient)
			for link in re.findall(r"https?://([^/\"']+)/clinic-activate\?token=([\w-]+)", m["message"])
		]
		return list(dict.fromkeys(found))  # each link is in the text and in its href

	def token_for(self, recipient) -> str:
		return self.links_to(recipient)[-1][1]


SUBDOMAINS = {spec["company"]: spec["domain"] for spec in CLINICS.values()}


@contextmanager
def on_host(company: str | None, host: str | None = None):
	"""A request on `host`, which belongs to `company` (None: the platform host); by default the
	clinic's platform subdomain."""
	host = host or SUBDOMAINS.get(company) or PLATFORM_DOMAIN
	previous = getattr(frappe.local, "clinic_company", None), getattr(frappe.local, "request", None)
	frappe.local.clinic_company = company
	frappe.local.request = SimpleNamespace(host=host, path="/api/method/test", headers={}, method="POST")
	try:
		with patch.object(tenancy, "in_request", return_value=True):
			yield
	finally:
		frappe.local.clinic_company, frappe.local.request = previous


def add_session(user: str) -> str:
	"""A stored sign-in session of `user` (a Sessions row, as Frappe writes one at login)."""
	sid = frappe.generate_hash(length=32)
	table = frappe.qb.DocType("Sessions")
	frappe.qb.into(table).columns(
		table.user, table.sid, table.sessiondata, table.status, table.lastupdate
	).insert(user, sid, "{}", "Active", now_datetime()).run()
	return sid


@contextmanager
def in_a_request():
	"""`frappe.local.login_manager` set, as every request has one (HTTPRequest.set_session): User's
	validate then signs a user out through it when they're disabled (check_enable_disable)."""
	manager = LoginManager.__new__(LoginManager)  # no request to resume a session from
	with patch.object(frappe.local, "login_manager", manager, create=True):
		yield


DAY, HOUR = 24 * 60 * 60, 60 * 60


def mail_counters(company: str, email: str) -> tuple[str, str]:
	"""The Redis keys of the per-clinic-and-address and the site-wide mail counters."""
	return (
		staff._counter_key(f"staff_mail:{provisioning._hash(company + chr(10) + email)}"),
		staff._counter_key(f"staff_mail_site:{provisioning._hash(email)}"),
	)


def invite_counter(company: str) -> str:
	return staff._counter_key(f"staff_invites:{provisioning._hash(company)}")


def counter(key: str) -> int:
	return int(frappe.cache.get(key) or 0)  # nosemgrep: frappe-cache-breaks-multitenancy


def clear_limits():
	frappe.cache.delete_keys("rl:clinic_network.provisioning")
	frappe.cache.delete_keys("clinic_network:staff_")


class StaffCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		provisioning.ensure_setup()
		configure()
		cls.S, cls.T = make_staff_clinic("S"), make_staff_clinic("T")

	def setUp(self):
		# each test from the same starting point (IntegrationTestCase rolls back only per class)
		frappe.db.savepoint("staff_test")
		self.addCleanup(tenancy.clear_membership_cache)
		self.addCleanup(frappe.db.rollback, save_point="staff_test")
		clear_limits()
		tenancy.clear_membership_cache()
		self.box = Mailbox()
		mail = patch.object(staff, "_send_mail", side_effect=self.box)
		mail.start()
		self.addCleanup(mail.stop)

	def invite(self, email=None, roles=("Physician",), admin=None, **kwargs):
		email = new_email() if email is None else email
		with set_user(admin or self.S.admin):
			return staff.invite(email, kwargs.pop("first_name", "Ina"), list(roles), **kwargs)

	def accept(self, token, company=None, host=None):
		with on_host(company or self.S.company, host), set_user("Guest"):
			return provisioning.activate(token)

	def assert_refused_link(self, token, company=None, host=None):
		with self.assertRaises(frappe.ValidationError) as caught:
			self.accept(token, company, host)
		self.assertEqual(str(caught.exception), INVALID)
		frappe.clear_messages()

	def audit_reasons(self, company=None) -> list[str]:
		return frappe.get_all(
			AUDIT,
			filters={"company": company or self.S.company, "action": "staff"},
			pluck="reason",
			order_by="creation asc",
		)

	def make_member(self, roles=("Physician",), company=None) -> str:
		user = make_user(new_email("member"), list(roles))
		grant_clinic(user, company or self.S.company)
		tenancy.clear_membership_cache()
		return user


class TestAssignableRoles(StaffCase):
	def test_the_allowlist_is_offered(self):
		with set_user(self.S.admin):
			offered = set(staff.assignable_roles())
		self.assertLessEqual(
			{"Clinic Admin", "Healthcare Administrator", "Physician", "Nursing User"}, offered
		)
		self.assertLessEqual(offered, set(staff.ASSIGNABLE_ROLES))

	def test_superuser_platform_automatic_and_unlisted_roles_are_refused(self):
		for role in (
			"System Manager",
			"Administrator",
			"Platform Admin",
			"Platform Billing",
			"All",
			"Guest",
			"Desk User",
			"Website Manager",
			"No Such Role",
		):
			email = new_email()
			with self.subTest(role=role), self.assertRaises(frappe.ValidationError):
				self.invite(email, roles=("Physician", role))
			self.assertFalse(frappe.db.exists(INVITE, {"email": email}))
			self.assertEqual(self.box.to(email), [])

	def test_a_role_with_rights_on_user_is_never_assignable(self):
		for name in ("Synthetic Account Editor", "Synthetic Clinical Role"):
			if not frappe.db.exists("Role", name):
				frappe.get_doc({"doctype": "Role", "role_name": name, "desk_access": 1}).insert()
		perm = frappe.get_doc(
			{
				"doctype": "Custom DocPerm",
				"parent": "User",
				"parenttype": "DocType",
				"parentfield": "permissions",
				"role": "Synthetic Account Editor",
				"read": 1,
				"write": 1,
			}
		).insert()
		self.addCleanup(frappe.delete_doc, "Custom DocPerm", perm.name, ignore_permissions=True, force=True)
		hooked = ["Synthetic Account Editor", "Synthetic Clinical Role", "System Manager", "Platform Admin"]
		with patch.object(staff, "_hooked_roles", return_value=hooked):
			with set_user(self.S.admin):
				offered = set(staff.assignable_roles())
			self.assertIn("Synthetic Clinical Role", offered)  # a clinical app's role, no account rights
			self.assertFalse(offered & {"Synthetic Account Editor", "System Manager", "Platform Admin"})
			with self.assertRaises(frappe.ValidationError):
				self.invite(roles=("Synthetic Account Editor",))

	def test_an_allowlisted_role_given_rights_on_user_stops_being_assignable(self):
		perm = frappe.get_doc(
			{
				"doctype": "Custom DocPerm",
				"parent": "User Permission",
				"parenttype": "DocType",
				"parentfield": "permissions",
				"role": "Laboratory User",
				"read": 1,
			}
		).insert()
		self.addCleanup(frappe.delete_doc, "Custom DocPerm", perm.name, ignore_permissions=True, force=True)
		with set_user(self.S.admin):
			self.assertNotIn("Laboratory User", staff.assignable_roles())
		with self.assertRaises(frappe.ValidationError):
			self.invite(roles=("Laboratory User",))


class TestWhoMayManageStaff(StaffCase):
	def calls(self):
		return {
			"assignable_roles": lambda: staff.assignable_roles(),
			"list_staff": lambda: staff.list_staff(),
			"invite": lambda: staff.invite(new_email(), "Ina", ["Physician"]),
			"set_roles": lambda: staff.set_roles(self.S.member, ["Physician"]),
			"deactivate": lambda: staff.deactivate(self.S.member),
			"revoke_invite": lambda: staff.revoke_invite("whatever"),
			"resend_invite": lambda: staff.resend_invite("whatever"),
		}

	def test_only_the_clinics_own_admin_may_call(self):
		callers = {
			"staff without Clinic Admin": (self.S.member, self.S.company),
			"another clinic's admin": (self.T.admin, self.S.company),
			"platform user": (self.f.platform, None),
			"portal client": (self.S.client, self.S.company),
			"guest": ("Guest", self.S.company),
		}
		for label, (user, host) in callers.items():
			for name, call in self.calls().items():
				with self.subTest(caller=label, call=name), on_host(host), set_user(user):
					with self.assertRaises(frappe.PermissionError):
						call()
		self.assertEqual(self.box.sent, [])
		self.assertTrue(frappe.db.get_value("User", self.S.member, "enabled"))

	def test_other_clinics_members_portal_clients_and_invites_are_not_found(self):
		other_invite = self.invite(admin=self.T.admin)["name"]
		for user in (self.T.member, self.f.A.staff, self.S.client, self.f.A.client, "Administrator"):
			for name, call in {
				"set_roles": lambda user=user: staff.set_roles(user, ["Nursing User"]),
				"deactivate": lambda user=user: staff.deactivate(user),
			}.items():
				with self.subTest(user=user, call=name), set_user(self.S.admin):
					with self.assertRaises(frappe.DoesNotExistError):
						call()
		for name, call in {
			"revoke_invite": lambda: staff.revoke_invite(other_invite),
			"resend_invite": lambda: staff.resend_invite(other_invite),
		}.items():
			with self.subTest(call=name), set_user(self.S.admin), self.assertRaises(frappe.DoesNotExistError):
				call()
		self.assertTrue(frappe.db.get_value("User", self.T.member, "enabled"))
		self.assertEqual(frappe.db.get_value(INVITE, other_invite, "status"), "Pending")

	def test_the_list_shows_only_the_clinics_staff_and_invites(self):
		own = self.invite()["name"]
		other = self.invite(admin=self.T.admin)["name"]
		with set_user(self.S.admin):
			listed = staff.list_staff()
		users = {row["user"] for row in listed["staff"]}
		self.assertLessEqual({self.S.admin, self.S.member}, users)
		self.assertFalse(users & {self.T.admin, self.T.member, self.S.client, self.f.A.staff})
		invites = {row["name"] for row in listed["invites"]}
		self.assertIn(own, invites)
		self.assertNotIn(other, invites)
		self.assertNotIn("token_hash", listed["invites"][0])


class TestInvite(StaffCase):
	def test_an_invite_records_a_pending_invite_and_emails_a_link(self):
		email = new_email()
		result = self.invite(email.upper(), roles=("Physician", "Nursing User"), last_name="Vite")
		doc = frappe.get_doc(INVITE, result["name"])
		self.assertEqual((doc.company, doc.email, doc.status), (self.S.company, email, "Pending"))
		self.assertEqual(set(doc.roles.split("\n")), {"Physician", "Nursing User"})
		self.assertEqual(doc.invited_by, self.S.admin)
		self.assertFalse(frappe.db.exists("User", email))  # nothing exists until it is accepted
		((host, token),) = self.box.links_to(email)
		self.assertEqual(host, self.S.host)  # the clinic's platform subdomain
		self.assertEqual(doc.token_hash, provisioning._hash(token))
		self.assertEqual(result["status"], "Pending")
		self.assertEqual(result["email"], email)

	def test_existing_accounts_get_the_same_answer_and_no_link(self):
		administrator = frappe.db.get_value("User", "Administrator", "email")
		existing = {
			"another clinic's staff": self.T.member,
			"the fixture's other clinic's staff": self.f.B.staff,
			"a portal client of another clinic": self.f.A.client,
			"a portal client of this clinic": self.S.client,
			"a platform user": self.f.platform,
			"Administrator's address": administrator,
			"this clinic's own staff": self.S.member,
		}
		fresh = self.invite(new_email())
		before = {email: tenancy.user_clinics(email) for email in existing.values()}
		notices = set()
		for label, email in existing.items():
			with self.subTest(account=label):
				result = self.invite(email)
				self.assertEqual(set(result), set(fresh))
				self.assertEqual(
					{k: v for k, v in result.items() if k not in ("name", "email", "expires_on")},
					{k: v for k, v in fresh.items() if k not in ("name", "email", "expires_on")},
				)
				self.assertFalse(frappe.db.get_value(INVITE, result["name"], "token_hash"))
				self.assertEqual(self.box.links_to(email), [])
				(notice,) = self.box.to(email)
				notices.add(notice["message"])
		self.assertEqual(len(notices), 1)  # one generic notice, whatever the account is
		tenancy.clear_membership_cache()
		self.assertEqual({email: tenancy.user_clinics(email) for email in existing.values()}, before)
		with set_user(self.S.admin):
			listed = {row["email"]: row["status"] for row in staff.list_staff()["invites"]}
		self.assertEqual({listed[e] for e in existing.values()}, {"Pending"})

	def test_inviting_again_replaces_the_link(self):
		email = new_email()
		first = self.invite(email, roles=("Physician",))
		second = self.invite(email, roles=("Nursing User",))
		self.assertEqual(first["name"], second["name"])
		self.assertEqual(frappe.db.count(INVITE, {"email": email}), 1)
		(_, old), (_, new) = self.box.links_to(email)
		self.assert_refused_link(old)
		self.accept(new)
		self.assertIn("Nursing User", frappe.get_roles(email))
		self.assertNotIn("Physician", frappe.get_roles(email))

	def test_resend_and_revoke(self):
		email = new_email()
		name = self.invite(email)["name"]
		with set_user(self.S.admin):
			staff.resend_invite(name)
		(_, old), (_, new) = self.box.links_to(email)
		self.assert_refused_link(old)
		with set_user(self.S.admin):
			staff.revoke_invite(name)
		self.assertEqual(frappe.db.get_value(INVITE, name, "status"), "Revoked")
		self.assert_refused_link(new)
		with set_user(self.S.admin), self.assertRaises(frappe.ValidationError):
			staff.resend_invite(name)  # a revoked invite isn't sent again

	def test_malformed_emails_are_refused(self):
		for email in ("not-an-email", "", "a@b@c.example"):
			with self.subTest(email=email), self.assertRaises(frappe.ValidationError):
				self.invite(email)

	def test_a_clinic_without_a_platform_subdomain_cant_invite(self):
		email = new_email()
		with patch("clinic_network.passwords.platform_subdomain", return_value=None):
			with self.assertRaises(frappe.ValidationError):
				self.invite(email)
		self.assertFalse(frappe.db.exists(INVITE, {"email": email}))
		self.assertEqual(self.box.sent, [])

	def test_invites_are_rate_limited_per_clinic(self):
		for _ in range(staff.INVITES_PER_HOUR):
			self.invite()
		with self.assertRaises(frappe.RateLimitExceededError):
			self.invite()
		self.invite(admin=self.T.admin)  # another clinic has its own limit

	def test_invite_emails_are_capped_per_clinic_and_address(self):
		email = new_email()
		results = [self.invite(email) for _ in range(staff.MAILS_PER_ADDRESS + 1)]
		self.assertEqual(len(self.box.to(email)), staff.MAILS_PER_ADDRESS)
		self.assertEqual({r["status"] for r in results}, {"Pending"})
		self.invite(email, admin=self.T.admin)  # another clinic can't use up this clinic's cap
		self.assertEqual(len(self.box.to(email)), staff.MAILS_PER_ADDRESS + 1)

	def test_past_the_cap_the_link_already_sent_keeps_working(self):
		email = new_email()
		for _ in range(staff.MAILS_PER_ADDRESS):
			name = self.invite(email)["name"]
		token = self.box.token_for(email)
		self.invite(email)  # nothing sent: the token must not change
		with set_user(self.S.admin):
			staff.resend_invite(name)
		self.assertEqual(len(self.box.to(email)), staff.MAILS_PER_ADDRESS)
		self.accept(token)
		self.assertTrue(frappe.db.exists("User", email))

	def test_a_refused_send_is_taken_off_both_counters(self):
		"""Each send counts itself on both counters and is decided on the counts that gives back; a
		refused send is taken off both again (review of #23)."""
		email = new_email()
		for _ in range(staff.MAILS_PER_ADDRESS):
			self.invite(email)
		clinic, site = mail_counters(self.S.company, email)
		self.assertEqual((counter(clinic), counter(site)), (staff.MAILS_PER_ADDRESS, staff.MAILS_PER_ADDRESS))
		self.assertFalse(staff._mail_allowed(self.S.company, email))
		self.assertEqual((counter(clinic), counter(site)), (staff.MAILS_PER_ADDRESS, staff.MAILS_PER_ADDRESS))
		self.invite(email, admin=self.T.admin)  # another clinic still has its whole per-address cap
		other, _site = mail_counters(self.T.company, email)
		self.assertEqual((counter(other), counter(site)), (1, staff.MAILS_PER_ADDRESS + 1))

	def test_a_counter_without_an_expiry_gets_one_back(self):
		"""A counter that expired between two of its commands comes back without an expiry and would
		never reset again: invites to the address (or from the clinic) stopped for good. Every count
		leaves an expiry on its counter, also when the send is refused (review of #23)."""
		email = new_email()
		clinic, site = mail_counters(self.S.company, email)
		invites = invite_counter(self.S.company)
		for key in (clinic, site, invites):
			frappe.cache.set(key, 0)  # nosemgrep: frappe-cache-breaks-multitenancy
			self.assertEqual(frappe.cache.ttl(key), -1)  # no expiry
		self.invite(email)
		for key, ttl in ((clinic, DAY), (site, DAY), (invites, HOUR)):
			self.assertTrue(0 < frappe.cache.ttl(key) <= ttl, key)
		# refused: the expiry is still set, and the other counter isn't left below zero
		frappe.cache.set(clinic, staff.MAILS_PER_ADDRESS)  # nosemgrep: frappe-cache-breaks-multitenancy
		frappe.cache.delete(site)
		self.assertFalse(staff._mail_allowed(self.S.company, email))
		self.assertTrue(0 < frappe.cache.ttl(clinic) <= DAY)
		self.assertEqual(counter(site), 0)
		self.assertTrue(0 < frappe.cache.ttl(site) <= DAY)

	def test_a_site_wide_ceiling_per_address(self):
		email = new_email()
		with patch.object(staff, "MAILS_PER_ADDRESS_SITE", 2):
			self.invite(email, admin=self.S.admin)
			self.invite(email, admin=self.T.admin)
			self.invite(email, admin=self.S.admin)  # refused by the site ceiling
		self.assertEqual(len(self.box.to(email)), 2)
		# the refused send used up neither counter: this clinic still has its full per-address cap
		for _ in range(staff.MAILS_PER_ADDRESS - 1):
			self.invite(email, admin=self.S.admin)
		self.assertEqual(len(self.box.to(email)), 2 + staff.MAILS_PER_ADDRESS - 1)


class TestAccept(StaffCase):
	def test_accepting_creates_one_member_of_that_clinic(self):
		email = new_email()
		self.invite(email, roles=("Physician", "Nursing User"), last_name="Vite")
		path = self.accept(self.box.token_for(email))
		self.assertTrue(path.startswith("/update-password?key="))
		user = frappe.get_doc("User", email)
		self.assertTrue(user.enabled)
		self.assertEqual((user.first_name, user.last_name, user.user_type), ("Ina", "Vite", "System User"))
		self.assertEqual({r.role for r in user.roles}, {"Physician", "Nursing User"})
		self.assertNotIn("System Manager", frappe.get_roles(email))
		perms = frappe.get_all(
			"User Permission",
			filters={"user": email},
			fields=["allow", "for_value", "apply_to_all_doctypes", "is_default"],
		)
		self.assertEqual(
			[(p.allow, p.for_value, p.apply_to_all_doctypes, p.is_default) for p in perms],
			[("Company", self.S.company, 1, 1)],
		)
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(email), {self.S.company})
		self.assertEqual(tenancy.access(email), (tenancy.CLINIC, self.S.company))
		with set_user(email):
			self.assertEqual(frappe.defaults.get_user_default("Company"), self.S.company)
		invite = frappe.get_doc(INVITE, {"email": email})
		self.assertEqual((invite.status, invite.user, invite.token_hash), ("Accepted", email, None))
		self.assertTrue(invite.accepted_on)

	def test_a_link_works_once(self):
		email = new_email()
		self.invite(email)
		token = self.box.token_for(email)
		self.accept(token)
		self.assert_refused_link(token)

	def test_refused_links_keep_their_token(self):
		email = new_email()
		self.invite(email)
		token = self.box.token_for(email)
		stored = frappe.db.get_value(INVITE, {"email": email}, "token_hash")
		self.assert_refused_link("x" * 43)  # unknown
		self.assert_refused_link(token, company=self.T.company)  # another clinic's address
		own = f"own-{frappe.generate_hash(length=6).lower()}.example"
		frappe.get_doc(
			{"doctype": "Clinic Domain", "domain": own, "company": self.S.company, "dns_verified": 1}
		).insert()
		self.assert_refused_link(token, host=own)  # the clinic's own domain: its DNS is in other hands
		with on_host(None), set_user("Guest"), self.assertRaises(frappe.ValidationError):
			provisioning.activate(token)  # the platform host
		frappe.clear_messages()
		with patch("clinic_network.lifecycle.can", return_value=False):
			self.assert_refused_link(token)  # the clinic can't write
		with patch.object(staff, "_assignable", return_value=["Nursing User"]):
			self.assert_refused_link(token)  # a role no longer assignable
		frappe.db.set_value(INVITE, {"email": email}, "expires_on", add_to_date(now_datetime(), hours=-1))
		self.assert_refused_link(token)  # expired
		frappe.db.set_value(INVITE, {"email": email}, "expires_on", add_days(now_datetime(), 1))
		self.assertEqual(frappe.db.get_value(INVITE, {"email": email}, "token_hash"), stored)
		self.assertFalse(frappe.db.exists("User", email))
		self.accept(token)  # still good where it belongs
		self.assertTrue(frappe.db.exists("User", email))

	def test_an_email_that_got_an_account_meanwhile_is_refused(self):
		email = new_email()
		self.invite(email)
		make_user(email, ["Physician"])
		grant_clinic(email, self.T.company)
		self.assert_refused_link(self.box.token_for(email))
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(email), {self.T.company})

	def test_two_clinics_invite_the_same_email_and_the_first_link_used_wins(self):
		email = new_email()
		self.invite(email, admin=self.S.admin)
		s_token = self.box.token_for(email)
		self.invite(email, admin=self.T.admin)
		t_token = self.box.token_for(email)
		self.accept(t_token, company=self.T.company)
		self.assert_refused_link(s_token)
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(email), {self.T.company})


class TestAcceptOnASuspectDomain(StaffCase):
	def test_an_address_on_a_suspect_domain_gets_the_one_answer_and_no_account(self):
		# specs/003: a clinic domain that stopped verifying may be in other hands, and its mail with it
		email = new_email()
		self.invite(email)
		token = self.box.token_for(email)
		with patch("clinic_network.domains.suspect_domains", return_value={email.split("@")[1]}):
			self.assert_refused_link(token)
			self.assertFalse(frappe.db.exists("User", email))
		self.accept(token)  # nothing was burned: it works once the domain verifies again
		self.assertTrue(frappe.db.exists("User", email))


HELD = "held-clinic.example"  # a clinic domain that stopped verifying (domains.suspect_domains)
REAL_SEND_MAIL = staff._send_mail  # StaffCase patches it; one test goes through the Email Queue


@contextmanager
def held():
	with patch("clinic_network.domains.suspect_domains", return_value={HELD}):
		yield


def held_email(prefix: str = "invitee") -> str:
	return f"{prefix}-{frappe.generate_hash(length=8).lower()}@{HELD}"


class TestInviteToASuspectDomain(StaffCase):
	"""specs/003: a mailbox on a clinic domain that stopped verifying may be in other hands. An
	invite there stores no token and sends nothing (no link, no notice); the clinic admin sees the
	same answer, invite and audit row as for any other address (no enumeration)."""

	def assert_looks_ordinary(self, result, ordinary):
		self.assertEqual(set(result), set(ordinary))
		self.assertEqual(
			{k: v for k, v in result.items() if k not in ("name", "email", "expires_on")},
			{k: v for k, v in ordinary.items() if k not in ("name", "email", "expires_on")},
		)
		self.assertTrue(result["expires_on"])
		gap = abs((result["expires_on"] - ordinary["expires_on"]).total_seconds())
		self.assertLess(gap, 60)  # the same validity as an invite sent now

	def test_an_invite_sends_nothing_and_stores_no_token(self):
		with held():
			ordinary = self.invite(new_email())  # another address of the clinic: unaffected
		self.assertEqual(len(self.box.links_to(ordinary["email"])), 1)
		account = make_user(held_email("account"), ["Physician"])  # would get the "has an account" notice
		for label, email in (("no account", held_email()), ("an account", account)):
			with self.subTest(address=label), held():
				result = self.invite(email)
				self.assertEqual(self.box.to(email), [])
				self.assertFalse(frappe.db.get_value(INVITE, result["name"], "token_hash"))
				self.assert_looks_ordinary(result, ordinary)
				self.assertEqual(frappe.db.get_value(INVITE, result["name"], "status"), "Pending")
				self.assertIn(f"Invited {masked(email)} as Physician", self.audit_reasons())
				# counted like any other address: past the cap it then looks like any other too
				self.assertEqual(tuple(map(counter, mail_counters(self.S.company, email))), (1, 1))
		with set_user(self.S.admin):
			listed = {row["email"]: row["status"] for row in staff.list_staff()["invites"]}
		self.assertEqual(listed[account], "Pending")

	def test_nothing_is_queued_for_the_mail_hold_to_catch(self):
		"""domains.hold_mail (Email Queue before_insert) takes a held address off any queued email, but
		keeps the email, its working link included, as an error in the platform's Email Queue."""
		if not frappe.db.exists("Email Account", {"default_outgoing": 1}):  # as test_export's
			frappe.get_doc(
				{
					"doctype": "Email Account",
					"email_account_name": "Staff Invites (Test)",
					"email_id": "invites@platform.test",
					"enable_outgoing": 1,
					"default_outgoing": 1,
					"no_smtp_authentication": 1,
					"smtp_server": "smtp.platform.test",
				}
			).insert()
		with held(), patch.object(staff, "_send_mail", REAL_SEND_MAIL):
			before = frappe.db.count("Email Queue")
			self.invite(new_email())
			self.assertEqual(frappe.db.count("Email Queue"), before + 1)  # an ordinary invite is queued
			self.invite(held_email())
			self.assertEqual(frappe.db.count("Email Queue"), before + 1)

	def test_a_resend_sends_nothing_and_drops_the_link_sent_before_the_hold(self):
		email = held_email()
		name = self.invite(email)["name"]  # before the hold: an ordinary link
		old = self.box.token_for(email)
		ordinary = self.invite(new_email())
		with set_user(self.S.admin):
			ordinary = staff.resend_invite(ordinary["name"])
		with held(), set_user(self.S.admin):
			result = staff.resend_invite(name)
		self.assertEqual(self.box.links_to(email), [(self.S.host, old)])  # nothing new
		self.assertEqual(len(self.box.to(email)), 1)
		self.assertFalse(frappe.db.get_value(INVITE, name, "token_hash"))
		self.assert_looks_ordinary(result, ordinary)
		self.assertIn(f"Invite to {masked(email)} sent again as Physician", self.audit_reasons())
		self.assert_refused_link(old)  # also once the domain verifies again: the stored token is gone

	def test_past_the_cap_the_link_sent_before_the_hold_is_dropped_too(self):
		email = held_email()
		for _ in range(staff.MAILS_PER_ADDRESS):
			name = self.invite(email)["name"]
		old = self.box.token_for(email)
		expires = frappe.db.get_value(INVITE, name, "expires_on")
		with held():
			self.invite(email)
			with set_user(self.S.admin):
				staff.resend_invite(name)
		self.assertEqual(len(self.box.to(email)), staff.MAILS_PER_ADDRESS)
		self.assertFalse(frappe.db.get_value(INVITE, name, "token_hash"))
		# as for any address past the cap (test_past_the_cap_the_link_already_sent_keeps_working)
		self.assertEqual(frappe.db.get_value(INVITE, name, "expires_on"), expires)
		self.assert_refused_link(old)


class TestChanges(StaffCase):
	def test_role_changes_keep_roles_outside_the_allowlist(self):
		if not frappe.db.exists("Role", "Synthetic Clinical Role"):
			frappe.get_doc(
				{"doctype": "Role", "role_name": "Synthetic Clinical Role", "desk_access": 1}
			).insert()
		user = self.make_member(roles=("Physician", "Synthetic Clinical Role"))
		with set_user(self.S.admin):
			result = staff.set_roles(user, ["Nursing User", "Laboratory User"])
		self.assertEqual(set(result), {"Nursing User", "Laboratory User"})
		self.assertEqual(
			{r.role for r in frappe.get_doc("User", user).roles},
			{"Nursing User", "Laboratory User", "Synthetic Clinical Role"},
		)

	def test_role_changes_refuse_forbidden_roles(self):
		user = self.make_member()
		for roles in (["System Manager"], ["Platform Admin"], ["Physician", "Website Manager"], []):
			with self.subTest(roles=roles), set_user(self.S.admin), self.assertRaises(frappe.ValidationError):
				staff.set_roles(user, roles)
		self.assertEqual({r.role for r in frappe.get_doc("User", user).roles}, {"Physician"})

	def test_the_last_clinic_admin_is_kept(self):
		second = self.make_member(roles=("Clinic Admin",))
		with set_user(self.S.admin):
			staff.deactivate(second)  # another admin remains
		with set_user(self.S.admin), self.assertRaises(frappe.ValidationError):
			staff.set_roles(self.S.admin, ["Physician"])
		with set_user(self.S.admin), self.assertRaises(frappe.ValidationError):
			staff.deactivate(self.S.admin)
		self.assertTrue(frappe.db.get_value("User", self.S.admin, "enabled"))
		self.assertIn("Clinic Admin", frappe.get_roles(self.S.admin))

	def test_an_admin_cant_deactivate_themselves(self):
		second = self.make_member(roles=("Clinic Admin",))
		with set_user(second), self.assertRaises(frappe.ValidationError):
			staff.deactivate(second)
		self.assertTrue(frappe.db.get_value("User", second, "enabled"))

	def test_deactivation_disables_the_user_and_ends_their_sessions(self):
		user = self.make_member()
		add_session(user)
		with in_a_request(), set_user(self.S.admin):
			staff.deactivate(user)
		self.assertFalse(frappe.db.get_value("User", user, "enabled"))
		self.assertEqual(frappe.db.count("Sessions", {"user": user}), 0)
		tenancy.clear_membership_cache()
		self.assertEqual(tenancy.user_clinics(user), {self.S.company})  # still the clinic's former staff
		with set_user(self.S.admin):
			staff.deactivate(user)  # again: nothing to do
		self.assertEqual(self.audit_reasons().count(f"Deactivated {user}"), 1)

	def test_a_deactivation_that_fails_part_way_leaves_nothing_behind(self):
		"""Frappe's clear_sessions commits once per session it deletes (delete_session), so a failure
		after it would keep the account disabled and signed out with the rest rolled back. Sessions
		end inside the deactivation's transaction instead (sessions.end_sessions; review after #23),
		before the save: in a request, User's validate signs a disabled user out through
		clear_sessions, which then finds none."""
		user = self.make_member()
		add_session(user)
		commits = []
		frappe.db.savepoint("before_deactivate")
		with (
			patch.object(frappe.db, "commit", side_effect=lambda *a, **k: commits.append(k)),
			patch.object(staff, "_audit", side_effect=RuntimeError("a step after the sessions fails")),
			in_a_request(),
			set_user(self.S.admin),
			self.assertRaises(RuntimeError),
		):
			staff.deactivate(user)
		self.assertEqual(commits, [])  # nothing of it was made permanent
		frappe.db.rollback(save_point="before_deactivate")
		self.assertTrue(frappe.db.get_value("User", user, "enabled"))
		self.assertEqual(frappe.db.count("Sessions", {"user": user}), 1)

	def test_a_disabled_member_is_refused_on_every_request(self):
		user = self.make_member()
		frappe.db.set_value("User", user, "enabled", 0)
		with on_host(self.S.company), set_user(user), self.assertRaises(frappe.AuthenticationError):
			staff.check_request()
		with on_host(self.S.company), set_user(self.S.member):
			staff.check_request()  # an enabled member: nothing


class TestInvitesOfFormerAdmins(StaffCase):
	"""An invite works only while its sender is still an active Clinic Admin of that clinic, so a
	deactivated or demoted admin can't come back through an invite they sent (review R1)."""

	def second_admin_invites(self, roles=("Clinic Admin",)):
		second = self.make_member(roles=("Clinic Admin",))
		email = new_email()
		name = self.invite(email, roles=roles, admin=second)["name"]
		return second, email, name, self.box.token_for(email)

	def test_deactivating_an_admin_revokes_their_pending_invites(self):
		second, email, name, token = self.second_admin_invites()
		other = self.invite()["name"]  # sent by the remaining admin: untouched
		with set_user(self.S.admin):
			staff.deactivate(second)
		self.assertEqual(frappe.db.get_value(INVITE, name, ["status", "token_hash"]), ("Revoked", None))
		self.assertEqual(frappe.db.get_value(INVITE, other, "status"), "Pending")
		self.assertIn(
			f"Invite to {masked(email)} revoked: its sender {second} was deactivated", self.audit_reasons()
		)
		self.assert_refused_link(token)
		self.assertFalse(frappe.db.exists("User", email))

	def test_removing_clinic_admin_revokes_their_pending_invites(self):
		second, email, name, token = self.second_admin_invites()
		with set_user(self.S.admin):
			staff.set_roles(second, ["Physician"])
		self.assertEqual(frappe.db.get_value(INVITE, name, "status"), "Revoked")
		self.assertIn(
			f"Invite to {masked(email)} revoked: its sender {second} is no longer a Clinic Admin",
			self.audit_reasons(),
		)
		self.assert_refused_link(token)

	def test_a_role_change_that_keeps_clinic_admin_keeps_the_invites(self):
		second, email, name, token = self.second_admin_invites()
		with set_user(self.S.admin):
			staff.set_roles(second, ["Clinic Admin", "Physician"])
		self.assertEqual(frappe.db.get_value(INVITE, name, "status"), "Pending")
		self.accept(token)
		self.assertTrue(frappe.db.exists("User", email))

	def test_an_invite_whose_sender_lost_access_another_way_is_refused(self):
		"""Disabled or demoted outside this module (Desk, a Platform Admin): checked at acceptance."""
		for change in ("disabled", "demoted"):
			with self.subTest(change=change):
				second, email, name, token = self.second_admin_invites(roles=("Physician",))
				if change == "disabled":
					frappe.db.set_value("User", second, "enabled", 0)
				else:
					frappe.get_doc("User", second).remove_roles("Clinic Admin")
				self.assert_refused_link(token)
				self.assertEqual(frappe.db.get_value(INVITE, name, "status"), "Pending")  # token kept
				self.assertFalse(frappe.db.exists("User", email))


class TestEmailInput(StaffCase):
	def test_lists_and_trailing_text_are_refused(self):
		"""Frappe's validate_email_address accepts a comma-separated list and checks only the start of
		each address (review S1)."""
		for email in (
			f"{new_email()}, {self.T.member}",
			f"{new_email()};{self.T.member}",
			f"{new_email()} {self.T.member}",
			"someone@invited.example>junk",
			"someone@invited.example junk",
		):
			with self.subTest(email=email), self.assertRaises(frappe.ValidationError):
				self.invite(email)
		self.assertEqual(self.box.sent, [])
		self.assertFalse(frappe.db.exists(INVITE, {"email": ["like", "%,%"]}))


class TestNameInput(StaffCase):
	def test_a_refused_name_says_which_field_and_what_a_name_may_hold(self):
		for kwargs, field in (
			({"first_name": "Ina2"}, "the first name"),
			({"last_name": "Vite<b>"}, "the last name"),
			({"first_name": "A" * 81}, "the first name"),
		):
			with self.subTest(kwargs=kwargs), self.assertRaises(frappe.ValidationError) as caught:
				self.invite(**kwargs)
			self.assertIn(f"Check {field}: use letters only", str(caught.exception))
			self.assertIn("up to 80 characters", str(caught.exception))
		with self.assertRaises(frappe.ValidationError) as caught:
			self.invite(first_name=" ")
		self.assertEqual(str(caught.exception), "Enter the first name.")
		self.assertEqual(self.box.sent, [])
		frappe.clear_messages()


class TestDeactivationLeftovers(StaffCase):
	"""What deactivation must also end besides sessions (review S2)."""

	def test_deactivation_clears_the_reset_key(self):
		user = self.make_member()
		frappe.get_doc("User", user)._reset_password()
		self.assertTrue(frappe.db.get_value("User", user, "reset_password_key"))
		with set_user(self.S.admin):
			staff.deactivate(user)
		self.assertFalse(frappe.db.get_value("User", user, "reset_password_key"))

	def test_jobs_of_a_disabled_member_are_refused(self):
		self.assertIn("clinic_network.staff.check_job", frappe.get_hooks("before_job"))
		user = self.make_member()
		with set_user(user):
			staff.check_job(method="frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs")
		frappe.db.set_value("User", user, "enabled", 0)
		with set_user(user), self.assertRaises(frappe.AuthenticationError):
			staff.check_job(method="frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs")
		with set_user(user):
			staff.check_job(method="clinic_network.audit.write_entries")  # their last reads are still audited
		with set_user("Administrator"):
			staff.check_job(method="frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs")

	def test_a_refused_job_is_audited_for_the_members_clinic(self):
		"""Frappe calls before_job outside execute_job's try: no Error Log row, so the clinic's own
		audit trail is the only record that a former member's job was stopped (re-check S4)."""
		user = self.make_member()
		frappe.db.set_value("User", user, "enabled", 0)
		method = "frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs"
		with set_user(user), self.assertRaises(frappe.AuthenticationError):
			staff.check_job(method=method, kwargs={"doctype": "Patient", "data": "secret-argument"})
		rows = frappe.get_all(
			"Clinic Audit Log",
			filters={"action": staff.AUDIT_ACTION, "reference_doctype": "User", "reference_name": user},
			fields=["company", "user", "reason"],
		)
		self.assertEqual(len(rows), 1, rows)
		self.assertEqual((rows[0].company, rows[0].user), (self.S.company, user))
		self.assertIn(method, rows[0].reason)
		self.assertNotIn("secret-argument", rows[0].reason)  # the method name only, never its arguments


class TestConcurrentAdminChanges(StaffCase):
	def test_the_last_admin_check_runs_under_the_clinic_account_lock(self):
		"""Two admins deactivating each other at once: the second waits for the first (review S3)."""
		calls = []
		lock, keep = staff._lock_clinic, staff._keep_an_admin
		second = self.make_member(roles=("Clinic Admin",))
		third = self.make_member(roles=("Clinic Admin",))
		with (
			patch.object(staff, "_lock_clinic", side_effect=lambda c: (calls.append("lock"), lock(c))[1]),
			patch.object(
				staff, "_keep_an_admin", side_effect=lambda c, u: (calls.append("check"), keep(c, u))[1]
			),
			set_user(self.S.admin),
		):
			staff.deactivate(second)
			staff.set_roles(third, ["Physician"])
		self.assertEqual(calls, ["lock", "check", "lock", "check"])

	def test_accept_takes_the_clinic_lock_before_the_invite_row(self):
		"""deactivate and set_roles lock the clinic first; accept does too, so the three never wait on
		each other in a cycle (accept: invite row, then the admins' User rows; deactivate: the admin's
		User row, then their invites) and MariaDB never rolls one back as a deadlock (re-check S5)."""
		calls = []
		lock_clinic, lock_invite = staff._lock_clinic, staff._lock_invite
		email = new_email()
		self.invite(email)
		token = self.box.token_for(email)
		with (
			patch.object(
				staff, "_lock_clinic", side_effect=lambda c: (calls.append("clinic"), lock_clinic(c))[1]
			),
			patch.object(
				staff, "_lock_invite", side_effect=lambda n: (calls.append("invite"), lock_invite(n))[1]
			),
		):
			self.accept(token)
		self.assertEqual(calls, ["clinic", "invite"])
		self.assertTrue(frappe.db.exists("User", email))


class TestRoleProfiles(StaffCase):
	def test_members_with_a_role_profile_are_refused(self):
		"""Frappe resets a role-profile user's roles on save, so a change would be undone silently."""
		profile = "Synthetic Staff Profile"
		if not frappe.db.exists("Role Profile", profile):
			frappe.get_doc(
				{"doctype": "Role Profile", "role_profile": profile, "roles": [{"role": "Physician"}]}
			).insert()
		user = self.make_member()
		doc = frappe.get_doc("User", user)
		doc.append("role_profiles", {"role_profile": profile})
		doc.save()
		before = len(self.audit_reasons())
		with set_user(self.S.admin), self.assertRaises(frappe.ValidationError):
			staff.set_roles(user, ["Nursing User"])
		self.assertEqual(len(self.audit_reasons()), before)
		self.assertNotIn("Nursing User", frappe.get_roles(user))


class TestMemberAccounts(StaffCase):
	"""A member's own User document can't be shared, and only the member or an unrestricted user can
	re-enable it or set its password (review #17, important finding 1)."""

	def test_a_members_account_cant_be_shared(self):
		member, colleague = self.make_member(), self.make_member()
		with set_user(member):
			for kwargs in ({"user": colleague, "write": 1}, {"everyone": 1, "read": 1}):
				with self.subTest(**kwargs), self.assertRaises(frappe.PermissionError):
					frappe.share.add("User", member, **kwargs)
		self.assertEqual(
			frappe.get_all("DocShare", filters={"share_doctype": "User", "share_name": member}, pluck="user"),
			[member],  # the self-share Frappe makes on every save
		)
		frappe.get_doc("User", member).save()  # the self-share still works

	def test_the_patch_removes_shares_made_before_the_guard(self):
		from clinic_network.patches.v2_0 import remove_clinic_member_user_shares

		member, colleague = self.make_member(), self.make_member()
		frappe.share.add("User", member, colleague, write=1)  # Administrator: as before this deploy
		frappe.share.add("User", member, everyone=1)
		outsider = make_user(new_email("outsider"), ["Website Manager"])  # in no clinic
		frappe.share.add("User", outsider, colleague)
		remove_clinic_member_user_shares.execute()
		self.assertEqual(
			frappe.get_all("DocShare", filters={"share_doctype": "User", "share_name": member}, pluck="user"),
			[member],
		)
		self.assertIn(
			colleague,
			frappe.get_all(
				"DocShare", filters={"share_doctype": "User", "share_name": outsider}, pluck="user"
			),
		)  # not a clinic member's account: left alone
		self.assertIn(
			"clinic_network.patches.v2_0.remove_clinic_member_user_shares",
			frappe.get_file_items(frappe.get_app_path("clinic_network", "patches.txt")),
		)

	def test_deactivation_removes_shares_and_api_keys(self):
		from frappe.core.doctype.user.user import generate_keys
		from frappe.utils.password import get_decrypted_password

		member, colleague = self.make_member(), self.make_member()
		frappe.share.add("User", member, colleague, write=1)  # made before this guard, say
		generate_keys(member)
		with set_user(self.S.admin):
			staff.deactivate(member)
		self.assertEqual(
			frappe.get_all("DocShare", filters={"share_doctype": "User", "share_name": member}, pluck="user"),
			[member],
		)
		self.assertFalse(frappe.db.get_value("User", member, "api_key"))
		self.assertFalse(get_decrypted_password("User", member, "api_secret", raise_exception=False))

	def test_only_the_member_or_an_unrestricted_user_reenables_or_sets_a_password(self):
		import frappe.client
		from frappe.core.doctype.user.user import change_password

		member, colleague = self.make_member(), self.make_member()
		frappe.share.add("User", member, colleague, write=1)  # a share from before the guard
		with set_user(colleague), self.assertRaises(frappe.PermissionError):
			change_password(member, "Another-Synthetic-Pass-9!")  # while the member is active
		with set_user(member):
			change_password(member, "Own-Synthetic-Pass-9!")  # their own: fine
		frappe.db.set_value("User", member, "enabled", 0)  # deactivated outside staff.py, keeping the share
		frappe.share.add("User", member, colleague, write=1)
		with set_user(colleague):
			with self.assertRaises(frappe.PermissionError):
				frappe.client.set_value("User", member, "enabled", 1)
			with self.assertRaises(frappe.PermissionError):
				change_password(member, "Another-Synthetic-Pass-9!")
		self.assertFalse(frappe.db.get_value("User", member, "enabled"))
		with set_user(self.S.admin), self.assertRaises(frappe.PermissionError):
			frappe.client.set_value("User", member, "enabled", 1)
		frappe.client.set_value("User", member, "enabled", 1)  # Administrator: unrestricted
		self.assertTrue(frappe.db.get_value("User", member, "enabled"))


class TestPrimaryContact(StaffCase):
	"""The Clinic Account's primary contact keeps billing control: it can't be demoted or deactivated
	through these endpoints, and is told of every admin change (review #17, medium finding 2)."""

	def setUp(self):
		super().setUp()
		self.contact = self.make_member(roles=("Clinic Admin",))
		frappe.db.set_value("Clinic Account", {"company": self.S.company}, "primary_contact", self.contact)

	def alerts(self) -> list[str]:
		return frappe.get_all("Notification Log", filters={"for_user": self.contact}, pluck="subject")

	def test_the_primary_contact_cant_be_demoted_or_deactivated(self):
		with set_user(self.S.admin):
			with self.assertRaises(frappe.ValidationError):
				staff.deactivate(self.contact)
			with self.assertRaises(frappe.ValidationError):
				staff.set_roles(self.contact, ["Physician"])
			staff.set_roles(self.contact, ["Clinic Admin", "Physician"])  # keeping Clinic Admin: fine
		self.assertTrue(frappe.db.get_value("User", self.contact, "enabled"))
		self.assertIn("Clinic Admin", frappe.get_roles(self.contact))

	def test_alerts_dont_go_through_another_features_private_helper(self):
		# (the domains helper is `notify_users` since specs/003's second review; staff still has its own)
		with patch("clinic_network.domains.notify_users", side_effect=AssertionError("private helper")):
			self.invite(roles=("Clinic Admin",))
		self.assertEqual(len(self.alerts()), 1)

	def test_the_primary_contact_is_told_of_admin_changes(self):
		member = self.make_member()
		other_admin = self.make_member(roles=("Clinic Admin",))
		email = new_email()
		before = len(self.alerts())
		self.invite(email, roles=("Clinic Admin",))
		with set_user(self.S.admin):
			staff.set_roles(member, ["Clinic Admin"])
			staff.deactivate(other_admin)
		self.accept(self.box.token_for(email))
		self.assertEqual(len(self.alerts()) - before, 4)
		self.invite(roles=("Physician",))  # not an admin change
		self.assertEqual(len(self.alerts()) - before, 4)


class TestPlatformRolesAreNotStaff(StaffCase):
	def test_holders_of_platform_roles_are_neither_members_nor_admins(self):
		odd = self.make_member(roles=("Clinic Admin",))
		give_role_past_guards(odd, "Platform Admin")  # the User guards refuse it (specs/029)
		with set_user(self.S.admin):
			with self.assertRaises(frappe.DoesNotExistError):
				staff.set_roles(odd, ["Physician"])
			with self.assertRaises(frappe.ValidationError):
				staff.set_roles(self.S.admin, ["Physician"])  # odd doesn't count as a remaining admin


class TestPlatformSupportAccounts(StaffCase):
	"""A Platform Support account (specs/008) is never staff, never an admin, never invitable, and
	its role is never assignable; a live grant (simulated here at support_access.granted_clinic, the
	one place tenancy asks) doesn't let it manage staff."""

	def setUp(self):
		super().setUp()
		from clinic_network import support_access

		support_access.ensure_role()
		self.support = make_user(new_email("support"), [support_access.SUPPORT_ROLE])

	def test_its_role_is_never_assignable(self):
		with patch.object(staff, "_hooked_roles", return_value=["Platform Support"]), set_user(self.S.admin):
			self.assertNotIn("Platform Support", staff.assignable_roles())
			with self.assertRaises(frappe.ValidationError):
				staff.invite(new_email(), "Ina", ["Platform Support"])

	def test_it_isnt_invitable_or_staff(self):
		result = self.invite(self.support)
		self.assertFalse(frappe.db.get_value(INVITE, result["name"], "token_hash"))  # a notice, no link
		self.assertEqual(self.box.links_to(self.support), [])
		self.assertTrue(staff._platform_or_superuser(self.support))
		with set_user(self.S.admin), self.assertRaises(frappe.DoesNotExistError):
			staff.deactivate(self.support)

	def test_a_live_grant_doesnt_let_it_manage_staff(self):
		with (
			patch("clinic_network.support_access.granted_clinic", return_value=self.S.company),
			on_host(self.S.company),
			set_user(self.support),
		):
			self.assertEqual(tenancy.access(self.support), (tenancy.CLINIC, self.S.company))  # the grant
			for call in (
				lambda: staff.list_staff(),
				lambda: staff.invite(new_email(), "Ina", ["Physician"]),
				lambda: staff.deactivate(self.S.member),
			):
				with self.assertRaises(frappe.PermissionError):
					call()
			member = self.S.member
			with self.assertRaises(frappe.PermissionError):
				frappe.share.add("User", member, self.support, write=1)
		self.assertTrue(frappe.db.get_value("User", self.S.member, "enabled"))


class TestInviteEmails(StaffCase):
	def test_an_unusual_inviter_name_isnt_put_in_the_email(self):
		frappe.db.set_value(
			"User", self.S.admin, {"first_name": "Visit", "last_name": "https://evil.example now"}
		)
		email = new_email()
		self.invite(email)
		(mail,) = self.box.to(email)
		self.assertNotIn("evil.example", mail["message"])


class TestAudit(StaffCase):
	def test_each_change_is_audited_in_the_clinics_log(self):
		email = new_email()
		name = self.invite(email, roles=("Physician",))["name"]
		with set_user(self.S.admin):
			staff.resend_invite(name)
		self.accept(self.box.token_for(email))
		with set_user(self.S.admin):
			staff.set_roles(email, ["Nursing User"])
			staff.deactivate(email)
		revoked = self.invite()["name"]
		with set_user(self.S.admin):
			staff.revoke_invite(revoked)
		rows = frappe.get_all(
			AUDIT,
			filters={"action": "staff", "reference_name": ["in", [name, email]]},
			fields=["company", "user", "reference_doctype", "reference_name", "reason"],
			order_by="creation asc",
		)
		self.assertEqual(
			[(r.user, r.reference_doctype, r.reason) for r in rows],
			[
				(self.S.admin, INVITE, f"Invited {masked(email)} as Physician"),
				(self.S.admin, INVITE, f"Invite to {masked(email)} sent again as Physician"),
				("Guest", "User", f"Invitation accepted by {email} as Physician"),
				(self.S.admin, "User", f"Roles of {email}: Physician -> Nursing User"),
				(self.S.admin, "User", f"Deactivated {email}"),
			],
		)
		self.assertEqual({r.company for r in rows}, {self.S.company})
		self.assertTrue(
			frappe.db.exists(
				AUDIT, {"action": "staff", "reference_name": revoked, "reason": ["like", "%revoked"]}
			)
		)

	def test_an_existing_accounts_invite_is_audited_like_any_other(self):
		self.invite(self.T.member)
		self.assertIn(f"Invited {masked(self.T.member)} as Physician", self.audit_reasons())

	def test_audit_rows_dont_keep_an_invitees_address(self):
		"""The invite row is deleted 30 days after it expires; the append-only audit row stays."""
		email = new_email()
		name = self.invite(email)["name"]
		with set_user(self.S.admin):
			staff.revoke_invite(name)
		reasons = frappe.get_all(AUDIT, filters={"reference_name": name}, pluck="reason")
		self.assertEqual(len(reasons), 2)
		self.assertFalse([r for r in reasons if email in r])

	def test_refused_changes_leave_no_row(self):
		before = len(self.audit_reasons())
		user = self.make_member()
		with set_user(self.S.admin):
			for call in (
				lambda: staff.invite(new_email(), "Ina", ["System Manager"]),
				lambda: staff.set_roles(user, ["Platform Admin"]),
				lambda: staff.deactivate(self.T.member),
			):
				with self.assertRaises((frappe.ValidationError, frappe.DoesNotExistError)):
					call()
		self.assertEqual(len(self.audit_reasons()), before)


class TestLifecycle(StaffCase):
	def test_adding_access_needs_write_removing_it_doesnt(self):
		user = self.make_member()
		pending = self.invite()["name"]
		can = lambda company, capability: capability != "write"  # noqa: E731  (a Suspended clinic)
		# Saving a User queues Frappe's contact sync after commit, as the acting user; in tests it runs
		# inline. A Suspended clinic's admin may not write the member's Contact (suspension's rule),
		# so in production that job fails on its own and is logged, after the deactivation committed.
		sync = "frappe.core.doctype.user.user.create_contact"
		with patch("clinic_network.lifecycle.can", side_effect=can), patch(sync), set_user(self.S.admin):
			for name, call in {
				"invite": lambda: staff.invite(new_email(), "Ina", ["Physician"]),
				"resend_invite": lambda: staff.resend_invite(pending),
				"set_roles": lambda: staff.set_roles(user, ["Nursing User"]),
			}.items():
				with self.subTest(call=name), self.assertRaises(frappe.PermissionError):
					call()
			staff.revoke_invite(pending)
			staff.deactivate(user)
		self.assertEqual(frappe.db.get_value(INVITE, pending, "status"), "Revoked")
		self.assertFalse(frappe.db.get_value("User", user, "enabled"))


class TestDailyJob(StaffCase):
	def test_expired_invites_are_closed_then_deleted(self):
		expiring = self.invite()["name"]
		frappe.db.set_value(INVITE, expiring, "expires_on", add_to_date(now_datetime(), hours=-1))
		old = self.invite()["name"]
		with set_user(self.S.admin):
			staff.revoke_invite(old)
		frappe.db.set_value(INVITE, old, "modified", add_days(now_datetime(), -31), update_modified=False)
		accepted_email = new_email()
		self.invite(accepted_email)
		self.accept(self.box.token_for(accepted_email))
		accepted = frappe.db.get_value(INVITE, {"email": accepted_email}, "name")
		frappe.db.set_value(
			INVITE, accepted, "modified", add_days(now_datetime(), -31), update_modified=False
		)

		staff.expire_invites()
		self.assertEqual(frappe.db.get_value(INVITE, expiring, ["status", "token_hash"]), ("Expired", None))
		self.assertFalse(frappe.db.exists(INVITE, old))
		self.assertTrue(frappe.db.exists(INVITE, accepted))  # who invited whom stays


class TestStaffEndToEnd(EndToEndCase):
	"""Real requests through frappe.app with Host headers (SC-001, SC-003)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		provisioning.ensure_setup()
		configure()
		cls.S, cls.T = make_staff_clinic("S"), make_staff_clinic("T")
		update_password(cls.S.admin, PASSWORD)
		update_password(cls.S.member, PASSWORD)
		frappe.db.commit()

	def setUp(self):
		clear_limits()
		self.box = Mailbox()
		mail = patch.object(staff, "_send_mail", side_effect=self.box)
		mail.start()
		self.addCleanup(mail.stop)

	def sid(self, user, host) -> dict:
		response = self.login(user, host)
		self.assertEqual(response.status_code, 200, response.json)
		sid = next(
			c.split("=", 1)[1].split(";", 1)[0]
			for c in response.headers.getlist("Set-Cookie")
			if c.startswith("sid=") and not c.startswith("sid=Guest")
		)
		return {"Cookie": f"sid={sid}"}

	def test_an_invited_colleague_joins_and_signs_in_on_that_clinic_only(self):
		email = new_email()
		admin = self.sid(self.S.admin, self.S.host)
		payload = {"email": email, "first_name": "Ina", "roles": ["Nursing User"]}
		response = self.request("post", INVITE_PATH, self.S.host, headers=admin, json=payload)
		self.assertEqual(response.status_code, 200, response.json)
		((link_host, token),) = self.box.links_to(email)
		self.assertEqual(link_host, self.S.host)

		response = self.request("post", ACTIVATE_PATH, self.S.host, json={"token": token})
		self.assertEqual(response.status_code, 200, response.json)
		key = parse_qs(urlparse(response.json["message"]).query)["key"][0]
		response = self.request(
			"post", SET_PASSWORD, self.S.host, json={"new_password": PASSWORD, "key": key}
		)
		self.assertEqual(response.status_code, 200, response.json)

		self.assertEqual(self.login(email, self.S.host).status_code, 200)
		self.assertEqual(self.login(email, self.T.host).status_code, 401)
		self.assertEqual(self.login(email, PLATFORM_DOMAIN).status_code, 401)
		response = self.request("post", ACTIVATE_PATH, self.S.host, json={"token": token})
		self.assertEqual(response.status_code, 417)  # used

	def test_the_clinic_account_row_is_really_locked(self):
		"""The call-order test can't show the lock is held; a second connection can (review #17)."""
		lock = {"company": self.S.company}
		staff._lock_clinic(self.S.company)
		try:
			with self.secondary_connection():
				with self.assertRaises(Exception) as caught:  # NOWAIT on a row the first one holds
					frappe.db.get_value("Clinic Account", lock, "name", for_update=True, wait=False)
				self.assertIn("1205", str(caught.exception))  # lock wait timeout: the row is held
				frappe.db.rollback()
		finally:
			frappe.db.rollback()

	def test_staff_without_clinic_admin_cant_invite(self):
		member = self.sid(self.S.member, self.S.host)
		email = new_email()
		payload = {"email": email, "first_name": "Ina", "roles": ["Physician"]}
		response = self.request("post", INVITE_PATH, self.S.host, headers=member, json=payload)
		self.assertEqual(response.status_code, 403)
		self.assertEqual(self.box.sent, [])

	def test_deactivation_refuses_the_members_cookie_and_api_key_at_once(self):
		from frappe.core.doctype.user.user import generate_keys

		user = make_user(new_email("leaver"), ["Physician"])
		grant_clinic(user, self.S.company)
		update_password(user, PASSWORD)
		secret = generate_keys(user)["api_secret"]
		key = frappe.db.get_value("User", user, "api_key")
		frappe.db.commit()
		cookie = self.sid(user, self.S.host)
		token = {"Authorization": f"token {key}:{secret}"}
		for credential in (cookie, token):
			response = self.request("get", WHOAMI, self.S.host, headers=credential)
			self.assertEqual((response.status_code, response.json.get("message")), (200, user))

		admin = self.sid(self.S.admin, self.S.host)
		response = self.request("post", DEACTIVATE_PATH, self.S.host, headers=admin, json={"user": user})
		self.assertEqual(response.status_code, 200, response.json)

		for label, credential in (("cookie", cookie), ("api key", token)):
			with self.subTest(credential=label):
				response = self.request("get", WHOAMI, self.S.host, headers=credential)
				self.assertIn(response.status_code, (401, 403))
				self.assertNotEqual((response.json or {}).get("message"), user)
		self.assertEqual(self.login(user, self.S.host).status_code, 401)
