"""Clinic staff invites (spec 3.1, 3.2, 3.4, 4.2, 7; ADR-002 §3-4;
specs/011-staff-invites/contracts/staff.md).

A clinic admin invites staff to their own clinic, with roles from an allowlist. Nothing exists for
the invitee until they use the link, which is provisioning's activation link: the same page,
endpoint, token format and refusal text (`provisioning.activate` hands a token that matches no
signup to `accept`). The invite answers the same for every email, so it never tells a clinic
admin whether an address has an account somewhere on the platform. Every change writes a Clinic
Audit Log row in the change's own transaction.
"""

import hmac
import json
import secrets

import frappe
from frappe import _
from frappe.permissions import AUTOMATIC_ROLES
from frappe.utils import (
	EMAIL_MATCH_PATTERN,
	add_days,
	add_to_date,
	cint,
	escape_html,
	get_datetime,
	now_datetime,
	validate_email_address,
)

from clinic_network import (
	api,
	audit,
	domains,
	lifecycle,
	passwords,
	provisioning,
	sessions,
	support_access,
	tenancy,
)

INVITE = "Clinic Staff Invite"
PENDING, ACCEPTED, REVOKED, EXPIRED = "Pending", "Accepted", "Revoked", "Expired"
CLINIC_ADMIN = domains.CLINIC_ADMIN
AUDIT_ACTION = "staff"

# Roles a clinic admin may give (spec 4.2: Marley's and ERPNext's standard clinic roles, the
# clinic's own administration and audit roles). A clinical app adds its roles with the
# `clinic_staff_roles` hook. Every role is also checked against what it can do: see _assignable.
ASSIGNABLE_ROLES = (
	CLINIC_ADMIN,
	"Healthcare Administrator",
	"Physician",
	"Nursing User",
	"Laboratory User",
	"LabTest Approver",
	"Accounts User",
	"Clinic Auditor",
)
# A role with any DocPerm or Custom DocPerm on these could change accounts or permissions on the
# shared site: never assignable (card B4: never rights on the User DocType).
PROTECTED_DOCTYPES = (
	"User",
	"User Permission",
	"Role",
	"Role Profile",
	"Module Profile",
	"Has Role",
	"DocPerm",
	"Custom DocPerm",
	"Custom Role",
	"User Group",
	"User Type",
)
INVITES_PER_HOUR = 20  # per clinic
MAILS_PER_ADDRESS = 3  # invite emails (links or notices) per clinic and address per day
MAILS_PER_ADDRESS_SITE = 10  # per address per day, all clinics together
RETENTION_DAYS = 30  # expired and revoked invites are deleted after this (data minimisation)
# Jobs a member queued that still run once they are disabled: the audit rows of their last requests.
JOBS_AFTER_DEACTIVATION = frozenset(
	{"clinic_network.audit.write_entries", "clinic_network.audit.write_cross_clinic_log"}
)


# --- roles -----------------------------------------------------------------------------------------


def _hooked_roles() -> list[str]:
	return [r for r in frappe.get_hooks("clinic_staff_roles") or [] if isinstance(r, str)]


def _forbidden() -> frozenset[str]:
	return frozenset(AUTOMATIC_ROLES) | _PLATFORM_ACCOUNT_ROLES | tenancy.FLOW_ROLES | tenancy.SENDER_ROLES


def _managed() -> list[str]:
	"""Roles this module gives and takes away: the allowlist and the hook's, never a forbidden one."""
	return [r for r in dict.fromkeys([*ASSIGNABLE_ROLES, *_hooked_roles()]) if r not in _forbidden()]


def _with_account_rights(roles: list[str]) -> set[str]:
	if not roles:
		return set()
	filters = {"parent": ["in", PROTECTED_DOCTYPES], "role": ["in", roles]}
	return set(frappe.get_all("DocPerm", filters=filters, pluck="role")) | set(
		frappe.get_all("Custom DocPerm", filters=filters, pluck="role")
	)


