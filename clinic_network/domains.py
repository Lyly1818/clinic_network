"""Clinic domains: platform subdomains and clinics' own domains (spec 3.1, 12 Phase 2;
specs/003-provisioning/contracts/provisioning.md).

A clinic admin claims a domain (Clinic Domain Claim) and publishes a TXT record. The first clinic
whose record verifies gets the Clinic Domain; the platform then requests a certificate through the
TLS adapter (`clinic_tls_issuer` hook) and, once TLS is active, makes it the clinic's primary
domain. Verified domains are re-checked daily. Resolution of hosts to clinics stays in tenancy.py.
"""

import hashlib
import hmac
import ipaddress
import re
import time

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime

from clinic_network import api, crypto, lifecycle, tenancy

SETTINGS = "Clinic Provisioning Settings"
CLAIM = "Clinic Domain Claim"
CLINIC_ADMIN = "Clinic Admin"
PLATFORM_ADMIN_ROLES = ("Platform Admin", "System Manager")
TXT_PREFIX = "_clinic-verify."
TOKEN_PREFIX = "clinic-verify="
TLS_PENDING, TLS_ACTIVE, TLS_FAILED = "Pending", "Active", "Failed"
TLS_STATUSES = (TLS_PENDING, TLS_ACTIVE, TLS_FAILED)
CLAIM_PENDING, CLAIM_VERIFIED = "Pending", "Verified"

PENDING_CLAIMS_PER_CLINIC = 5
CHECKS_PER_HOUR = 30  # check_domain, per user
JOB_BUDGET_SECONDS = 240  # hourly job; the rest waits for the next run (oldest checked first)
RECHECK_FAILURES = 3  # a verified domain is withdrawn after this many failed daily re-checks...
RECHECK_GRACE_HOURS = 72  # ...spanning at least this long
UNREACHABLE_DAYS = 14  # ...or when its DNS has given no answer at all for this long (lame delegation)

# Labels a clinic can't take as <label>.<platform domain>: operations, mail and autoconfiguration
# names (mta-sts, autodiscover, wpad, ...), auth and payment look-alikes.
RESERVED_SLUGS = frozenset(
	"""
	about abuse account accounts admin administrator api app apps assets auth autoconfig autodiscover
	billing blog cdn clinic clinics cpanel dashboard demo desk dev directory dns docs email
	enterpriseenrollment enterpriseregistration files ftp help home hostmaster id imap info isatap
	localhost login logout lyncdiscover m mail mta-sts mx ns ns1 ns2 oauth openpgpkey pay payments
	platform pop pop3 portal postmaster private public root security signup sign-up sip smtp sso ssl
	staging static status support system test web webmail webmaster wpad www www1 www2
	""".split()
)

_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


class DnsLookupFailed(Exception):
	"""The lookup gave no answer either way (timeout, no name server): not evidence that a record
	is missing. A `clinic_dns_resolver` hook may raise it too."""


# --- host names ------------------------------------------------------------------------------------


def normalise(domain: str | None) -> str:
	return tenancy.normalise_host(domain)


def is_hostname(domain: str) -> bool:
	"""A DNS host name of at least two labels; never an IP address."""
	if not domain or len(domain) > 253 or "." not in domain:
		return False
	try:
		ipaddress.ip_address(domain.strip("[]"))
		return False
	except ValueError:
		pass
	labels = domain.split(".")
	return all(_LABEL.fullmatch(label) for label in labels) and not labels[-1].isdigit()


def validate_hostname(domain: str) -> None:
	# The message never repeats the input: it may be markup, and messages render as HTML.
	if not is_hostname(domain):
		frappe.throw(_("Enter a host name such as www.your-clinic.com."))


def settings():
	return frappe.get_cached_doc(SETTINGS)


def platform_domain() -> str:
	return normalise(settings().platform_domain or "")


