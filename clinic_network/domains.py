"""Clinic domains: platform subdomains and clinics' own domains (spec 3.1, 12 Phase 2;
specs/003-provisioning/contracts/provisioning.md).

A clinic admin adds a domain, publishes a TXT record and the platform verifies it, requests a
certificate through the TLS adapter (`clinic_tls_issuer` hook) and, once TLS is active, makes it
the clinic's primary domain. Resolution of hosts to clinics stays in tenancy.py.
"""

import hashlib
import hmac
import ipaddress
import re

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_datetime, now_datetime

from clinic_network import api, crypto, lifecycle, tenancy

SETTINGS = "Clinic Provisioning Settings"
CLINIC_ADMIN = "Clinic Admin"
PLATFORM_ADMIN_ROLES = ("Platform Admin", "System Manager")
TXT_PREFIX = "_clinic-verify."
TOKEN_PREFIX = "clinic-verify="
TLS_PENDING, TLS_ACTIVE, TLS_FAILED = "Pending", "Active", "Failed"
TLS_STATUSES = (TLS_PENDING, TLS_ACTIVE, TLS_FAILED)

# Labels a clinic can't take as <label>.<platform domain> (operations, mail, auth, look-alikes).
RESERVED_SLUGS = frozenset(
	"""
	about abuse account accounts admin administrator api app apps assets auth autoconfig autodiscover
	billing blog cdn clinic clinics cpanel dashboard demo desk dev directory dns docs email files ftp
	help home hostmaster imap info login logout mail mx ns ns1 ns2 portal postmaster platform pop pop3
	private public root security signup sign-up smtp ssl static status staging support system test
	webmail webmaster www www1 www2
	""".split()
)

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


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
	return all(_LABEL.match(label) for label in labels) and not labels[-1].isdigit()


def validate_hostname(domain: str) -> None:
	if not is_hostname(domain):
		frappe.throw(_("Enter a host name such as www.your-clinic.com."))


def settings():
	return frappe.get_cached_doc(SETTINGS)


def platform_domain() -> str:
	return normalise(settings().platform_domain or "")


def is_reserved(label: str) -> bool:
	extra = {line.strip().lower() for line in (settings().reserved_slugs or "").splitlines() if line.strip()}
	return label in RESERVED_SLUGS or label in extra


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
	if label is not None and is_reserved(label):
		frappe.throw(_("{0} is reserved.").format(doc.domain))
	if not doc.is_new() and doc.has_value_changed("company"):
		frappe.throw(_("A domain can't move to another clinic."))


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
	except dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers, dns.exception.Timeout:
		return []
	return [b"".join(r.strings).decode(errors="replace") for r in answers]