def _assignable() -> list[str]:
	"""Managed roles that exist, are enabled and have no right on an account or permission DocType.
	Checked at each use, so a permission added to a role later makes it unassignable from then on."""
	managed = _managed()
	enabled = set(frappe.get_all("Role", filters={"name": ["in", managed], "disabled": 0}, pluck="name"))
	risky = _with_account_rights(sorted(enabled))
	return [r for r in managed if r in enabled and r not in risky]


def _clean_roles(roles) -> list[str]:
	if isinstance(roles, str):
		try:
			roles = json.loads(roles)
		except ValueError:
			roles = None
	if not isinstance(roles, list | tuple) or not all(isinstance(r, str) for r in roles):
		frappe.throw(_("Roles must be a list of role names."))
	roles = list(dict.fromkeys(roles))
	if not roles:
		frappe.throw(_("Choose at least one role."))
	allowed = set(_assignable())
	for role in roles:
		if role not in allowed:
			frappe.throw(_("This role can't be given to clinic staff: {0}").format(escape_html(role)))
	return roles


# --- who and what -----------------------------------------------------------------------------------


def _is_staff(user: str, company: str) -> bool:
	return bool(frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": company}))


# Roles of platform accounts: platform staff, superusers and support accounts (specs/008), which
# reach a clinic only through a grant and never become its staff.
_PLATFORM_ACCOUNT_ROLES = tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES | {support_access.SUPPORT_ROLE}


def _platform_or_superuser(user: str) -> bool:
	"""Holders of platform, superuser or support roles are never clinic staff here, whatever else
	they hold."""
	return bool(set(frappe.get_roles(user)) & _PLATFORM_ACCOUNT_ROLES)


def _clinic_admin() -> str:
	"""The clinic of the request, if the session user is its admin (staff of that clinic only)."""
	company = api.current_clinic()
	user = frappe.session.user
	if (
		not company
		or CLINIC_ADMIN not in frappe.get_roles(user)
		or tenancy.user_clinics(user) != {company}
		or not _is_staff(user, company)
		or _platform_or_superuser(user)
	):
		frappe.throw(_("Only the clinic's administrator can manage its staff."), frappe.PermissionError)
	return company


def _require_write(company: str) -> None:
	if not lifecycle.can(company, "write"):
		frappe.throw(_("The clinic can't change its staff in its current status."), frappe.PermissionError)


def _member(user, company: str):
	"""A staff member of the clinic (a Company User Permission, and no other clinic); "not found"
	for anyone else, including the clinic's portal clients and other clinics' staff."""
	if (
		not isinstance(user, str)
		or user in ("Administrator", "Guest")
		or not _is_staff(user, company)
		or tenancy.user_clinics(user) != {company}
		or _platform_or_superuser(user)
	):
		frappe.throw(_("Staff member not found."), frappe.DoesNotExistError)
	return frappe.get_doc("User", user)


def _own_invite(name, company: str):
	found = (
		frappe.db.get_value(INVITE, {"name": name, "company": company}, "name")
		if isinstance(name, str)
		else None
	)
	if not found:
		frappe.throw(_("Invite not found."), frappe.DoesNotExistError)
	return frappe.get_doc(INVITE, found, for_update=True)


def _active_admins(company: str) -> set[str]:
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user"
	)
	admins = frappe.get_all(
		"Has Role",
		filters={"role": CLINIC_ADMIN, "parenttype": "User", "parent": ["in", members or [""]]},
		pluck="parent",
	)
	if not admins:
		return set()
	# a locking read: the latest committed state, never an older snapshot of this transaction
	user = frappe.qb.DocType("User")
	query = frappe.qb.from_(user).select(user.name).where(user.name.isin(admins) & (user.enabled == 1))
	return {u for u in query.for_update().run(pluck=True) if not _platform_or_superuser(u)}


def _lock_clinic(company: str) -> None:
	"""Lock the clinic's account row: two admins changing each other at the same time (deactivating,
	removing Clinic Admin) are serialised, so the last-admin check can't pass for both."""
	frappe.db.get_value("Clinic Account", {"company": company}, "name", for_update=True)


def _lock_invite(name: str):
	return frappe.get_doc(INVITE, name, for_update=True)


