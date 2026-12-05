"""Which clinic a request and a user belong to (spec 3.2; research R1-R3)."""

import json

import frappe
from frappe import _

from clinic_network import dispatch

DOMAIN_CACHE_KEY = "clinic_network:domain_map"
PLATFORM_ROLES = frozenset({"Platform Admin", "Platform Billing"})
SUPERUSER_ROLES = frozenset({"System Manager", "Administrator"})
SUPPORT_ROLE = "Platform Support"  # support access (spec 3.5; support_access.py)
# Roles of the platform's own staff: a clinic member never holds one (wave 2 isolation review M1).
PLATFORM_STAFF_ROLES = PLATFORM_ROLES | {SUPPORT_ROLE}
# Roles clinic members may hold that clinic_network defines (rows still filtered to their clinic).
CLINIC_ROLES = frozenset({"Clinic Auditor"})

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


def _drop_domain_map():
	frappe.cache.delete_value(DOMAIN_CACHE_KEY)


def clear_domain_cache(doc=None, method=None):
	"""Drop the map now, and again when the transaction ends: until it commits, another connection
	can rebuild the map without the change, and this one can cache a change that then rolls back."""
	_drop_domain_map()
	frappe.db.after_commit.add(_drop_domain_map)
	frappe.db.after_rollback.add(_drop_domain_map)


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
	clear_local_cache("clinic_companies")


def clinic_companies() -> frozenset[str]:
	"""Companies that are clinics: those with a Clinic Account. Other Companies (the platform's own,
	or any Company on a site that hosts no clinics) don't make their users clinic members."""
	cache = local_cache("clinic_companies")
	if "all" not in cache:
		cache["all"] = frozenset(frappe.get_all("Clinic Account", pluck="company"))
	return cache["all"]


def user_clinics(user: str) -> frozenset[str]:
	"""Clinics of a user: their Company User Permissions on clinics (staff) and the clinics of
	their Patient records (portal clients, linked through Patient.user_id)."""
	cache = _membership_cache()
	if user not in cache:
		clinics = set(
			frappe.get_all("User Permission", filters={"user": user, "allow": "Company"}, pluck="for_value")
		)
		if frappe.get_meta("Patient").has_field("company"):
			clinics.update(
				frappe.get_all(
					"Patient", filters={"user_id": user, "company": ["is", "set"]}, pluck="company"
				)
			)
		cache[user] = frozenset(clinics & clinic_companies())
	return cache[user]


def access(user: str | None = None) -> tuple[str, str | None]:
	"""(access class, clinic) for a user. See research R3."""
	user = user or frappe.session.user
	if user == "Administrator" or frappe.flags.get("cross_clinic"):
		return ALL, None
	if user == "Guest":
		return (NOBODY, None) if clinic_companies() else (ALL, None)
	clinics = user_clinics(user)
	if len(clinics) == 1:
		return CLINIC, next(iter(clinics))
	if clinics:
		return NOBODY, None
	if granted := _support_grant_clinic(user):
		return CLINIC, granted
	roles = set(frappe.get_roles(user))
	if roles & SUPERUSER_ROLES:
		return ALL, None
	if roles & PLATFORM_ROLES:
		return PLATFORM, None
	# On a site that hosts clinics, everyone else is closed out (fail closed). A site without
	# clinics keeps upstream behaviour.
	return (NOBODY, None) if clinic_companies() else (ALL, None)


def _support_grant_clinic(user: str) -> str | None:
	"""Support access (spec 3.5; specs/008-support-access): a platform user's approved, unexpired
	grant opens the clinic of the request's address to that user's own requests only, never to jobs
	or to other users' permission checks. SECURITY REVIEW: card B3."""
	if not in_request() or user != frappe.session.user or not request_clinic():
		return None
	from clinic_network import support_access

	return support_access.granted_clinic(user, request_clinic())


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
		from clinic_network import support_access

		# support access (card B3; SECURITY REVIEW): a non-member's live grant for this clinic
		if not clinics and support_access.granted_clinic(user, clinic) == clinic:
			return None
		return _("This account does not belong to this clinic.")
	return None


def sign_in_refusal(user: str, host: str | None) -> str | None:
	"""Why `user` may not sign in on `host`, or None. The same rule as `check_login`."""
	return _refusal(user, clinic_for_host(host))