def brand_names() -> list[str]:
	return [line.strip() for line in (settings().brand_names or "").splitlines() if line.strip()]


def is_reserved(label: str) -> bool:
	extra = {line.strip().lower() for line in (settings().reserved_slugs or "").splitlines() if line.strip()}
	brands = {re.sub(r"[^a-z0-9-]", "", brand.lower()) for brand in brand_names()}
	return label in RESERVED_SLUGS or label in extra or label in brands


def platform_label(domain: str) -> str | None:
	"""The label directly under the platform domain (`www` for a.www.<platform>), or None."""
	base = platform_domain()
	if not base or not domain.endswith("." + base):
		return None
	return domain[: -len(base) - 1].rsplit(".", 1)[-1]


def validate_clinic_domain(doc) -> None:
	"""Clinic Domain validate: guards that hold for every user, Platform Admin included."""
	validate_hostname(doc.domain)
	base = platform_domain()
	if base and doc.domain == base:
		frappe.throw(_("The platform's own domain can't belong to a clinic."))
	label = platform_label(doc.domain)
	# on insert only: a label reserved later mustn't break saving an existing clinic's domain
	if doc.is_new() and label is not None and is_reserved(label):
		frappe.throw(_("{0} is reserved.").format(doc.domain))
	if not doc.is_new() and doc.has_value_changed("company"):
		frappe.throw(_("A domain can't move to another clinic."))
	if not doc.is_new() and doc.has_value_changed("domain"):
		# hosts resolve by this field: an edit would skip the checks above, made on insert
		frappe.throw(_("A domain can't be renamed. Remove it and add the new one."))


# --- verification tokens and DNS -------------------------------------------------------------------


def txt_name(domain: str) -> str:
	return TXT_PREFIX + normalise(domain)


def verification_token(company: str, domain: str) -> str:
	"""Derived from the master key, the clinic and the domain: never stored, and another clinic's
	token for the same domain never matches."""
	key = crypto.derived_key("clinic-domain-verification")
	digest = hmac.new(key, f"{company}\n{normalise(domain)}".encode(), hashlib.sha256).hexdigest()
	return TOKEN_PREFIX + digest[:32]


def txt_records(name: str) -> list[str]:
	"""TXT values at `name`: the last `clinic_dns_resolver` hook, or dnspython."""
	if resolver := frappe.get_hooks("clinic_dns_resolver"):
		return list(frappe.get_attr(resolver[-1])(name))
	import dns.exception
	import dns.resolver

	try:
		answers = dns.resolver.resolve(name, "TXT", lifetime=5)
	except dns.resolver.NXDOMAIN, dns.resolver.NoAnswer:
		return []
	except (dns.resolver.NoNameservers, dns.exception.Timeout) as e:
		raise DnsLookupFailed(name) from e
	return [b"".join(r.strings).decode(errors="replace") for r in answers]


def _record_published(company: str, domain: str) -> bool:
	expected = verification_token(company, domain)
	return expected in {value.strip() for value in txt_records(txt_name(domain))}


def verify_claim(claim) -> bool:
	"""Check a pending claim's TXT record. The first clinic to verify gets the Clinic Domain; the
	other clinics' pending claims on it are removed."""
	if claim.status == CLAIM_VERIFIED:
		return True
	claim.last_checked_on = now_datetime()
	try:
		published = _record_published(claim.company, claim.domain)
	except DnsLookupFailed:
		published = False  # checked again by the hourly job
	if not published:
		_save(claim)
		return False
	if frappe.db.exists("Clinic Domain", claim.domain):
		frappe.throw(_("{0} is already in use.").format(claim.domain))
	domain = frappe.get_doc(
		{
			"doctype": "Clinic Domain",
			"domain": claim.domain,
			"company": claim.company,
			"is_primary": 0,
			"dns_verified": 1,
			"tls_status": TLS_PENDING,
		}
	)
	# The TXT record proves the clinic controls the domain; the name is unique, so the first wins.
	domain.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	claim.update({"status": CLAIM_VERIFIED, "failures": 0, "failing_since": None})
	_save(claim)
	for other in frappe.get_all(
		CLAIM, filters={"domain": claim.domain, "name": ["!=", claim.name]}, pluck="name"
	):
		_delete(CLAIM, other)
	frappe.enqueue(
		"clinic_network.domains.request_certificate",
		domain=claim.domain,
		enqueue_after_commit=True,
		job_id=f"clinic-tls-{claim.domain}",
		deduplicate=True,
	)
	return True