def _revoke_sent_by(company: str, user: str, why: str) -> None:
	"""Revoke the pending invites `user` sent: they must not outlive the sender's admin rights.
	`set_value`, not `save`, for the same reason as revoke_invite."""
	for name, email in frappe.get_all(
		INVITE,
		filters={"company": company, "invited_by": user, "status": PENDING},
		fields=["name", "email"],
		as_list=True,
	):
		frappe.db.set_value(INVITE, name, {"status": REVOKED, "token_hash": None, "expires_on": None})
		_audit(company, INVITE, name, f"Invite to {_masked(email)} revoked: {why}")


def _primary_contact(company: str) -> str | None:
	return frappe.db.get_value("Clinic Account", {"company": company}, "primary_contact")


def _keep_primary_contact(company: str, user: str) -> None:
	"""The primary contact holds the clinic's billing (billing portal): only the platform moves it,
	so it can't be demoted or deactivated here, or another admin could take the clinic over."""
	if user == _primary_contact(company):
		frappe.throw(
			_("This is the clinic's primary contact. Ask the platform to change the primary contact first.")
		)


def _tell_primary_contact(company: str, subject: str) -> None:
	"""An in-app alert to the primary contact about a change of the clinic's administrators."""
	contact = _primary_contact(company)
	if not contact or contact == frappe.session.user or not frappe.db.get_value("User", contact, "enabled"):
		return
	alert = frappe.get_doc(
		{
			"doctype": "Notification Log",
			"for_user": contact,
			"type": "Alert",
			"document_type": "Company",
			"document_name": company,
			"subject": subject,
		}
	)
	# Reviewed: an in-app alert to the clinic's own primary contact, from a checked admin's change.
	alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _masked(email: str) -> str:
	"""How audit rows and alerts name an invitee: the append-only audit row outlives the invite."""
	local, _at, domain = (email or "").partition("@")
	return f"{local[:1]}***@{domain}"


def _inviter_name() -> str:
	"""The sender's name for platform-sent emails, only if it looks like a name: a clinic admin
	chooses it, and it must not carry a link or a message of their own."""
	name = (frappe.utils.get_fullname(frappe.session.user) or "").strip()
	if name and len(name) <= 80 and provisioning._PERSON_NAME.fullmatch(name):
		return escape_html(name)
	return _("A colleague")


def _keep_an_admin(company: str, user: str) -> None:
	if not _active_admins(company) - {user}:
		frappe.throw(_("The clinic must keep at least one active administrator."))


def _email(email) -> str:
	"""One whole address. Frappe's validate_email_address alone accepts a comma-separated list and
	checks only the start of each address."""
	email = email.strip().lower() if isinstance(email, str) else ""
	if (
		not email
		or any(c in email for c in ",; ")
		or not EMAIL_MATCH_PATTERN.fullmatch(email)
		or validate_email_address(email) != email
	):
		frappe.throw(_("Enter a valid email address."))
	return email


def _person_name(value, required: bool = False) -> str | None:
	value = value.strip() if isinstance(value, str) else ""
	if not value and not required:
		return None
	if not value or len(value) > 80 or not provisioning._PERSON_NAME.fullmatch(value):
		frappe.throw(_("Enter a valid name."))
	return value


def _has_account(email: str) -> bool:
	"""A User of that name or email: any clinic's staff or patient, a platform user, Administrator."""
	return bool(frappe.db.exists("User", email) or frappe.db.exists("User", {"email": email}))


def _invite_host(company: str) -> str:
	"""Provisioning's activation host: the clinic's verified platform subdomain, never its own
	domain (whoever controls that domain's DNS would receive the token). None: nothing is sent."""
	return provisioning._activation_host(company)


def _roles_of(doc) -> list[str]:
	return [r for r in (doc.roles or "").split("\n") if r]


def _row(doc) -> dict:
	return {
		"name": doc.name,
		"email": doc.email,
		"first_name": doc.first_name,
		"last_name": doc.last_name,
		"roles": _roles_of(doc),
		"status": doc.status,
		"expires_on": doc.expires_on,
		"invited_by": doc.invited_by,
	}


# --- clinic admin endpoints (the clinic comes from api.current_clinic(), never an argument) ------


