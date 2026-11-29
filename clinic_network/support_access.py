"""Support access grants: temporary, clinic-approved, logged access for platform support staff
(spec 3.5, 5.1, 7). Contract: specs/008-support-access/contracts/support-access.md.

Platform staff hold no clinic access. A Support Access Grant, requested by the platform and
approved by an admin of the clinic, lets one dedicated support account act on one clinic's platform
subdomain until it expires or is revoked. `tenancy.access()` asks `granted_clinic()` on each of that
user's own requests, so under a grant they are held by every clinic-member rule (isolation, argument
guard, lifecycle). A grant is read-only: no create, change or delete, no print, export or email.
Every request under a grant, and every step of the grant, is written to the clinic's Clinic Audit
Log, which the clinic's admin reads with `grant_activity()`.
"""

import hashlib
import hmac
import json
import re

import frappe
from frappe import _
from frappe.permissions import ALL_USER_ROLE, GUEST_ROLE, SYSTEM_USER_ROLE
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, cint, get_datetime, now_datetime
from werkzeug.exceptions import HTTPException

from clinic_network import api, crypto, domains, lifecycle, passwords, scope, tenancy

GRANT = "Support Access Grant"
AUDIT_LOG = "Clinic Audit Log"
CLINIC_ADMIN = domains.CLINIC_ADMIN
# The role that marks a dedicated support account. Not a platform role: outside a grant its holder
# has no access at all (access class `nobody`).
SUPPORT_ROLE = "Platform Support"
# The only roles a support account may hold besides the support role (an allow-list): the clinic's
# working roles. Anything else (platform, superuser, Clinic Admin, Clinic Auditor, Website Manager,
# Script Manager, ...) makes the account ineligible. The roles are recorded on the grant when it is
# requested, shown to the approving admin and signed; a role gained since ends the grant.
SUPPORT_CLINIC_ROLES = frozenset({"Physician", "Nursing User", "Healthcare Administrator", "Sales User"})
AUTOMATIC_ROLES = frozenset({GUEST_ROLE, ALL_USER_ROLE, SYSTEM_USER_ROLE})
REQUESTER_ROLES = frozenset({"Platform Admin", "System Manager"})
MAX_HOURS = 72
REQUESTS_PER_HOUR = 20
ACTIVITY_PAGE = 500
MAX_LOGGED_RECORDS = 50  # records named in one audit row (each is looked up)
PENDING, APPROVED, DENIED, REVOKED, EXPIRED = "Pending", "Approved", "Denied", "Revoked", "Expired"
CACHE = "clinic_support_grants"
SIGNATURE_LABEL = "support-access-grant:v2"
# Audit reasons. A request row starts with REQUEST_ROW; a grant's steps with the others.
REQUEST_ROW = "Support access: "
ENDED_ROW = "Support access ended: "
LIST_FIELDS = [
	"name",
	"platform_user",
	"reason",
	"status",
	"requested_by",
	"requested_on",
	"expires_on",
	"approved_by",
	"approved_on",
	"ended_by",
	"ended_on",
	"roles",
]
ACTIVITY_FIELDS = ["timestamp", "user", "ip", "reason", "patient"]
# Read-only grants (decided by the user, 2026-11-29). The permission types a grant leaves; every
# other one (write, create, delete, submit, cancel, amend, share, email, print, export, import) is
# refused by `has_permission`.
READ_RIGHTS = frozenset({"read", "select", "report"})
# Frappe lets whoever may read a record print it, and exports check only the role table, so print
# and export are refused by route: the print pages, and any method whose name says so.
NO_FILE_PAGES = frozenset({"printview", "printpreview"})
NO_FILE_METHODS = re.compile(r"print|pdf|export|download|zip", re.IGNORECASE)
# Dispatchers that run a document method named in the request: the method's name is checked too.
DOC_METHOD_DISPATCHERS = frozenset(
	{"run_doc_method", "frappe.handler.run_doc_method", "runserverobj", "frappe.handler.runserverobj"}
)
# The only requests under a grant that write: signing in and out (the session) and the support
# user ending their own grant. Every other request runs in a read-only database transaction.
MAY_WRITE = frozenset(
	{
		"login",
		"logout",
		"web_logout",
		"frappe.handler.logout",
		"frappe.handler.web_logout",
		f"{__name__}.revoke",
	}
)
_SIGNED = [
	"name",
	"company",
	"platform_user",
	"approved_by",
	"approved_on",
	"expires_on",
	"ended_on",
	"roles",
	"signature",
]