# --- clinic admin endpoints (the clinic comes from api.current_clinic(), never an argument) ------


def _clinic_admin() -> str:
	company = api.current_clinic()
	user = frappe.session.user
	if not company or CLINIC_ADMIN not in frappe.get_roles(user) or tenancy.user_clinics(user) != {company}:
		frappe.throw(_("Only the clinic's administrator can manage its domains."), frappe.PermissionError)
	return company


def _require_write(company: str) -> None:
	if not lifecycle.can(company, "write"):
		frappe.throw(_("The clinic can't change its domains in its current status."), frappe.PermissionError)


def _not_found():
	frappe.throw(_("Domain not found."), frappe.DoesNotExistError)


def _own(domain: str, company: str):
	"""(claim or None, Clinic Domain or None) of the clinic for `domain`; not found otherwise."""
	domain = normalise(domain)
	validate_hostname(domain)
	claim = frappe.db.get_value(CLAIM, {"company": company, "domain": domain}, "name")
	verified = frappe.db.get_value("Clinic Domain", {"name": domain, "company": company}, "name")
	if not claim and not verified:
		_not_found()
	return (
		frappe.get_doc(CLAIM, claim) if claim else None,
		frappe.get_doc("Clinic Domain", verified) if verified else None,
	)


def _describe_domain(doc) -> dict:
	return {
		"domain": doc.domain,
		"is_primary": doc.is_primary,
		"dns_verified": doc.dns_verified,
		"tls_status": doc.tls_status,
	}


def _describe_claim(claim) -> dict:
	return {
		"domain": claim.domain,
		"is_primary": 0,
		"dns_verified": 0,
		"tls_status": TLS_PENDING,
		"txt_name": txt_name(claim.domain),
		"txt_value": verification_token(claim.company, claim.domain),
		"note": _(
			"Keep this record published: it is checked every day, and the domain is removed if it disappears."
		),
	}


@frappe.whitelist(methods=["POST"])
def add_domain(domain: str) -> dict:
	company = _clinic_admin()
	_require_write(company)
	domain = normalise(domain)
	validate_hostname(domain)
	base = platform_domain()
	if base and (domain == base or domain.endswith("." + base)):
		frappe.throw(_("Addresses under {0} are given at signup.").format(base))
	if frappe.db.exists("Clinic Domain", domain):
		frappe.throw(_("{0} is already in use.").format(domain))
	if frappe.db.exists(CLAIM, {"company": company, "domain": domain}):
		frappe.throw(_("{0} is already added; publish its TXT record and check it.").format(domain))
	if frappe.db.count(CLAIM, {"company": company, "status": CLAIM_PENDING}) >= PENDING_CLAIMS_PER_CLINIC:
		frappe.throw(_("Verify or remove a pending domain before adding another."))
	claim = frappe.get_doc({"doctype": CLAIM, "company": company, "domain": domain, "status": CLAIM_PENDING})
	# A clinic admin claims a domain for their own clinic (company from current_clinic()).
	claim.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return _describe_claim(claim)