@frappe.whitelist(methods=["GET"])
def assignable_roles() -> list[str]:
	_clinic_admin()
	return _assignable()


@frappe.whitelist(methods=["GET"])
def list_staff() -> dict:
	company = _clinic_admin()
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user"
	)
	users = frappe.get_all(
		"User",
		filters={"name": ["in", members or [""]]},
		fields=["name", "full_name", "enabled"],
		order_by="full_name asc",
	)
	held: dict[str, list[str]] = {}
	for row in frappe.get_all(
		"Has Role",
		filters={
			"parenttype": "User",
			"parent": ["in", members or [""]],
			"role": ["not in", AUTOMATIC_ROLES],
		},
		fields=["parent", "role"],
		order_by="role asc",
	):
		held.setdefault(row.parent, []).append(row.role)
	invites = frappe.get_all(
		INVITE,
		filters={"company": company},
		fields=["name", "email", "first_name", "last_name", "roles", "status", "expires_on", "invited_by"],
		order_by="creation desc",
	)
	return {
		"staff": [
			{"user": u.name, "full_name": u.full_name, "enabled": u.enabled, "roles": held.get(u.name, [])}
			for u in users
		],
		"invites": [{**i, "roles": _roles_of(i)} for i in invites],
	}


@frappe.whitelist(methods=["POST"])
def invite(email: str, first_name: str, roles: list[str] | str, last_name: str | None = None) -> dict:
	"""Invite `email` to the admin's clinic. The answer and the listed invite are the same whatever
	the email: an address that already has an account gets a notice instead of a link."""
	company = _clinic_admin()
	_require_write(company)
	email = _email(email)
	first_name, last_name = _person_name(first_name, required=True), _person_name(last_name)
	roles = _clean_roles(roles)
	host = _invite_host(company)
	_limit_invites(company)
	pending = frappe.db.get_value(INVITE, {"company": company, "email": email, "status": PENDING}, "name")
	doc = frappe.get_doc(INVITE, pending, for_update=True) if pending else frappe.new_doc(INVITE)
	doc.update(
		{
			"company": company,
			"email": email,
			"first_name": first_name,
			"last_name": last_name,
			"roles": "\n".join(roles),
		}
	)
	_send(doc, company, host)
	_audit(company, INVITE, doc.name, f"Invited {_masked(email)} as {', '.join(roles)}")
	if CLINIC_ADMIN in roles:
		_tell_primary_contact(
			company, _("{0} invited {1} as Clinic Admin").format(frappe.session.user, _masked(email))
		)
	return _row(doc)


@frappe.whitelist(methods=["POST"])
def resend_invite(invite: str) -> dict:
	"""A new link for a pending invite (and a new expiry); the old link stops working."""
	company = _clinic_admin()
	_require_write(company)
	doc = _own_invite(invite, company)
	if doc.status != PENDING:
		frappe.throw(_("Only a pending invite can be sent again."))
	roles = _clean_roles(_roles_of(doc))
	host = _invite_host(company)
	_limit_invites(company)
	_send(doc, company, host)
	_audit(company, INVITE, doc.name, f"Invite to {_masked(doc.email)} sent again as {', '.join(roles)}")
	return _row(doc)


@frappe.whitelist(methods=["POST"])
def revoke_invite(invite: str) -> None:
	"""Allowed whatever the clinic's status: it only removes access. `db_set`, not `save`: the
	suspension backstop refuses saving clinic records of a clinic that can't write."""
	company = _clinic_admin()
	doc = _own_invite(invite, company)
	if doc.status != PENDING:
		frappe.throw(_("Only a pending invite can be revoked."))
	doc.db_set({"status": REVOKED, "token_hash": None, "expires_on": None})
	_audit(company, INVITE, doc.name, f"Invite to {_masked(doc.email)} revoked")