def ensure_role():
	"""after_install / after_migrate: the support role exists (no DocType permissions of its own),
	and its holders sign in with a second factor whenever the site has two-factor sign-in on."""
	if not frappe.db.exists("Role", SUPPORT_ROLE):
		role = {"doctype": "Role", "role_name": SUPPORT_ROLE, "desk_access": 1, "two_factor_auth": 1}
		frappe.get_doc(role).insert()
	elif not frappe.db.get_value("Role", SUPPORT_ROLE, "two_factor_auth"):
		frappe.db.set_value("Role", SUPPORT_ROLE, "two_factor_auth", 1)


# --- who may hold, approve and request -----------------------------------------------------------


def _enabled(user: str | None) -> bool:
	if not user or user in ("Administrator", "Guest"):
		return False
	return bool(frappe.db.get_value("User", user, "enabled"))


def support_roles(user: str) -> list[str]:
	"""The roles a grant gives `user` in the clinic: their own, less the support role and Frappe's
	automatic ones. Sorted: recorded on the grant and signed."""
	return sorted(set(frappe.get_roles(user)) - AUTOMATIC_ROLES - {SUPPORT_ROLE})


def eligible_support_user(user: str | None) -> bool:
	"""A dedicated support account: enabled System User, holds the support role and otherwise only
	roles from SUPPORT_CLINIC_ROLES, belongs to no clinic."""
	if not _enabled(user) or frappe.db.get_value("User", user, "user_type") != "System User":
		return False
	if SUPPORT_ROLE not in frappe.get_roles(user) or not set(support_roles(user)) <= SUPPORT_CLINIC_ROLES:
		return False
	return not tenancy.user_clinics(user)


def _roles_of(grant) -> set[str]:
	return {role for role in (grant.roles or "").split("\n") if role}


def is_clinic_admin(user: str | None, company: str) -> bool:
	"""A staff member of `company` only (Company User Permission), holding Clinic Admin."""
	if not _enabled(user) or tenancy.user_clinics(user) != {company}:
		return False
	staff = frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": company})
	return bool(staff) and CLINIC_ADMIN in frappe.get_roles(user)


def _clinic_admin() -> str:
	"""The clinic of the request's address, when the session user is its admin (never an argument)."""
	clinic, user = api.current_clinic(), frappe.session.user
	if not clinic or not is_clinic_admin(user, clinic):
		frappe.throw(_("Only the clinic's admin can do this."), frappe.PermissionError)
	return clinic


# --- signature -----------------------------------------------------------------------------------


def _ts(value) -> str:
	return get_datetime(value).strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _sign(grant) -> str:
	payload = json.dumps(
		{
			"name": grant.name,
			"company": grant.company,
			"platform_user": grant.platform_user,
			"approved_by": grant.approved_by or "",
			"approved_on": _ts(grant.approved_on),
			"expires_on": _ts(grant.expires_on),
			"roles": sorted(_roles_of(grant)),
		},
		sort_keys=True,
		separators=(",", ":"),
	)
	key = crypto.derived_key(SIGNATURE_LABEL)
	return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def _signature_ok(grant) -> bool:
	return bool(grant.signature) and hmac.compare_digest(grant.signature, _sign(grant))


# --- the check tenancy makes on each request -------------------------------------------------------


def _on_platform_subdomain(clinic: str) -> bool:
	"""The request is on the clinic's platform subdomain (never its own domain: whoever controls
	that domain's DNS could serve it themselves and collect the support person's credentials)."""
	if not tenancy.in_request():
		return False
	subdomain = passwords.platform_subdomain(clinic)
	return bool(subdomain) and tenancy.normalise_host(frappe.local.request.host) == subdomain


def active_grant(user: str, clinic: str | None) -> str | None:
	"""The grant that lets `user` act on `clinic` in this request, or None. Cached for this request
	only."""
	if not clinic or user in (None, "", "Administrator", "Guest") or not tenancy.in_request():
		return None
	cache = tenancy.local_cache(CACHE)
	key = f"{user}\n{clinic}\n{frappe.local.request.host}"
	if key not in cache:
		cache[key] = _find_active_grant(user, clinic) if _on_platform_subdomain(clinic) else None
	return cache[key]