def check_login(login_manager):
	"""on_login: runs before the session is created (research R1). A login request is handled while
	frappe builds the request, before `before_request` hooks run, so resolve the host here."""
	if not in_request() or login_manager.user == "Guest":
		return  # signing out signs the session in as Guest (LoginManager.logout): nothing to refuse
	clinic = clinic_for_host(frappe.local.request.host)
	if reason := _refusal(login_manager.user, clinic):
		frappe.throw(reason, frappe.AuthenticationError)


def check_request():
	"""auth_hooks: every authenticated request, whatever the method (cookie, API key, OAuth)."""
	user = frappe.session.user
	if not in_request():
		return
	check_agent_callback()  # a Guest request: before the early return below
	if user in (None, "", "Guest"):
		return
	if reason := _refusal(user, request_clinic()):
		frappe.throw(reason, frappe.PermissionError)
	kind, clinic = access(user)
	if kind != ALL and is_agent_interface_request():
		frappe.throw(_("This address doesn't offer this interface."), frappe.PermissionError)
	if kind == CLINIC:
		check_arguments(clinic)
	if kind != ALL:
		from clinic_network.search import replace_unsafe_query

		replace_unsafe_query(frappe.local.form_dict)


# Interfaces that call whitelisted methods chosen inside the request, after auth_hooks have run,
# with their own arguments: neither check_arguments, replace_unsafe_query nor the lifecycle gate
# sees what they call. Frappe's MCP endpoint (on by default) and Frappe Flow (its agent tools call
# any whitelisted method or document action the model picks). Closed to everyone but unrestricted
# users (access class `all`: Administrator, System Manager outside clinics), platform staff
# included; reopening them for anyone is a person's decision.
AGENT_PATHS = ("/api/v2/mcp", "/flow")  # and everything below them
AGENT_PACKAGES = ("frappe.flow",)
AGENT_MODULES = tuple(f"{p}." for p in AGENT_PACKAGES)


FLOW_MODULE = "Flow"  # Frappe Flow's DocTypes
FLOW_ROLES = frozenset({"Flow User"})  # frappe.flow.permissions.FLOW_USER_ROLE
# frappe_whatsapp's bulk-messaging role: a clinic member never holds it (messaging contract §6)
SENDER_ROLES = frozenset({"WhatsApp Manager"})
FLOW_CALLBACK = "frappe.flow.daemon.callback.callback"


def unrestricted(user: str | None) -> bool:
	return access(user)[0] == ALL


def only_platform(roles) -> None:
	"""`frappe.only_for(roles)` for a platform action, and the caller must act as platform staff
	(access class `platform` or `all`). A role alone isn't enough: a clinic member who was given a
	platform role would pass only_for while every permission hook still treats them as their
	clinic's, and the action reaches other clinics (wave 2 isolation review M1)."""
	frappe.only_for(roles)
	if access()[0] not in (PLATFORM, ALL):
		frappe.throw(_("This action is for platform staff."), frappe.PermissionError)


def platform_staff(users) -> list[str]:
	"""Of these users, the ones acting as platform staff (access class `platform` or `all`). A role
	alone isn't enough: a clinic member who holds a platform role anyway (a row left from before
	the guards, or written past them) mustn't receive alerts that name other clinics (PR #49
	review L1)."""
	return [u for u in users if access(u)[0] in (PLATFORM, ALL)]


def refuse_member_merge(doc, method=None, old=None, new=None, merge=False):
	"""User before_rename. A merge moves the old account's links (User Permissions, Patient.user_id)
	onto the other one without running any validate hook, so it could make a platform account a
	clinic member while it keeps its role, or a member of two clinics (PR #49 review L2). On a
	site that hosts clinics, a clinic member's account is never merged; deactivate it instead."""
	if not merge or not clinic_companies():
		return
	if user_clinics(old or doc.name) or (new and user_clinics(new)):
		frappe.throw(_("A clinic member's account can't be merged with another account."))


def check_agent_callback():
	"""Frappe Flow's daemon calls back (as Guest, authenticated by a shared secret) to run each tool
	of a run as the session's owner, so no request check sees those calls. Refuse the callback for
	a session whose owner isn't unrestricted: that stops runs already in flight, whatever started
	them (a chat, a trigger)."""
	if not clinic_companies():
		return
	args = frappe.local.form_dict
	method, _doc_method, functions = dispatch.resolve_request()
	names = (method, *(dispatch.qualified_name(fn) for fn in functions))
	if method != dispatch.UNRESOLVED and FLOW_CALLBACK not in names:
		return
	session = args.get("session_id")
	owner = frappe.db.get_value("Flow Session", session, "owner") if isinstance(session, str) else None
	if owner and not unrestricted(owner):
		frappe.throw(_("Flow isn't available for this account."), frappe.PermissionError)