@frappe.whitelist(methods=["POST"])
def set_roles(user: str, roles: list[str] | str) -> list[str]:
	"""Replace the member's managed roles with `roles`; roles outside the managed set they hold
	(given by a clinical app, say) are kept."""
	company = _clinic_admin()
	_require_write(company)
	roles = _clean_roles(roles)
	doc = _member(user, company)
	if doc.get("role_profiles") or doc.get("role_profile_name"):
		# Frappe resets a role-profile user's roles from the profile on save: the change would be undone
		frappe.throw(_("This member's roles come from a role profile and can't be changed here."))
	_lock_clinic(company)
	managed = set(_managed())
	old = [r.role for r in doc.roles if r.role in managed]
	demoted = CLINIC_ADMIN in old and CLINIC_ADMIN not in roles
	promoted = CLINIC_ADMIN in roles and CLINIC_ADMIN not in old
	if demoted:
		_keep_primary_contact(company, doc.name)
		_keep_an_admin(company, doc.name)
	if set(old) == set(roles):
		return roles
	kept = [r.role for r in doc.roles if r.role not in managed]
	doc.set("roles", [{"role": role} for role in kept + roles])
	# Reviewed: a clinic admin holds no right on User; this module checked the admin, the member
	# (staff of the admin's clinic only) and every role (allowlist and permission check).
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	_audit(company, "User", doc.name, f"Roles of {doc.name}: {', '.join(old)} -> {', '.join(roles)}")
	if demoted:
		_revoke_sent_by(company, doc.name, f"its sender {doc.name} is no longer a Clinic Admin")
	if demoted or promoted:
		change = _("removed Clinic Admin from {0}") if demoted else _("made {0} a Clinic Admin")
		_tell_primary_contact(company, f"{frappe.session.user} " + change.format(doc.name))
	return roles


@frappe.whitelist(methods=["POST"])
def deactivate(user: str) -> None:
	"""Disable the member and end every session at once. Allowed whatever the clinic's status. The
	User Permission stays: the account remains the clinic's former staff."""
	company = _clinic_admin()
	doc = _member(user, company)
	if doc.name == frappe.session.user:
		frappe.throw(_("You can't deactivate your own account."))
	if not doc.enabled:
		return
	_lock_clinic(company)
	_keep_primary_contact(company, doc.name)
	admin = CLINIC_ADMIN in {r.role for r in doc.roles}
	if admin:
		_keep_an_admin(company, doc.name)
	# before the save: in a request, User's validate signs a disabled user out through Frappe's
	# clear_sessions (check_enable_disable), which commits once per session; it then finds none
	_end_sessions(doc.name)
	doc.enabled = 0
	doc.reset_password_key = ""  # a reset link sent earlier can't set a password any more
	doc.api_key = None  # API keys: Frappe refuses a disabled user's, and these are gone anyway
	doc.api_secret = ""  # an empty Password field is removed from __Auth on save
	# Reviewed: as in set_roles.
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	_unshare_account(doc.name)
	_audit(company, "User", doc.name, f"Deactivated {doc.name}")
	_revoke_sent_by(company, doc.name, f"its sender {doc.name} was deactivated")
	if admin:
		_tell_primary_contact(
			company, _("{0} deactivated Clinic Admin {1}").format(frappe.session.user, doc.name)
		)


def _unshare_account(user: str) -> None:
	"""Remove every share of the member's User document but Frappe's self-share: a colleague holding
	one could otherwise write the account (validate_user_share refuses new ones)."""
	shares = frappe.get_all(
		"DocShare", filters={"share_doctype": "User", "share_name": user}, fields=["name", "user", "everyone"]
	)
	others = [s.name for s in shares if s.user != user or s.everyone]
	if others:
		# DocShare's own hooks would ask the deactivating admin for share rights on the User, which a
		# clinic admin doesn't hold; this module checked them.
		frappe.db.delete("DocShare", {"name": ["in", others]})


def _end_sessions(user: str) -> None:
	"""Inside the deactivation's transaction (sessions.end_sessions: not Frappe's clear_sessions, which
	commits after each session it deletes, so a later failure would roll back only part of the
	deactivation). Called before the User is saved, so Frappe's own sign-out on disable finds no
	session to delete. The cached sessions are dropped now and again after the commit; requests in
	between are refused by check_request."""
	sessions.end_sessions([user], reason="Deactivated by a clinic admin")


# --- accepting: provisioning's activation link --------------------------------------------------


