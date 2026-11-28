"""Which clinic a request and a user belong to (spec 3.2; research R1-R3)."""

import frappe
from frappe import _

DOMAIN_CACHE_KEY = "clinic_network:domain_map"
PLATFORM_ROLES = frozenset({"Platform Admin", "Platform Billing"})
SUPERUSER_ROLES = frozenset({"System Manager", "Administrator"})

# Access classes (research R3)
ALL = "all"  # no clinic filtering
CLINIC = "clinic"  # clinic member: own clinic only
PLATFORM = "platform"  # platform role, no clinic: platform data, no clinic data
NOBODY = "nobody"  # guest, or member of several clinics: no clinic or platform data


# --- domains ---------------------------------------------------------------------------------------


def normalise_host(host: str | None) -> str:
	host = (host or "").strip().lower()
	if "://" in host:
		host = host.split("://", 1)[1]
	host = host.split("/", 1)[0]
	if host.startswith("["):  # IPv6 literal
		return host.split("]", 1)[0] + "]"
	return host.split(":", 1)[0].rstrip(".")


def _load_domain_map() -> dict[str, str]:
	return {
		normalise_host(d.domain): d.company
		for d in frappe.get_all("Clinic Domain", filters={"dns_verified": 1}, fields=["domain", "company"])
	}


def domain_map() -> dict[str, str]:
	return frappe.cache.get_value(DOMAIN_CACHE_KEY, generator=_load_domain_map)


def clear_domain_cache(doc=None, method=None):
	frappe.cache.delete_value(DOMAIN_CACHE_KEY)


def clinic_for_host(host: str | None) -> str | None:
	return domain_map().get(normalise_host(host))


def in_request() -> bool:
	return bool(getattr(frappe.local, "request", None))


def resolve_clinic():
	"""before_request: the clinic of the request's host; None for the platform or unknown hosts."""
	frappe.local.clinic_company = clinic_for_host(frappe.local.request.host)


def request_clinic() -> str | None:
	return getattr(frappe.local, "clinic_company", None)


# --- membership ------------------------------------------------------------------------------------


def local_cache(name: str) -> dict:
	"""A dict kept on frappe.local: lives for one request (or one job, or one test process)."""
	cache = getattr(frappe.local, name, None)
	if cache is None:
		cache = {}
		setattr(frappe.local, name, cache)
	return cache


def clear_local_cache(name: str) -> None:
	setattr(frappe.local, name, None)


def _membership_cache() -> dict:
	return local_cache("clinic_membership")


def clear_membership_cache(doc=None, method=None):
	clear_local_cache("clinic_membership")


def user_clinics(user: str) -> frozenset[str]:
	"""Clinics of a user: Company User Permissions (staff) and companies of their Patient records
	(portal clients, linked through Patient.user_id)."""
	cache = _membership_cache()
	if user not in cache:
		clinics = set(
			frappe.get_all("User Permission", filters={"user": user, "allow": "Company"}, pluck="for_value")
		)
		if frappe.get_meta("Patient").has_field("company"):
			clinics.update(
				c
				for c in frappe.get_all(
					"Patient", filters={"user_id": user, "company": ["is", "set"]}, pluck="company"
				)
				if c
			)
		cache[user] = frozenset(clinics)
	return cache[user]


def access(user: str | None = None) -> tuple[str, str | None]:
	"""(access class, clinic) for a user. See research R3."""
	user = user or frappe.session.user
	if user == "Administrator" or frappe.flags.get("cross_clinic"):
		return ALL, None
	if user == "Guest":
		return NOBODY, None
	clinics = user_clinics(user)
	if len(clinics) == 1:
		return CLINIC, next(iter(clinics))
	if clinics:
		return NOBODY, None
	roles = set(frappe.get_roles(user))
	if roles & PLATFORM_ROLES and not roles & SUPERUSER_ROLES:
		return PLATFORM, None
	return ALL, None


def current_clinic() -> str | None:
	"""The request's clinic; outside a request, the acting user's clinic if they are a member."""
	if in_request():
		return request_clinic()
	kind, clinic = access()
	return clinic if kind == CLINIC else None