def granted_clinic(user: str, clinic: str | None) -> str | None:
	return clinic if active_grant(user, clinic) else None


def _ended_in_audit_log(grant) -> bool:
	"""The clinic's sealed audit log records an end of this grant (a database edit that sets a
	revoked grant back to Approved doesn't remove it unnoticed)."""
	return bool(
		frappe.db.exists(
			AUDIT_LOG,
			{
				"company": grant.company,
				"timestamp": [">=", grant.approved_on],
				"reference_doctype": GRANT,
				"reference_name": grant.name,
				"reason": ["like", ENDED_ROW + "%"],
			},
		)
	)


def _find_active_grant(user: str, clinic: str) -> str | None:
	now = now_datetime()
	live = frappe.get_all(
		GRANT,
		filters={"platform_user": user, "status": APPROVED, "expires_on": [">", now]},
		fields=_SIGNED,
	)
	if len(live) != 1:
		return None  # none, or live grants for two clinics (approve refuses that): nothing
	grant = live[0]
	if grant.company != clinic or clinic not in tenancy.clinic_companies() or grant.ended_on:
		return None
	if not grant.approved_on or get_datetime(grant.approved_on) > now or not _signature_ok(grant):
		return None
	if grant.approved_by == user or not is_clinic_admin(grant.approved_by, clinic):
		return None
	if not eligible_support_user(user) or not lifecycle.can(clinic, "sign_in"):
		return None
	if not set(support_roles(user)) <= _roles_of(grant):
		return None  # a role gained since the clinic approved: not what it approved
	if _ended_in_audit_log(grant):
		return None
	return grant.name


def clear_cache(doc=None, method=None):
	tenancy.clear_local_cache(CACHE)


# --- writes (this module is the grant's only writer) ---------------------------------------------


def _write(doc) -> None:
	doc.flags.from_support_access = True
	# Grants are platform records that clinic admins approve without read access to the DocType;
	# each caller has authorised its actor above.
	if doc.is_new():
		doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	else:
		doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	clear_cache()


def _lock(grant: str):
	"""The grant, with its platform user's row locked: approvals for one user are serialised, so two
	clinics can't both approve a live grant for them at once."""
	user = frappe.db.get_value(GRANT, grant, "platform_user") if isinstance(grant, str) else None
	if not user:
		return None  # the caller refuses it like another clinic's grant (names aren't disclosed)
	frappe.db.get_value("User", user, "name", for_update=True)
	return frappe.get_doc(GRANT, grant, for_update=True)


def _other_live_grants(doc) -> list[str]:
	filters = {
		"platform_user": doc.platform_user,
		"status": APPROVED,
		"expires_on": [">", now_datetime()],
		"name": ["!=", doc.name],
	}
	# a locking read: sees an approval another transaction has just committed
	return [row[0] for row in frappe.db.get_values(GRANT, filters, "name", for_update=True)]


def _log_step(doc, reason: str, user: str | None = None) -> None:
	"""A step of the grant (requested, approved, ended), in the clinic's audit log once it commits,
	by the user who took it (an expiry is the system's)."""
	_queue_audit(doc.name, doc.company, user or frappe.session.user, reason, after_commit=True)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=REQUESTS_PER_HOUR, seconds=60 * 60, user_based=True)