def accept(token: str) -> str:
	"""`provisioning.activate` for a token that matches no signup (already rate-limited there):
	create the member and return Frappe's set-password page. Every refusal is provisioning's one
	answer and burns nothing."""
	found = (
		frappe.db.get_value(
			INVITE, {"token_hash": provisioning._hash(token), "status": PENDING}, ["name", "company"]
		)
		if isinstance(token, str) and token
		else None
	)
	if not found:
		provisioning._invalid_link()
	name, company = found
	# the clinic first, as deactivate and set_roles: one lock order, so no deadlock between them
	# (company is set only once, so it is the same under the lock)
	_lock_clinic(company)
	doc = _lock_invite(name)
	roles = _roles_of(doc)
	if (
		doc.status != PENDING
		# compared again under the row lock: a resend may have replaced the token since the lookup
		or not hmac.compare_digest(doc.token_hash or "", provisioning._hash(token))
		or not doc.expires_on
		or get_datetime(doc.expires_on) < now_datetime()
		or not provisioning._on_platform_subdomain(doc)  # the only address the link is sent to
		or not lifecycle.can(doc.company, "write")
		or _has_account(doc.email)  # one account per clinic: never adopt an existing user
		# a mailbox on a clinic domain that stopped verifying (specs/003): no set-password link, and
		# the same answer as any refusal, not the hold's own
		or passwords.held_domain(doc.email)
		or not roles
		or not set(roles) <= set(_assignable())
		# the sender is still an active Clinic Admin of the clinic: a deactivated or demoted admin
		# can't come back through an invite they sent (also when changed outside this module)
		or doc.invited_by not in _active_admins(doc.company)
	):
		provisioning._invalid_link()
	user = _create_member(doc, roles)
	doc.update({"status": ACCEPTED, "token_hash": None, "user": user.name, "accepted_on": now_datetime()})
	_save(doc)
	_audit(doc.company, "User", user.name, f"Invitation accepted by {doc.email} as {', '.join(roles)}")
	if CLINIC_ADMIN in roles:
		_tell_primary_contact(doc.company, _("{0} joined as Clinic Admin").format(user.name))
	return provisioning.set_password_page(user.name)


def _create_member(doc, roles: list[str]):
	# Reviewed: a guest holding a valid, unexpired token of this clinic, on its address; the roles
	# were checked again just now. The User Permission makes them a member of exactly this clinic
	# (tenancy.validate_user_permission refuses a second clinic).
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": doc.email,
			"first_name": doc.first_name,
			"last_name": doc.last_name,
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],  # never System Manager (ADR-002)
		}
	)
	user.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	permission = frappe.get_doc(
		{
			"doctype": "User Permission",
			"user": user.name,
			"allow": "Company",
			"for_value": doc.company,
			"apply_to_all_doctypes": 1,
			"is_default": 1,
		}
	)
	permission.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	frappe.defaults.set_user_default("Company", doc.company, user.name)
	tenancy.clear_membership_cache()
	return user


# --- requests of disabled members (auth_hooks) ----------------------------------------------------


def check_request():
	"""Refuse every authenticated request of a disabled clinic member, whatever the credential: a
	session resumed while the deactivation was committing would otherwise outlive it."""
	if not tenancy.in_request():
		return
	user = frappe.session.user
	if user in (None, "", "Guest", "Administrator") or not tenancy.user_clinics(user):
		return
	if not frappe.db.get_value("User", user, "enabled"):
		frappe.throw(_("This account is disabled."), frappe.AuthenticationError)


def check_job(method: str | None = None, **kwargs):
	"""before_job: refuse a job queued by a clinic member who has been disabled since (bulk update,
	data import, prepared report): Frappe runs it as them without checking `enabled`."""
	user = frappe.session.user
	if method in JOBS_AFTER_DEACTIVATION or user in (None, "", "Guest", "Administrator"):
		return
	clinics = tenancy.user_clinics(user)
	if clinics and not frappe.db.get_value("User", user, "enabled"):
		_audit_refused_job(sorted(clinics), user, method)
		frappe.throw(_("This account is disabled."), frappe.AuthenticationError)