def verify(doc) -> bool:
	"""Mark the domain verified if its TXT record holds the clinic's token; then request TLS."""
	if doc.dns_verified:
		return True
	expected = verification_token(doc.company, doc.domain)
	if expected not in {value.strip() for value in txt_records(txt_name(doc.domain))}:
		return False
	doc.dns_verified = 1
	doc.tls_status = TLS_PENDING
	_save(doc)
	frappe.enqueue(
		"clinic_network.domains.request_certificate",
		domain=doc.domain,
		enqueue_after_commit=True,
		job_id=f"clinic-tls-{doc.domain}",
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


def _own_domain(domain: str, company: str):
	domain = normalise(domain)
	if not domain or frappe.db.get_value("Clinic Domain", domain, "company") != company:
		frappe.throw(_("Domain {0} not found.").format(domain), frappe.DoesNotExistError)
	return frappe.get_doc("Clinic Domain", domain)


def _describe(doc) -> dict:
	info = {
		"domain": doc.domain,
		"is_primary": doc.is_primary,
		"dns_verified": doc.dns_verified,
		"tls_status": doc.tls_status,
	}
	if not doc.dns_verified:
		info.update(txt_name=txt_name(doc.domain), txt_value=verification_token(doc.company, doc.domain))
	return info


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
	doc = frappe.get_doc(
		{
			"doctype": "Clinic Domain",
			"domain": domain,
			"company": company,
			"is_primary": 0,
			"dns_verified": 0,
			"tls_status": TLS_PENDING,
		}
	)
	# A clinic admin adds a platform record for their own clinic (company from current_clinic()).
	doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return _describe(doc)


@frappe.whitelist()
def list_domains() -> list[dict]:
	company = _clinic_admin()
	names = frappe.get_all(
		"Clinic Domain", filters={"company": company}, pluck="name", order_by="is_primary desc, name asc"
	)
	return [_describe(frappe.get_doc("Clinic Domain", name)) for name in names]


@frappe.whitelist(methods=["POST"])
def check_domain(domain: str) -> dict:
	company = _clinic_admin()
	doc = _own_domain(domain, company)
	verify(doc)
	return _describe(doc)


@frappe.whitelist(methods=["POST"])
def remove_domain(domain: str) -> None:
	company = _clinic_admin()
	_require_write(company)
	doc = _own_domain(domain, company)
	if doc.is_primary or platform_label(doc.domain) is not None:
		frappe.throw(_("The clinic's primary domain and its platform address can't be removed."))
	# The clinic admin removes their own clinic's domain (checked above).
	doc.delete(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


@frappe.whitelist(methods=["POST"])
def set_tls_status(domain: str, status: str) -> None:
	"""Platform Admin: record a certificate installed by hand (the default issuer's path)."""
	frappe.only_for(PLATFORM_ADMIN_ROLES)
	if status not in TLS_STATUSES:
		frappe.throw(_("Unknown TLS status {0}").format(status))
	doc = frappe.get_doc("Clinic Domain", normalise(domain))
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


def _record_tls(doc, status: str) -> None:
	"""Active makes the domain the clinic's primary (spec 3.1)."""
	if status == TLS_ACTIVE and not doc.is_primary:
		for name in frappe.get_all(
			"Clinic Domain",
			filters={"company": doc.company, "is_primary": 1, "name": ["!=", doc.name]},
			pluck="name",
		):
			previous = frappe.get_doc("Clinic Domain", name)
			previous.is_primary = 0
			_save(previous)
		doc.is_primary = 1
	doc.tls_status = status
	_save(doc)


# --- hourly job ------------------------------------------------------------------------------------


def verify_pending() -> None:
	"""Check unverified custom domains; remove claims older than domain_claim_days so nobody can
	squat a domain they can't verify. Each domain is committed on its own."""
	cutoff = add_days(now_datetime(), -(cint(settings().domain_claim_days) or 7))
	for row in frappe.get_all("Clinic Domain", filters={"dns_verified": 0}, fields=["name", "creation"]):
		if platform_label(row.name) is not None:
			continue  # platform subdomains are provisioned verified; a person handles any other
		savepoint = f"clinic_domain_{frappe.generate_hash(length=10)}"
		frappe.db.savepoint(savepoint)
		try:
			if get_datetime(row.creation) < cutoff:
				frappe.delete_doc("Clinic Domain", row.name)
			else:
				verify(frappe.get_doc("Clinic Domain", row.name))
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(
				title=f"Clinic domain: check failed for {row.name}",
				reference_doctype="Clinic Domain",
				reference_name=row.name,
			)
		_commit()


# --- internals -------------------------------------------------------------------------------------


def _save(doc) -> None:
	# A platform record changed for a verified reason (DNS token, certificate) on behalf of the
	# clinic admin who asked or the scheduler.
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _commit() -> None:
	# Scheduler only: one domain per transaction, so one bad domain doesn't undo the others.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def notify_platform_admins(subject: str, doctype: str, name: str) -> None:
	users = frappe.get_all(
		"Has Role", filters={"role": "Platform Admin", "parenttype": "User"}, pluck="parent"
	)
	for user in set(users):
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
		# An in-app alert addressed to a platform admin; the job may run as the user who queued it.
		log.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