@frappe.whitelist()
def list_domains() -> list[dict]:
	company = _clinic_admin()
	domains = frappe.get_all(
		"Clinic Domain", filters={"company": company}, pluck="name", order_by="is_primary desc, name asc"
	)
	pending = frappe.get_all(
		CLAIM, filters={"company": company, "status": CLAIM_PENDING}, pluck="name", order_by="domain asc"
	)
	return [_describe_domain(frappe.get_doc("Clinic Domain", name)) for name in domains] + [
		_describe_claim(frappe.get_doc(CLAIM, name)) for name in pending
	]


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=CHECKS_PER_HOUR, seconds=60 * 60, user_based=True)
def check_domain(domain: str) -> dict:
	company = _clinic_admin()
	_require_write(company)
	claim, verified = _own(domain, company)
	if claim and claim.status == CLAIM_PENDING:
		verify_claim(claim)
		verified = frappe.get_doc("Clinic Domain", claim.domain) if claim.status == CLAIM_VERIFIED else None
	return _describe_domain(verified) if verified else _describe_claim(claim)


@frappe.whitelist(methods=["POST"])
def remove_domain(domain: str) -> None:
	company = _clinic_admin()
	_require_write(company)
	claim, verified = _own(domain, company)
	if verified and (verified.is_primary or platform_label(verified.domain) is not None):
		frappe.throw(_("The clinic's primary domain and its platform address can't be removed."))
	if verified:
		_delete("Clinic Domain", verified.name)
	if claim:
		_delete(CLAIM, claim.name)


@frappe.whitelist(methods=["POST"])
def set_tls_status(domain: str, status: str) -> None:
	"""Platform Admin: record a certificate installed by hand (the default issuer's path)."""
	frappe.only_for(PLATFORM_ADMIN_ROLES)
	if status not in TLS_STATUSES:
		frappe.throw(_("Unknown TLS status."))
	domain = normalise(domain)
	validate_hostname(domain)
	doc = frappe.get_doc("Clinic Domain", domain)
	if status == TLS_ACTIVE and not doc.dns_verified:
		frappe.throw(_("Verify the domain's DNS first."))
	_record_tls(doc, status)


# --- TLS adapter -----------------------------------------------------------------------------------


def manual_tls_issuer(domain: str) -> str:
	"""Default issuer: a person installs the certificate (spec 3.1) and records it with
	set_tls_status."""
	notify_platform_admins(
		_(
			"Certificate needed for {0}: run bench setup add-domain {0} --site <site>, bench setup nginx and"
			" bench setup lets-encrypt <site> --custom-domain {0}, then set its TLS status to Active."
		).format(domain),
		"Clinic Domain",
		domain,
	)
	return TLS_PENDING


def _issuer():
	hooks = frappe.get_hooks("clinic_tls_issuer")
	return frappe.get_attr(hooks[-1]) if hooks else manual_tls_issuer


def request_certificate(domain: str) -> None:
	"""Background job, queued once a custom domain's DNS is verified."""
	if not frappe.db.exists("Clinic Domain", domain):
		return
	doc = frappe.get_doc("Clinic Domain", domain)
	if not doc.dns_verified or doc.tls_status == TLS_ACTIVE:
		return
	try:
		status = _issuer()(doc.domain)
	except Exception:
		frappe.log_error(
			title=f"Clinic domain: certificate request failed for {domain}",
			reference_doctype="Clinic Domain",
			reference_name=domain,
		)
		status = TLS_FAILED
	if status not in TLS_STATUSES:
		status = TLS_FAILED
	_record_tls(doc, status)
	if status == TLS_FAILED:
		notify_platform_admins(
			_("The certificate for {0} could not be issued.").format(domain), "Clinic Domain", domain
		)


def _make_primary(doc) -> None:
	for name in frappe.get_all(
		"Clinic Domain",
		filters={"company": doc.company, "is_primary": 1, "name": ["!=", doc.name]},
		pluck="name",
	):
		previous = frappe.get_doc("Clinic Domain", name)
		previous.is_primary = 0
		_save(previous)
	doc.is_primary = 1
	_save(doc)