def request_grant(company: str, platform_user: str, reason: str, expires_on: str) -> str:
	"""The platform asks a clinic to let `platform_user` in until `expires_on` (at most 72 hours)."""
	kind = tenancy.access()[0]
	if kind not in (tenancy.PLATFORM, tenancy.ALL) or not set(frappe.get_roles()) & REQUESTER_ROLES:
		frappe.throw(_("Only a Platform Admin can request support access."), frappe.PermissionError)
	if not isinstance(company, str) or company not in tenancy.clinic_companies():
		frappe.throw(_("Support access can be requested only for a clinic."))
	if not isinstance(platform_user, str) or not eligible_support_user(platform_user):
		frappe.throw(
			_("Support access can be granted only to a support account that belongs to no clinic."),
			frappe.PermissionError,
		)
	if not isinstance(reason, str) or not reason.strip():
		frappe.throw(_("A reason is required."))
	now = now_datetime().replace(microsecond=0)
	try:
		ends = get_datetime(expires_on).replace(microsecond=0)
	except Exception:
		ends = None
	if not ends or ends <= now or ends > add_to_date(now, hours=MAX_HOURS):
		frappe.throw(_("Support access must end within {0} hours from now.").format(MAX_HOURS))
	pending = {
		"company": company,
		"platform_user": platform_user,
		"status": PENDING,
		"expires_on": [">", now],
	}
	if frappe.db.exists(GRANT, pending):
		frappe.throw(_("This clinic already has a pending request for this person."))
	doc = frappe.get_doc(
		{
			"doctype": GRANT,
			"company": company,
			"platform_user": platform_user,
			"reason": reason.strip(),
			"expires_on": ends,
			"status": PENDING,
			"requested_by": frappe.session.user,
			"requested_on": now,
			"roles": "\n".join(support_roles(platform_user)),
		}
	)
	_write(doc)
	roles = ", ".join(support_roles(platform_user)) or _("none")
	_log_step(
		doc,
		f"Support access requested: for {platform_user} (roles: {roles}) until {_ts(ends)}. {doc.reason}",
	)
	return doc.name


def _pending_for_my_clinic(grant: str):
	clinic = _clinic_admin()
	doc = _lock(grant)
	if not doc or doc.company != clinic:
		frappe.throw(_("This request belongs to another clinic."), frappe.PermissionError)
	if doc.status != PENDING:
		frappe.throw(_("This request is {0}.").format(_(doc.status)))
	return doc


@frappe.whitelist(methods=["POST"])
def approve(grant: str) -> str:
	"""A clinic admin, on one of the clinic's addresses, lets the request in as it was asked."""
	doc = _pending_for_my_clinic(grant)
	now = now_datetime().replace(microsecond=0)
	if get_datetime(doc.expires_on) <= now:
		frappe.throw(_("This request has expired."))
	if not eligible_support_user(doc.platform_user):
		frappe.throw(_("This person can no longer be given support access."))
	if set(support_roles(doc.platform_user)) != _roles_of(doc):
		frappe.throw(_("This person's roles have changed since the request; ask for a new one."))
	if not lifecycle.can(doc.company, "sign_in"):
		frappe.throw(_("Nobody can sign in to this clinic in its current status."))
	if _overdue_grants(doc.platform_user):
		# an earlier grant ran out but the hourly job hasn't marked it yet: its sign-ins (sessions,
		# API key) end before this one begins. The job marks it Expired, as the system, in its own
		# clinic's log (this admin's clinic may be another).
		_end_sign_ins(doc.platform_user)
	if _other_live_grants(doc):
		frappe.throw(_("This person already has support access to a clinic."))
	doc.status, doc.approved_by, doc.approved_on = APPROVED, frappe.session.user, now
	doc.signature = _sign(doc)
	_write(doc)
	# A sign-in that passed its grant check just before that grant ended survives the end's
	# clear-out: no session from before this approval carries into it.
	_end_sessions(doc.platform_user)
	_log_step(doc, f"Support access approved: for {doc.platform_user} until {_ts(doc.expires_on)}")
	return doc.status


@frappe.whitelist(methods=["POST"])
def deny(grant: str) -> str:
	doc = _pending_for_my_clinic(grant)
	_end(doc, DENIED)
	return doc.status


def _may_revoke(doc) -> bool:
	user = frappe.session.user
	if user == doc.platform_user:
		return True
	kind = tenancy.access()[0]
	if kind in (tenancy.PLATFORM, tenancy.ALL) and set(frappe.get_roles(user)) & REQUESTER_ROLES:
		return True
	return api.current_clinic() == doc.company and is_clinic_admin(user, doc.company)