def refuse_agent_records(doc, method=None):
	"""doc_events["*"] before_insert / validate: Frappe Flow records (sessions, runs, triggers,
	agents, ...) are created and changed only by unrestricted users, on every route (savedocs,
	REST, a trigger firing as its run_as). An enabled trigger may not run as anyone else, and a
	session may not be owned by anyone else. Switching a trigger off stays possible."""
	if doc.meta.module != FLOW_MODULE or not clinic_companies():
		return
	if not unrestricted(frappe.session.user):
		frappe.throw(_("Flow isn't available for this account."), frappe.PermissionError)
	if doc.doctype == "Flow Trigger" and doc.get("enabled"):
		account = doc.get("run_as") or doc.get("owner")
		if account and not unrestricted(account):
			frappe.throw(_("A Flow Trigger can run only as an unrestricted user."), frappe.PermissionError)
	if doc.doctype == "Flow Session" and doc.is_new() and doc.get("owner") and not unrestricted(doc.owner):
		frappe.throw(_("Flow isn't available for this account."), frappe.PermissionError)


def may_hold_flow_role(user: str, roles) -> bool:
	"""Only users of access class `all` may hold Flow's role on a site that hosts clinics."""
	if user == "Administrator" or not clinic_companies():
		return True
	return bool(set(roles) & SUPERUSER_ROLES) and not user_clinics(user)


def _flow_doctype(doctype) -> bool:
	if not isinstance(doctype, str) or not doctype:
		return False
	from frappe.modules.utils import load_doctype_module

	try:
		return load_doctype_module(doctype).__name__.startswith(AGENT_MODULES)
	except Exception:
		return False


def is_agent_interface_request() -> bool:
	path = "/" + frappe.local.request.path.strip("/")
	if any(path == p or path.startswith(p + "/") for p in AGENT_PATHS):
		return True
	args = frappe.local.form_dict
	method, doc_method, functions = dispatch.resolve_request()
	if dispatch.runs_from(method, functions, AGENT_PACKAGES):  # UNRESOLVED included
		return True
	# a Flow DocType's records and document methods
	doctypes = [args.get("dt"), args.get("doctype")]
	if doc_method:
		doctypes.append(doc_method.rsplit(".", 1)[0])
	parts = [p for p in path.split("/") if p]
	if parts[1:2] in (["v1"], ["v2"]):
		parts = parts[:1] + parts[2:]
	if parts[:2] in (["api", "resource"], ["api", "document"]) and len(parts) >= 3:
		doctypes.append(parts[2])
	for key in ("docs", "document"):
		value = args.get(key)
		if isinstance(value, str):
			try:
				value = json.loads(value)
			except ValueError:
				value = None
		if isinstance(value, dict):
			doctypes.append(value.get("doctype"))
	return any(_flow_doctype(dt) for dt in doctypes)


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


def _filter_values(filters) -> dict:
	"""Plain `field: value` pairs from a filters argument (JSON string, dict, or list of lists)."""
	if isinstance(filters, str):
		try:
			filters = json.loads(filters)
		except ValueError:
			return {}
	values = {}
	if isinstance(filters, dict):
		for field, value in filters.items():
			if isinstance(value, list | tuple) and len(value) == 2 and value[0] in ("=", "in"):
				value = value[1]
			values[field] = value
	elif isinstance(filters, list):
		for f in filters:
			if isinstance(f, list | tuple) and len(f) >= 3 and f[-2] in ("=", "in"):
				values[f[-3]] = f[-1]
	return values


def _scalars(value) -> list:
	return [v for v in (value if isinstance(value, list | tuple) else [value]) if isinstance(v, str) and v]


def named_records(request_args) -> list[tuple[str, str]]:
	"""(doctype, name) pairs a request names, at top level and inside its `filters`."""
	refs = []
	for source in (request_args, _filter_values(request_args.get("filters"))):
		for param, doctype in {**ARGUMENT_DOCTYPES, "company": "Company"}.items():
			refs += [(doctype, v) for v in _scalars(source.get(param))]
		refs += [(source.get(dt), source.get(dn)) for dt, dn in DOCTYPE_NAME_ARGUMENTS]
	return [(dt, dn) for dt, dn in refs if isinstance(dt, str) and isinstance(dn, str) and dt and dn]