def _record_tls(doc, status: str) -> None:
	"""Active makes the domain the clinic's primary (spec 3.1)."""
	doc.tls_status = status
	if status == TLS_ACTIVE and not doc.is_primary:
		_make_primary(doc)
	else:
		_save(doc)


# --- scheduled jobs --------------------------------------------------------------------------------


def verify_pending() -> None:
	"""Hourly: check pending claims, oldest check first, within JOB_BUDGET_SECONDS; remove claims
	older than domain_claim_days. Each claim is committed on its own."""
	started = time.monotonic()
	cutoff = add_days(now_datetime(), -(cint(settings().domain_claim_days) or 7))
	claims = frappe.get_all(
		CLAIM,
		filters={"status": CLAIM_PENDING},
		fields=["name", "creation"],
		order_by="last_checked_on asc, creation asc",
	)
	for row in claims:
		if time.monotonic() - started > JOB_BUDGET_SECONDS:
			break
		if get_datetime(row.creation) < cutoff:
			_isolated(row.name, _delete, CLAIM, row.name)
		else:
			_isolated(row.name, lambda name: verify_claim(frappe.get_doc(CLAIM, name)), row.name)


def recheck_verified() -> None:
	"""Daily: a verified custom domain whose TXT record is gone RECHECK_FAILURES times over at least
	RECHECK_GRACE_HOURS, or whose DNS gives no answer at all for UNREACHABLE_DAYS, is withdrawn
	(ownership can lapse); the platform subdomain becomes primary again and the clinic is told."""
	started = time.monotonic()
	control = {}

	def platform_dns_answers() -> bool:
		if "answers" not in control:  # one control lookup per run, and only if a domain needs it
			control["answers"] = _control_lookup()
		return control["answers"]

	for name in frappe.get_all(
		CLAIM, filters={"status": CLAIM_VERIFIED}, pluck="name", order_by="last_checked_on asc"
	):
		if time.monotonic() - started > JOB_BUDGET_SECONDS:
			break
		_isolated(name, _recheck, name, platform_dns_answers)


def _control_lookup() -> bool:
	"""Whether the platform's own resolver works right now: a lookup of the platform domain comes
	back, with records or with a definite "none". If it doesn't, a failed lookup of a clinic's
	domain says nothing about that domain."""
	base = platform_domain()
	if not base:
		return False
	try:
		txt_records(base)
	except DnsLookupFailed:
		return False
	return True


def _recheck(name: str, platform_dns_answers) -> None:
	claim = frappe.get_doc(CLAIM, name)
	now = now_datetime()
	claim.last_checked_on = now
	try:
		published = _record_published(claim.company, claim.domain)
	except DnsLookupFailed:
		# A DNS outage is not a missing record: it doesn't count against the domain, unless its DNS
		# stays unanswerable for UNREACHABLE_DAYS (lame delegation, SERVFAIL: the domain is gone)
		# while the platform's own resolver works. An outage on our side counts for nothing: it
		# would otherwise withdraw every clinic's domain at once.
		if not platform_dns_answers():
			_save(claim)
			return
		claim.unreachable_since = claim.unreachable_since or now
		if get_datetime(claim.unreachable_since) <= add_days(now, -UNREACHABLE_DAYS):
			_withdraw(claim, unreachable=True)
		else:
			_save(claim)
		return
	claim.unreachable_since = None
	if published:
		claim.update({"failures": 0, "failing_since": None})
		_save(claim)
		return
	claim.failures = cint(claim.failures) + 1
	claim.failing_since = claim.failing_since or now
	grace_over = get_datetime(claim.failing_since) <= add_to_date(now, hours=-RECHECK_GRACE_HOURS)
	if claim.failures < RECHECK_FAILURES or not grace_over:
		_save(claim)
		return
	_withdraw(claim)


