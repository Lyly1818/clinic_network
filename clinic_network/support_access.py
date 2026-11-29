"""Support access grants: temporary, clinic-approved, logged access for platform staff (spec 3.5,
5.1, 7). Contract: specs/008-support-access/contracts/support-access.md.

Platform staff hold no clinic access. A Support Access Grant, requested by the platform and
approved by an admin of the clinic, lets one platform user act on one clinic's address until it
expires or is revoked. `tenancy.access()` asks `granted_clinic()` on each of that user's own
requests, so under a grant they are held by every clinic-member rule (isolation, argument guard,
lifecycle). Every request under a grant is written to the clinic's Clinic Audit Log.
"""

import hashlib
import hmac

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from clinic_network import api, crypto, tenancy

GRANT = "Support Access Grant"
CLINIC_ADMIN = "Clinic Admin"
REQUESTER_ROLES = frozenset({"Platform Admin", "System Manager"})
MAX_HOURS = 72
PENDING, APPROVED, DENIED, REVOKED, EXPIRED = "Pending", "Approved", "Denied", "Revoked", "Expired"
CACHE = "clinic_support_grants"
SIGNATURE_LABEL = "support-access-grant:v1"
LIST_FIELDS = [
	"name",
	"platform_user",
	"reason",
	"status",
	"requested_on",
	"expires_on",
	"approved_by",
	"approved_on",
	"ended_by",
	"ended_on",
]
_SIGNED = ["name", "company", "platform_user", "approved_by", "approved_on", "expires_on", "signature"]


# --- who may hold, approve and request -----------------------------------------------------------


def _enabled(user: str | None) -> bool:
	if not user or user in ("Administrator", "Guest"):
		return False
	return bool(frappe.db.get_value("User", user, "enabled"))


def eligible_platform_user(user: str | None) -> bool:
	"""Platform staff only: enabled, a platform role, no superuser role, no clinic membership."""
	if not _enabled(user) or frappe.db.get_value("User", user, "user_type") != "System User":
		return False
	roles = set(frappe.get_roles(user))
	if roles & tenancy.SUPERUSER_ROLES or not roles & tenancy.PLATFORM_ROLES:
		return False
	return not tenancy.user_clinics(user)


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
	payload = "|".join(
		[
			grant.name,
			grant.company,
			grant.platform_user,
			grant.approved_by or "",
			_ts(grant.approved_on),
			_ts(grant.expires_on),
		]
	)
	key = crypto.derived_key(SIGNATURE_LABEL)
	return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def _signature_ok(grant) -> bool:
	return bool(grant.signature) and hmac.compare_digest(grant.signature, _sign(grant))


# --- the check tenancy makes on each request -------------------------------------------------------


def active_grant(user: str, clinic: str | None) -> str | None:
	"""The grant that lets `user` act on `clinic` right now, or None. Cached for this request only."""
	if not clinic or user in (None, "", "Administrator", "Guest"):
		return None
	cache = tenancy.local_cache(CACHE)
	key = f"{user}\n{clinic}"
	if key not in cache:
		cache[key] = _find_active_grant(user, clinic)
	return cache[key]


def granted_clinic(user: str, clinic: str | None) -> str | None:
	return clinic if active_grant(user, clinic) else None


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
	if grant.company != clinic or clinic not in tenancy.clinic_companies():
		return None
	if not grant.approved_on or get_datetime(grant.approved_on) > now or not _signature_ok(grant):
		return None
	if grant.approved_by == user or not is_clinic_admin(grant.approved_by, clinic):
		return None
	if not eligible_platform_user(user):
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
	return frappe.get_all(
		GRANT,
		filters={
			"platform_user": doc.platform_user,
			"status": APPROVED,
			"expires_on": [">", now_datetime()],
			"name": ["!=", doc.name],
		},
		pluck="name",
	)