@frappe.whitelist(methods=["POST"])
def revoke(grant: str) -> str:
	"""Ends a pending or approved grant now: the clinic's admin, a Platform Admin or its own user."""
	exists = isinstance(grant, str) and frappe.db.exists(GRANT, grant)
	if not exists or not _may_revoke(frappe.get_doc(GRANT, grant)):  # before taking any lock
		frappe.throw(_("You can't revoke this support access."), frappe.PermissionError)
	doc = _lock(grant)
	if not doc or not _may_revoke(doc):
		frappe.throw(_("You can't revoke this support access."), frappe.PermissionError)
	if doc.status not in (PENDING, APPROVED):
		frappe.throw(_("This support access is already {0}.").format(_(doc.status)))
	_end(doc, REVOKED)
	return doc.status


def _end(doc, status: str, by: str | None = None) -> None:
	was_live = doc.status == APPROVED
	doc.status, doc.ended_on = status, now_datetime().replace(microsecond=0)
	doc.ended_by = frappe.session.user if by is None else by or None
	_write(doc)
	# An expiry is the system's, whoever's request noticed it: approving at one clinic expires the
	# account's overdue grants at others, and that clinic's admin must not appear in their logs.
	_log_step(doc, f"{ENDED_ROW}{status}", user="Administrator" if status == EXPIRED else None)
	if was_live and not _other_live_grants(doc):
		_end_sign_ins(doc.platform_user)  # unless a later grant now uses them


def _end_sign_ins(user: str) -> None:
	"""A grant's sessions and API key end with it, so none is valid again under a later grant. The
	platform issues a new key for the next one. All in the caller's transaction."""
	_end_sessions(user)
	if frappe.db.get_value("User", user, "api_key"):
		frappe.db.set_value("User", user, "api_key", None, update_modified=False)
		frappe.clear_document_cache("User", user)


def _end_sessions(user: str) -> None:
	"""The user's sessions end with the caller's transaction. Not frappe.sessions.clear_sessions:
	its delete_session commits after each session, which would make half of an approval or an end
	permanent. The rows are deleted here; the cached sessions are dropped now (a rollback leaves the
	rows, and a session is then read from the database again) and once more after the commit, in case
	a request in between wrote one back to the cache."""
	table = frappe.qb.DocType("Sessions")
	stored = frappe.qb.from_(table).select(table.sid).where(table.user == user).run(pluck=True)
	if not stored:
		return
	frappe.qb.from_(table).delete().where(table.user == user).run()

	def drop_cached() -> None:
		for sid_hash in stored:
			frappe.cache.hdel("session", sid_hash)

	drop_cached()
	frappe.db.after_commit.add(drop_cached)


@frappe.whitelist(methods=["GET"])
def clinic_grants() -> list[dict]:
	"""The clinic admin's view of their own clinic's grants (a field allow-list)."""
	company = _clinic_admin()
	rows = frappe.get_all(GRANT, filters={"company": company}, fields=LIST_FIELDS, order_by="creation desc")
	now = now_datetime()
	for row in rows:
		if row.status in (PENDING, APPROVED) and get_datetime(row.expires_on) <= now:
			row.status = EXPIRED
	return rows


@frappe.whitelist(methods=["GET"])
def grant_activity(grant: str, start: int = 0) -> list[dict]:
	"""The clinic admin's view of what happened under one of their clinic's grants: its steps and
	every request made under it (from the clinic's audit log), oldest first, a page at a time."""
	company = _clinic_admin()
	owner = frappe.db.get_value(GRANT, grant, "company") if isinstance(grant, str) else None
	if owner != company:
		frappe.throw(_("This request belongs to another clinic."), frappe.PermissionError)
	# The clinic's own audit rows for its own grant; Clinic Audit Log is readable only by auditors.
	return frappe.get_all(
		AUDIT_LOG,
		filters={"company": company, "reference_doctype": GRANT, "reference_name": grant},
		fields=ACTIVITY_FIELDS,
		order_by="timestamp asc, creation asc",
		start=max(cint(start), 0),
		page_length=ACTIVITY_PAGE,
	)


def expire_grants() -> None:
	"""Hourly: mark grants past their end time and end their sign-ins (access already stops at
	expires_on)."""
	_expire_due()


def _overdue_grants(user: str) -> list[str]:
	filters = {"platform_user": user, "status": APPROVED, "expires_on": ["<=", now_datetime()]}
	return frappe.get_all(GRANT, filters=filters, pluck="name")