# --- sign-in and request checks ------------------------------------------------------------------


def _refusal(user: str, clinic: str | None) -> str | None:
	"""Why `user` may not act on a host belonging to `clinic` (None = platform host), or None."""
	clinics = user_clinics(user)
	if clinic is None:
		if clinics:
			return _("Please sign in on your clinic's address.")
		roles = set(frappe.get_roles(user))
		if user == "Administrator" or roles & (PLATFORM_ROLES | SUPERUSER_ROLES):
			return None
		return _("This account can't sign in here.")
	if clinics != {clinic}:
		return _("This account does not belong to this clinic.")
	return None


def check_login(login_manager):
	"""on_login: runs before the session is created (research R1). A login request is handled while
	frappe builds the request, before `before_request` hooks run, so resolve the host here."""
	if not in_request():
		return
	clinic = clinic_for_host(frappe.local.request.host)
	if reason := _refusal(login_manager.user, clinic):
		frappe.throw(reason, frappe.AuthenticationError)


def check_request():
	"""auth_hooks: every authenticated request, whatever the method (cookie, API key, OAuth)."""
	user = frappe.session.user
	if not in_request() or user in (None, "", "Guest"):
		return
	if reason := _refusal(user, request_clinic()):
		frappe.throw(reason, frappe.PermissionError)
	kind, clinic = access(user)
	if kind == CLINIC:
		check_arguments(clinic)


# Request arguments that name a clinic record. Upstream API methods sometimes read the named
# record with get_all or SQL, which permission hooks don't see (research R5); refusing a request
# that names another clinic's record covers them generically.
ARGUMENT_DOCTYPES = {
	"patient": "Patient",
	"practitioner": "Healthcare Practitioner",
	"healthcare_practitioner": "Healthcare Practitioner",
	"appointment": "Patient Appointment",
	"patient_appointment": "Patient Appointment",
	"encounter": "Patient Encounter",
	"patient_encounter": "Patient Encounter",
	"inpatient_record": "Inpatient Record",
	"service_unit": "Healthcare Service Unit",
	"healthcare_service_unit": "Healthcare Service Unit",
	"customer": "Customer",
}
DOCTYPE_NAME_ARGUMENTS = [
	("doctype", "name"),
	("doctype", "docname"),
	("doctype", "doc_name"),
	("dt", "dn"),
	("reference_doctype", "reference_name"),
	("ref_doctype", "ref_docname"),
]


def named_records(args) -> list[tuple[str, str]]:
	refs = [(doctype, args.get(param)) for param, doctype in ARGUMENT_DOCTYPES.items()]
	refs += [(args.get(dt), args.get(dn)) for dt, dn in DOCTYPE_NAME_ARGUMENTS]
	return [(dt, dn) for dt, dn in refs if isinstance(dt, str) and isinstance(dn, str) and dt and dn]


def check_arguments(clinic: str, args=None):
	from clinic_network.scope import company_of

	for doctype, name in named_records(args if args is not None else frappe.local.form_dict):
		company = company_of(doctype, name)
		if company and company != clinic:
			frappe.throw(_("This record belongs to another clinic."), frappe.PermissionError)


# --- guards on membership changes ----------------------------------------------------------------


def validate_user_permission(doc, method=None):
	"""A clinic member holds exactly one clinic and never superuser roles."""
	if doc.allow != "Company":
		return
	others = user_clinics(doc.user) - {doc.for_value}
	if others:
		frappe.throw(
			_("{0} already belongs to another clinic; each person has one account per clinic.").format(
				doc.user
			)
		)
	if set(frappe.get_roles(doc.user)) & SUPERUSER_ROLES:
		frappe.throw(_("A clinic member can't hold the System Manager role."))


def validate_user_roles(doc, method=None):
	if doc.name in ("Administrator", "Guest") or doc.is_new():
		return
	roles = {r.role for r in doc.get("roles", [])}
	if roles & SUPERUSER_ROLES and user_clinics(doc.name):
		frappe.throw(_("A clinic member can't hold the System Manager role."))