@frappe.whitelist(methods=["POST"])
def request_grant(company: str, platform_user: str, reason: str, expires_on: str) -> str:
	"""The platform asks a clinic to let `platform_user` in until `expires_on` (at most 72 hours)."""
	kind = tenancy.access()[0]
	if kind not in (tenancy.PLATFORM, tenancy.ALL) or not set(frappe.get_roles()) & REQUESTER_ROLES:
		frappe.throw(_("Only a Platform Admin can request support access."), frappe.PermissionError)
	if not isinstance(company, str) or company not in tenancy.clinic_companies():
		frappe.throw(_("Support access can be requested only for a clinic."))
	if not isinstance(platform_user, str) or not eligible_platform_user(platform_user):
		frappe.throw(
			_("Support access can be granted only to platform staff who belong to no clinic."),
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
		}
	)
	_write(doc)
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
	"""A clinic admin, on the clinic's own address, lets the request in as it was asked."""
	doc = _pending_for_my_clinic(grant)
	now = now_datetime().replace(microsecond=0)
	if get_datetime(doc.expires_on) <= now:
		frappe.throw(_("This request has expired."))
	if not eligible_platform_user(doc.platform_user):
		frappe.throw(_("This person can no longer be given support access."))
	if _other_live_grants(doc):
		frappe.throw(_("This person already has support access to a clinic."))
	doc.status, doc.approved_by, doc.approved_on = APPROVED, frappe.session.user, now
	doc.signature = _sign(doc)
	_write(doc)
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
	doc = _lock(grant)
	if not doc or not _may_revoke(doc):
		frappe.throw(_("You can't revoke this support access."), frappe.PermissionError)
	if doc.status not in (PENDING, APPROVED):
		frappe.throw(_("This support access is already {0}.").format(_(doc.status)))
	_end(doc, REVOKED)
	return doc.status


def _end(doc, status: str, by: str | None = None) -> None:
	doc.status, doc.ended_on = status, now_datetime().replace(microsecond=0)
	doc.ended_by = frappe.session.user if by is None else by or None
	_write(doc)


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


def expire_grants() -> None:
	"""Hourly: mark grants past their end time (display only; access already stops at expires_on)."""
	due = frappe.get_all(
		GRANT,
		filters={"status": ["in", (PENDING, APPROVED)], "expires_on": ["<=", now_datetime()]},
		pluck="name",
	)
	for name in due:
		doc = frappe.get_doc(GRANT, name)
		_end(doc, EXPIRED, by="")


# --- audit (auth_hooks) ----------------------------------------------------------------


def _queue_audit(grant: str, company: str, user: str, reason: str) -> None:
	"""Queued now, not after commit: a refused or rolled-back request keeps its row. If the row
	can't be queued, the request is refused (support access is never unlogged)."""
	entry = {
		"company": company,
		"user": user,
		"ip": getattr(frappe.local, "request_ip", None),
		"action": "cross_clinic",
		"reference_doctype": GRANT,
		"reference_name": grant,
		"patient": None,
		"reason": reason[:500],
		"timestamp": now_datetime(),
	}
	try:
		frappe.enqueue(
			"clinic_network.audit.write_entries",
			queue="short",
			entries=[entry],
			now=bool(frappe.flags.in_test),
		)
	except Exception:
		frappe.log_error(title="Clinic audit queue failure", reference_doctype=GRANT)
		frappe.throw(_("Support access can't be logged right now; try again later."), frappe.PermissionError)


def log_request():
	if not tenancy.in_request():
		return
	user, clinic = frappe.session.user, tenancy.request_clinic()
	if user in (None, "", "Guest") or not clinic or tenancy.user_clinics(user):
		return
	if grant := active_grant(user, clinic):
		request = frappe.local.request
		reason = f"Support access: {request.method} {request.path}"
		cmd = frappe.local.form_dict.get("cmd")
		if isinstance(cmd, str) and cmd:
			reason += f" cmd={cmd}"
		_queue_audit(grant, clinic, user, reason)