def _audit_refused_job(clinics: list[str], user: str, method: str | None) -> None:
	"""Frappe calls before_job outside execute_job's try: a refusal writes no Error Log and nothing
	commits. Queue the row instead (audit.write_entries runs for disabled members too), so the clinic
	sees that a former member's job was stopped: the method's name only, never its arguments."""
	entries = [
		{
			"company": company,
			"user": user,
			"action": AUDIT_ACTION,
			"reference_doctype": "User",
			"reference_name": user,
			"reason": f"Background job {method} of a deactivated account refused",
			"timestamp": now_datetime(),
		}
		for company in clinics
	]
	frappe.enqueue(
		"clinic_network.audit.write_entries", queue="short", entries=entries, now=bool(frappe.flags.in_test)
	)


# --- members' own User documents --------------------------------------------------------------


def validate_user_share(doc, method=None):
	"""DocShare validate: a clinic member's User document is shared only with themselves (Frappe's
	self-share on every save). A share gives write on `enabled` and the password, which a colleague
	could use to undo a deactivation. Unrestricted users (Administrator, platform superusers) may."""
	if doc.share_doctype != "User" or not tenancy.clinic_companies():
		return
	if doc.user == doc.share_name and not doc.everyone:
		return
	involved = tenancy.user_clinics(doc.share_name) or (doc.user and tenancy.user_clinics(doc.user))
	if involved and tenancy.access()[0] != tenancy.ALL:
		frappe.throw(_("A clinic member's account can't be shared."), frappe.PermissionError)


def guard_member_account(doc, method=None):
	"""User before_validate: only the member themselves or an unrestricted user sets a clinic
	member's password, and only an unrestricted user re-enables a disabled member. Runs before
	Frappe's validate, which moves `new_password` aside."""
	if doc.is_new() or doc.name in ("Administrator", "Guest") or not tenancy.clinic_companies():
		return
	actor = frappe.session.user
	if tenancy.access(actor)[0] == tenancy.ALL or not tenancy.user_clinics(doc.name):
		return
	before = doc.get_doc_before_save()
	reenabled = bool(before) and not before.enabled and bool(doc.enabled)
	password = bool(doc.get("new_password")) and actor != doc.name
	if reenabled or password:
		frappe.throw(_("Only the account's owner or the platform can do this."), frappe.PermissionError)


# --- daily job ------------------------------------------------------------------------------------


def expire_invites() -> None:
	"""Close pending invites past their expiry; delete expired and revoked ones RETENTION_DAYS later
	(an invitee's name and email). Accepted invites stay: the record of who invited whom."""
	now = now_datetime()
	for name in frappe.get_all(INVITE, filters={"status": PENDING, "expires_on": ["<", now]}, pluck="name"):
		frappe.db.set_value(INVITE, name, {"status": EXPIRED, "token_hash": None})
	cutoff = add_days(now, -RETENTION_DAYS)
	for name in frappe.get_all(
		INVITE, filters={"status": ["in", (EXPIRED, REVOKED)], "modified": ["<", cutoff]}, pluck="name"
	):
		# force: the clinic's audit rows name the invite; they keep their text
		frappe.delete_doc(INVITE, name, force=True, delete_permanently=True)


# --- internals -------------------------------------------------------------------------------------