def check_arguments(clinic: str, request_args=None):
	from clinic_network.scope import company_of

	others = clinic_companies() - {clinic}
	form_dict = request_args if request_args is not None else frappe.local.form_dict
	for doctype, name in named_records(form_dict):
		if doctype == "Company":
			refused = _another_clinic(name, clinic, others)
		else:
			company = company_of(doctype, name)
			refused = bool(company) and company != clinic
		if refused:
			frappe.throw(_("This record belongs to another clinic."), frappe.PermissionError)


def _fold(name: str) -> str:
	return name.strip().casefold()


def _another_clinic(name: str, clinic: str, others) -> bool:
	"""Whether a Company named in a request is another clinic. The database compares names without
	case, accents or trailing spaces, so `harbour health ` finds Harbour Health there (review M7):
	compare the Company the database finds for the name, and the name ignoring case and spacing."""
	stored = frappe.db.get_value("Company", name, "name")
	if stored and stored != clinic and stored in others:
		return True
	return _fold(name) != _fold(clinic) and _fold(name) in {_fold(o) for o in others}


# --- guards on membership changes ----------------------------------------------------------------


def validate_user_permission(doc, method=None):
	"""A clinic member holds exactly one clinic and never superuser roles."""
	if doc.allow != "Company" or doc.for_value not in clinic_companies():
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
	if set(frappe.get_roles(doc.user)) & PLATFORM_STAFF_ROLES:
		frappe.throw(_("A clinic member can't hold a platform role."))
	if set(frappe.get_roles(doc.user)) & FLOW_ROLES:
		frappe.throw(_("A clinic member can't hold the Flow User role."))
	if set(frappe.get_roles(doc.user)) & SENDER_ROLES:
		frappe.throw(_("A clinic member can't hold the WhatsApp Manager role."))


def validate_patient_portal_user(doc, method=None):
	"""Patient.user_id makes a user a client of the patient's clinic: it may name only an existing
	account, by its exact name, that belongs to no other clinic and holds no staff, platform or
	superuser role (research R2). An address with no account is refused for every caller: stored, it
	would claim the address for this clinic before its owner joins any (post-merge review of PR #47,
	H1). A clinic member never reaches the answers below for another clinic's or a platform account:
	`user_links.has_permission` refuses every user outside their clinic first, with one answer."""
	if not doc.get("user_id") or not doc.has_value_changed("user_id") or not clinic_companies():
		return
	user = doc.user_id
	if frappe.db.get_value("User", user, "name") != user:
		frappe.throw(_("{0} isn't the name of an account.").format(user), frappe.PermissionError)
	refused = PLATFORM_STAFF_ROLES | SUPERUSER_ROLES | SENDER_ROLES
	if user in ("Administrator", "Guest") or set(frappe.get_roles(user)) & refused:
		frappe.throw(_("{0} can't be a portal client.").format(user), frappe.PermissionError)
	staff_of = set(
		frappe.get_all("User Permission", filters={"user": user, "allow": "Company"}, pluck="for_value")
	)
	if staff_of & clinic_companies() or user_clinics(user) - {doc.get("company")}:
		frappe.throw(
			_("{0} belongs to another clinic or is clinic staff.").format(user), frappe.PermissionError
		)


def refuse_clinic_company_rename(doc, method=None, *args, **kwargs):
	"""The Company name is bound into each clinic's encrypted values; renaming would orphan them."""
	if frappe.db.exists("Clinic Account", {"company": doc.name}):
		frappe.throw(_("A clinic's Company can't be renamed."))


def validate_user_roles(doc, method=None):
	if doc.name in ("Administrator", "Guest"):
		return
	roles = {r.role for r in doc.get("roles", [])}
	# new users too: a role given at creation would otherwise skip this
	if roles & FLOW_ROLES and not may_hold_flow_role(doc.name, roles):
		frappe.throw(
			_("Only unrestricted users can hold the Flow User role on a site that hosts clinics."),
			frappe.PermissionError,
		)
	if doc.is_new():
		return
	if roles & SUPERUSER_ROLES and user_clinics(doc.name):
		frappe.throw(_("A clinic member can't hold the System Manager role."))
	if roles & PLATFORM_STAFF_ROLES and user_clinics(doc.name):
		frappe.throw(_("A clinic member can't hold a platform role."))
	if roles & SENDER_ROLES and user_clinics(doc.name):
		frappe.throw(_("A clinic member can't hold the WhatsApp Manager role."))