def _withdraw(claim, unreachable: bool = False) -> None:
	held = frappe.db.exists("Clinic Domain", {"name": claim.domain, "company": claim.company})
	others = frappe.get_all(
		"Clinic Domain",
		filters={"company": claim.company, "dns_verified": 1, "name": ["!=", claim.domain]},
		limit=1,
	)
	if held and not others:
		# The clinic's only domain (a clinic set up by hand): withdrawing it would take the clinic
		# offline. Keep it, start the count again, and leave it to a person.
		claim.update({"failures": 0, "failing_since": None, "unreachable_since": None})
		_save(claim)
		notify_platform_admins(
			_(
				"{0} no longer verifies, but it is the only domain of {1}: it was kept so the clinic stays"
				" reachable. Please contact the clinic."
			).format(claim.domain, claim.company),
			"Company",
			claim.company,
		)
		return
	if held:
		was_primary = frappe.db.get_value("Clinic Domain", claim.domain, "is_primary")
		_delete("Clinic Domain", claim.domain)
		if was_primary and (subdomain := _primary_after_withdrawal(claim.company)):
			_make_primary(frappe.get_doc("Clinic Domain", subdomain))
	_delete(CLAIM, claim.name)
	notify_platform_admins(
		_("{0} was withdrawn from {1}: remove its nginx entry and certificate.").format(
			claim.domain, claim.company
		),
		"Company",
		claim.company,
	)
	if unreachable:
		reason = _("{0} was removed from your clinic: its DNS no longer answers.")
	else:
		reason = _("{0} was removed from your clinic: its verification record is no longer published.")
	notify_clinic_admins(claim.company, reason.format(claim.domain))


def _primary_after_withdrawal(company: str) -> str | None:
	"""Which domain becomes primary again when the clinic's own primary domain is withdrawn: its
	platform subdomain, or (a clinic set up by hand) its oldest other verified domain.

	Only for that. Never use it to build a link that carries a secret: it can return a clinic's
	own domain, whose DNS is in other hands."""
	names = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="name",
		order_by="creation asc",
	)
	return next((n for n in names if platform_label(n) is not None), names[0] if names else None)


def _isolated(name: str, fn, *args) -> None:
	savepoint = f"clinic_domain_{frappe.generate_hash(length=10)}"
	frappe.db.savepoint(savepoint)
	try:
		fn(*args)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(
			title=f"Clinic domain: check failed for {name}", reference_doctype=CLAIM, reference_name=name
		)
	_commit()


# --- internals -------------------------------------------------------------------------------------


def _save(doc) -> None:
	# A platform record changed for a verified reason (DNS token, certificate) on behalf of the
	# clinic admin who asked or the scheduler.
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _delete(doctype: str, name: str) -> None:
	# Callers check the record is the clinic admin's own, or run as the scheduler.
	doc = frappe.get_doc(doctype, name)
	doc.delete(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _commit() -> None:
	# Scheduler only: one domain per transaction, so one bad domain doesn't undo the others.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def _notify(users, subject: str, doctype: str, name: str) -> None:
	for user in sorted(set(users)):
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		log = frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": doctype,
				"document_name": name,
				"subject": subject,
			}
		)
		# An in-app alert to a platform or clinic admin; the job may run as the user who queued it.
		log.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def notify_platform_admins(subject: str, doctype: str, name: str) -> None:
	users = frappe.get_all(
		"Has Role", filters={"role": "Platform Admin", "parenttype": "User"}, pluck="parent"
	)
	_notify(users, subject, doctype, name)


def notify_clinic_admins(company: str, subject: str) -> None:
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user"
	)
	admins = frappe.get_all(
		"Has Role",
		filters={"role": CLINIC_ADMIN, "parenttype": "User", "parent": ["in", members or [""]]},
		pluck="parent",
	)
	contact = frappe.db.get_value("Clinic Account", {"company": company}, "primary_contact")
	_notify(admins + ([contact] if contact else []), subject, "Company", company)