def _expire_due() -> None:
	due = frappe.get_all(
		GRANT,
		filters={"status": ["in", (PENDING, APPROVED)], "expires_on": ["<=", now_datetime()]},
		pluck="name",
	)
	for name in due:
		doc = frappe.get_doc(GRANT, name)
		_end(doc, EXPIRED, by="")


# --- audit (auth_hooks) ----------------------------------------------------------------


def _queue_audit(
	grant: str, company: str, user: str, reason: str, patient: str | None = None, after_commit: bool = False
) -> None:
	"""A request row is queued now, not after commit: a refused or rolled-back request keeps its row.
	A step of the grant is queued after commit (it happened only if it committed). If the row can't
	be queued, the request is refused (support access is never unlogged)."""
	entry = {
		"company": company,
		"user": user,
		"ip": getattr(frappe.local, "request_ip", None),
		"action": "cross_clinic",
		"reference_doctype": GRANT,
		"reference_name": grant,
		"patient": patient,
		"reason": reason[:2000],
		"timestamp": now_datetime(),
	}
	try:
		frappe.enqueue(
			"clinic_network.audit.write_entries",
			queue="short",
			entries=[entry],
			now=bool(frappe.flags.in_test),
			enqueue_after_commit=after_commit,
		)
	except Exception:
		frappe.log_error(title="Clinic audit queue failure", reference_doctype=GRANT)
		frappe.throw(_("Support access can't be logged right now; try again later."), frappe.PermissionError)


def _path_record(path: str) -> tuple[str, str] | None:
	"""(doctype, name) of a document route: /api/resource/<doctype>/<name>, /api/v2/document/..."""
	from urllib.parse import unquote

	parts = [unquote(p) for p in path.split("/") if p]
	if parts[1:2] in (["v1"], ["v2"]):
		parts = parts[:1] + parts[2:]
	if parts[:2] in (["api", "resource"], ["api", "document"]) and len(parts) >= 4:
		return parts[2], parts[3]
	return None


def _patient_of(doctype: str, name: str) -> str | None:
	if doctype == "Patient":
		return name
	if not frappe.db.exists("DocType", doctype) or not frappe.get_meta(doctype).has_field("patient"):
		return None
	patient = frappe.db.get_value(doctype, name, "patient")
	return patient if isinstance(patient, str) else None


def _records(clinic: str, form_dict, path: str) -> tuple[list[str], str | None]:
	"""The records a request names (`tenancy.named_records`, never raw arguments), as `doctype/name`,
	and the clinic's patient it concerns, if any. Another clinic's record is shown without its name:
	the request is refused, and the name is that clinic's data."""
	pairs = list(tenancy.named_records(form_dict))
	if record := _path_record(path):
		pairs.insert(0, record)
	pairs = list(dict.fromkeys(pairs))
	shown, patient = [], None
	for doctype, name in pairs[:MAX_LOGGED_RECORDS]:
		owner = name if doctype == "Company" else scope.company_of(doctype, name)
		if owner and owner != clinic:
			shown.append(f"{doctype}/(another clinic)")
			continue
		shown.append(f"{doctype}/{name}")
		if patient is None and owner == clinic:
			candidate = _patient_of(doctype, name)
			if candidate and scope.company_of("Patient", candidate) == clinic:
				patient = candidate
	if len(pairs) > MAX_LOGGED_RECORDS:
		shown.append(f"(and {len(pairs) - MAX_LOGGED_RECORDS} more)")
	return shown, patient


def _listing(form_dict) -> str:
	"""What a list, report or search call asked for, without its values: the DocType it names and
	the argument names (so the clinic sees that its patient list was read, never the filters)."""
	out = ""
	doctype = next((form_dict.get(k) for k in ("doctype", "dt") if isinstance(form_dict.get(k), str)), None)
	if doctype and len(doctype) <= 140 and frappe.db.exists("DocType", doctype):
		out += f" doctype={doctype}"
	keys = sorted(str(k)[:40] for k in form_dict if k != "cmd")[:20]
	if keys:
		out += " args=" + ",".join(keys)
	return out