def _send(doc, company: str, host: str) -> None:
	"""Store a new token (none for an address that has an account), save, and email the link or the
	notice. The response and the stored invite look the same either way.

	An address on a held clinic domain (`passwords.held_domain`, specs/003) gets no token and no
	mail at all: the domain may have changed hands, and its mail with it. Everything else is as for
	any other address, the mail counters included, so the clinic admin can't tell it apart (not
	even past the cap, where the expiry stays as it was)."""
	days = cint(domains.settings().activation_days) or 7
	held = bool(passwords.held_domain(doc.email))
	sending = _mail_allowed(company, doc.email)  # first: nothing sent, nothing changes the link
	token = None
	if sending or doc.is_new():
		# 256 bits
		token = None if (held or _has_account(doc.email) or not sending) else secrets.token_urlsafe(32)
		doc.update(
			{
				"token_hash": provisioning._hash(token) if token else None,
				"expires_on": add_to_date(now_datetime(), days=days),
			}
		)
	elif held:
		doc.token_hash = None  # a link sent before the hold: accept refuses it, and it stays refused
	doc.update({"status": PENDING, "invited_by": frappe.session.user})
	_save(doc)
	if not sending or held:
		return
	clinic = frappe.db.get_value("Clinic Account", {"company": company}, "clinic_name") or company
	inviter = _inviter_name()
	if token:
		link = f"{provisioning._scheme()}://{host}/clinic-activate?token={token}"
		message = _(
			"{0} invited you to join {1} at {2}. Set your password to sign in: {3}<br><br>The link can be"
			" used once, within {4} days. If you didn't expect this, ignore this email."
		).format(
			inviter,
			escape_html(clinic),
			f"{provisioning._scheme()}://{host}",
			f'<a href="{link}">{link}</a>',
			days,
		)
	else:
		message = _(
			"{0} at {1} invited this email address to join their clinic, but it already has an account on"
			" this platform. Each clinic needs its own account: to join, ask them to invite another"
			" address. If you didn't expect this, ignore this email."
		).format(inviter, escape_html(clinic))
	_send_mail(doc.email, _("Invitation to join {0}").format(clinic), message)


def _save(doc) -> None:
	# Reviewed: Clinic Staff Invite has no DocPerm for clinic roles; only this module changes it, for
	# a clinic admin it checked or a guest whose token matched.
	if doc.is_new():
		doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	else:
		doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _audit(company: str, doctype: str, name: str, reason: str) -> None:
	"""One Clinic Audit Log row, written in the change's transaction: it commits or rolls back with it."""
	audit.write_entries(
		[
			{
				"company": company,
				"user": frappe.session.user,
				"ip": getattr(frappe.local, "request_ip", None),
				"action": AUDIT_ACTION,
				"reference_doctype": doctype,
				"reference_name": name,
				"reason": reason,
				"timestamp": now_datetime(),
			}
		]
	)


def _limit_invites(company: str) -> None:
	key = _counter_key(f"staff_invites:{provisioning._hash(company)}")
	if not _count([(key, INVITES_PER_HOUR)], 60 * 60):
		frappe.throw(_("Too many invitations. Please try again later."), frappe.RateLimitExceededError)


def _mail_allowed(company: str, email: str) -> bool:
	"""MAILS_PER_ADDRESS per clinic and address (another clinic can't use up this clinic's), and
	MAILS_PER_ADDRESS_SITE per address across clinics, per day. A refused send uses up neither."""
	counters = [
		(_counter_key(f"staff_mail:{provisioning._hash(company + chr(10) + email)}"), MAILS_PER_ADDRESS),
		(_counter_key(f"staff_mail_site:{provisioning._hash(email)}"), MAILS_PER_ADDRESS_SITE),
	]
	return _count(counters, 24 * 60 * 60)


# Counts one more on every counter, or on none if that would take any past its limit, and leaves an
# expiry on each. One script, so Redis runs it whole: two requests can't both take a last place, and a
# counter can't expire between two commands and come back without an expiry (it would then never
# reset). Any Redis version (no EXPIRE NX).
_COUNT_SCRIPT = """
local over = false
for i, key in ipairs(KEYS) do
	if redis.call('INCR', key) > tonumber(ARGV[i + 1]) then over = true end
end
for _, key in ipairs(KEYS) do
	if over then redis.call('DECR', key) end
	if redis.call('TTL', key) < 0 then redis.call('EXPIRE', key, ARGV[1]) end
end
return over and 0 or 1
"""


def _count(counters: list[tuple[str, int]], seconds: int) -> bool:
	"""True if each counter (key from _counter_key, limit) took one more within its limit."""
	keys = [key for key, _limit in counters]
	limits = [limit for _key, limit in counters]
	return bool(frappe.cache.eval(_COUNT_SCRIPT, len(keys), *keys, seconds, *limits))


def _counter_key(name: str) -> str:
	return frappe.cache.make_key(f"clinic_network:{name}")


def _send_mail(recipient: str, subject: str, message: str) -> None:
	# Email Queue: sent only if the transaction commits.
	frappe.sendmail(recipients=[recipient], subject=subject, message=message)