def log_request():
	"""auth_hooks: every request under a grant is logged for the clinic, then held to what a grant
	allows: reading. Realtime rooms are refused: a socket that joined a record's room keeps receiving
	its comments and emails after the grant ends, and those messages are never logged."""
	if not tenancy.in_request():
		return
	user, clinic = frappe.session.user, tenancy.request_clinic()
	if user in (None, "", "Guest") or not clinic or tenancy.user_clinics(user):
		return
	grant = active_grant(user, clinic)
	if not grant:
		return
	request, args = frappe.local.request, frappe.local.form_dict
	reason = f"{REQUEST_ROW}{request.method} {request.path}"
	function = tenancy._requested_function(request.path, args)
	if isinstance(args.get("cmd"), str) and args.cmd:
		reason += f" cmd={args.cmd}"
	records, patient = _records(clinic, args, request.path)
	if records:
		reason += " records: " + ", ".join(records)
	reason += _listing(args)
	_queue_audit(grant, clinic, user, reason, patient=patient)
	if function and function.startswith("frappe.realtime."):
		frappe.throw(_("Realtime updates aren't available under support access."), frappe.PermissionError)
	page = [p for p in request.path.split("/") if p][:1]
	if (page and page[0] in NO_FILE_PAGES) or any(NO_FILE_METHODS.search(n) for n in _called(request, args)):
		frappe.throw(
			_("Printing and exporting aren't available under support access."), frappe.PermissionError
		)
	if function not in MAY_WRITE:
		_begin_read_only(user)


def _called(request, form_dict) -> list[str]:
	"""The names of what a request will run, as Frappe dispatches it: `cmd`; the method its API
	route resolves to (matched with Frappe's own URL map, so `/api/v2/method/<doctype>/<method>`
	gives the controller's method and a document name may contain "/"); a document method that a
	dispatcher (`run_doc_method`, `runserverobj`) or v1's `run_method` names; and any override."""
	names = [tenancy._requested_function(request.path, form_dict)]
	if request.path.startswith("/api/"):
		from frappe.api import API_URL_MAP

		try:
			_endpoint, arguments = API_URL_MAP.bind_to_environ(request.environ).match()
		except HTTPException:
			arguments = {}
		method, doctype = arguments.get("method"), arguments.get("doctype")
		names.append(method)
		if isinstance(method, str) and isinstance(doctype, str):
			names.append(f"{doctype}.{method}")
			names.append(_controller_method(doctype, method))
	if any(n in DOC_METHOD_DISPATCHERS for n in names if isinstance(n, str)):
		names.append(form_dict.get("method"))
	names.append(form_dict.get("run_method"))
	names = [n for n in names if isinstance(n, str) and n]
	return names + [frappe.override_whitelisted_method(n) for n in names]


def _controller_method(doctype: str, method: str) -> str | None:
	"""The dotted path `/api/v2/method/<doctype>/<method>` runs (api.v2.handle_rpc_call)."""
	from frappe.modules.utils import load_doctype_module

	try:
		return f"{load_doctype_module(doctype).__name__}.{method}"
	except Exception:
		return None


def _begin_read_only(user: str) -> None:
	"""The rest of the request runs in a read-only transaction (Frappe's own, as in maintenance
	mode): the database refuses every write, including writes that skip permission checks and
	explicit commits. Ended by `end_read_only` after the request."""
	db = frappe.db
	if db.transaction_writes or len(db.after_commit):
		db.commit()  # this request's audit row, when the queue runs in place (tests)
	frappe.flags.read_only = True  # Frappe skips its own bookkeeping writes (views, sessions)
	state = db.read_only()
	state.__enter__()
	frappe.local.support_access_read_only = (user, state)


def end_read_only(response=None, request=None):
	"""after_request: the connection leaves the read-only state with the request.
	`frappe.flags.read_only` stays set on purpose: the session update Frappe runs after the response
	checks it, and would otherwise write to the database after the read-only transaction ended. So a
	support session isn't extended by activity; it ends a fixed time after sign-in."""
	user_state = getattr(frappe.local, "support_access_read_only", None)
	if user_state:
		frappe.local.support_access_read_only = None
		user_state[1].__exit__(None, None, None)


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission["*"]: under a grant, only reading. Refuses with a permission error before the
	database would (writes), and covers what the database can't see (email)."""
	if (ptype or "read") in READ_RIGHTS:
		return True
	user_state = getattr(frappe.local, "support_access_read_only", None)
	return not user_state or user_state[0] != (user or frappe.session.user)
