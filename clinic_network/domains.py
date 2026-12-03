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
import unicodedata
from email.utils import parseaddr

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime

from clinic_network import api, crypto, lifecycle, sessions, tenancy, transaction

SETTINGS = "Clinic Provisioning Settings"
CLAIM = "Clinic Domain Claim"
RESET_HOLD = "Clinic Reset Hold"
INVITE = "Clinic Staff Invite"
SIGNUP = "Clinic Signup"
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
ONLY_DOMAIN_GRACE_DAYS = 7  # a clinic's only verified domain is kept this much longer, then withdrawn too
HAND_SET_NOTICE_DAYS = 14  # a domain created by hand is checked from this long after it got its claim
MEMBER_CHUNK = 500  # members per statement when a clinic's access is ended
# Names outside the platform that the control lookup tries (IANA's own; any one answering is enough)
CONTROL_NAMES = ("example.com", "iana.org")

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


def on_domain(address: str | None, domain: str) -> bool:
	"""Whether an email address's mailbox is on `domain` or on a subdomain of it."""
	host = normalise(parseaddr(address or "")[1].rsplit("@", 1)[-1])
	return host == domain or host.endswith("." + domain)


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


def platform_subdomain(company: str) -> str | None:
	"""The clinic's verified `<label>.<platform domain>` (its oldest), or None: no platform domain
	set, or a clinic without one. A direct child only: the wildcard DNS record and certificate
	cover nothing deeper, so a hand-created `x.<label>.<platform domain>` is not one.

	The one rule for it: links that carry a secret go only there (`passwords.platform_subdomain`),
	and it is what becomes primary when a clinic's own domain is withdrawn."""
	base = platform_domain()
	if not base:
		return None
	names = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="domain",
		order_by="creation asc",
	)
	for domain in (normalise(name) for name in names):
		label = platform_label(domain)
		if label and domain == f"{label}.{base}":
			return domain
	return None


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
	# Archived is final (purged, or about to be): nothing gives the clinic a host again, so none of
	# its domains is created verified or becomes verified. Nor does it get a new domain of its own,
	# unverified either: once the clinic is purged nothing would remove the row, and a domain that
	# has a Clinic Domain verifies for no other clinic. An unverified address under the platform
	# domain is no clinic's to claim: the purge keeps the clinic's that way, and a move of the
	# platform domain inserts it.
	gains_a_host = doc.dns_verified and (doc.is_new() or doc.has_value_changed("dns_verified"))
	new_own_domain = doc.is_new() and label is None
	if (gains_a_host or new_own_domain) and lifecycle.status_of(doc.company) == lifecycle.ARCHIVED:
		if gains_a_host:
			frappe.throw(_("{0} is archived: it can't be given a verified domain.").format(doc.company))
		frappe.throw(_("{0} is archived: it can't be given a new domain.").format(doc.company))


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
	"""TXT values at `name`: the last `clinic_dns_resolver` hook, or dnspython. A definite "no such
	name" or "no TXT record" is an empty list. Anything else that goes wrong, whatever the error,
	is DnsLookupFailed: an error nobody expected must not leave a domain trusted for ever."""
	if resolver := frappe.get_hooks("clinic_dns_resolver"):
		try:
			return list(frappe.get_attr(resolver[-1])(name))
		except DnsLookupFailed:
			raise
		except Exception as e:
			raise DnsLookupFailed(name) from e
	import dns.resolver

	try:
		answers = dns.resolver.resolve(name, "TXT", lifetime=5)
		return [b"".join(r.strings).decode(errors="replace") for r in answers]
	except dns.resolver.NXDOMAIN, dns.resolver.NoAnswer:
		return []
	except Exception as e:
		raise DnsLookupFailed(name) from e


def _record_published(company: str, domain: str) -> bool:
	expected = verification_token(company, domain)
	return expected in {value.strip() for value in txt_records(txt_name(domain))}


def verify_claim(claim) -> bool:
	"""Check a pending claim's TXT record. The first clinic to verify gets the Clinic Domain; the
	other clinics' pending claims on it are removed.

	Never for an Archived clinic: Archived is final (purged, or about to be), and a claim that
	verified would give the clinic a host again. Nothing is looked up; the claim expires like any
	pending one (`verify_pending`)."""
	if claim.status == CLAIM_VERIFIED:
		return True
	if lifecycle.status_of(claim.company) == lifecycle.ARCHIVED:
		return False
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
	# The claim first: a verified domain whose claim is still Pending is taken for one created by
	# hand (ensure_claim), with a notice period this clinic doesn't need.
	claim.update({"status": CLAIM_VERIFIED, "failures": 0, "failing_since": None})
	_save(claim)
	# The TXT record proves the clinic controls the domain; the name is unique, so the first wins.
	domain.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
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
	tenancy.only_platform(PLATFORM_ADMIN_ROLES)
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
	"""Whether the platform's own resolver works right now: a lookup of the platform domain and of
	at least one name outside it (CONTROL_NAMES) comes back, with records or with a definite
	"none". The platform's own name alone proves little: it can come from a local zone or a cache
	while the resolver reaches nothing else. If the resolver doesn't work, a failed lookup of a
	clinic's domain says nothing about that domain."""
	base = platform_domain()
	return bool(base) and _answers(base) and any(_answers(name) for name in CONTROL_NAMES)


def _answers(name: str) -> bool:
	try:
		txt_records(name)
	except DnsLookupFailed:
		return False
	return True


def _recheck(name: str, platform_dns_answers) -> None:
	claim = frappe.get_doc(CLAIM, name)
	was_failing = _failing(claim)
	now = now_datetime()
	in_notice = _in_notice(claim)
	long_ago = add_to_date(now, hours=-RECHECK_GRACE_HOURS)
	failed_for_long = bool(claim.withdrawal_due_since) or any(
		since and get_datetime(since) <= long_ago for since in (claim.failing_since, claim.unreachable_since)
	)
	claim.last_checked_on = now
	try:
		published = _record_published(claim.company, claim.domain)
	except DnsLookupFailed:
		# A DNS outage is not a missing record: it doesn't count against the domain, unless its DNS
		# stays unanswerable for UNREACHABLE_DAYS (lame delegation, SERVFAIL: the domain is gone)
		# while the platform's own resolver works. An outage on our side counts for nothing: it
		# would otherwise withdraw every clinic's domain at once.
		if in_notice or not platform_dns_answers():
			_save(claim)
			return
		claim.unreachable_since = claim.unreachable_since or now
		if not was_failing:
			_report_failing(claim)
		# Also in an only domain's last days: its record may be back, and a lookup that fails is no
		# evidence either way. Only the UNREACHABLE_DAYS, or a definite "no record", withdraw it.
		if get_datetime(claim.unreachable_since) <= add_days(now, -UNREACHABLE_DAYS):
			_withdraw(claim, unreachable=True)
		else:
			_save(claim)
		return
	claim.unreachable_since = None
	if published:
		# check_from: the record has been seen, so the domain is checked like any other from now on
		claim.update({"failures": 0, "failing_since": None, "withdrawal_due_since": None, "check_from": None})
		_save(claim)
		if failed_for_long:
			# The record's value is public (passive DNS): after days of failing, its reappearance
			# doesn't show who holds the domain. Its mail stays on hold until a person has looked.
			_hold_set_password_links(claim.domain, claim.company, _RECOVERED)
		return
	if in_notice:
		_save(claim)  # a domain created by hand: its clinic still has time to publish the record
		return
	claim.failures = cint(claim.failures) + 1
	claim.failing_since = claim.failing_since or now
	if not was_failing:
		_report_failing(claim)
	grace_over = get_datetime(claim.failing_since) <= add_to_date(now, hours=-RECHECK_GRACE_HOURS)
	# once an only domain's last days have begun (withdrawal_due_since), only its record ends them
	if (claim.failures >= RECHECK_FAILURES and grace_over) or claim.withdrawal_due_since:
		_withdraw(claim)
	else:
		_save(claim)


def _in_notice(claim) -> bool:
	"""A claim made for a domain created by hand, whose notice period (HAND_SET_NOTICE_DAYS) is
	still running: its clinic was never asked for a verification record before."""
	return bool(claim.check_from) and get_datetime(claim.check_from) > now_datetime()


def ensure_claim(domain) -> None:
	"""Clinic Domain.on_update, and the backfill patch: a clinic's own verified domain that has no
	Verified claim (a Platform Admin created it by hand) gets one, so the daily check, the suspect
	state, the mail hold and the withdrawal cover it like any claimed domain. A Pending claim of
	that clinic (it added the domain and couldn't publish the record) becomes that claim: left
	Pending it could never verify, since the domain is taken, and would expire.

	Its clinic never published a verification record, so nothing counts against the domain for
	HAND_SET_NOTICE_DAYS: no failure, no suspect state, no clock. The clinic's admins and the
	Platform Admins are told which record to publish by then.

	Not for an Archived clinic: nobody is left there to publish a record."""
	from clinic_network.clinic_network.doctype.clinic_domain_claim.clinic_domain_claim import claim_name

	if not domain.dns_verified or platform_label(domain.domain) is not None:
		return
	if lifecycle.status_of(domain.company) == lifecycle.ARCHIVED:
		return
	name = claim_name(domain.company, domain.domain)
	status = frappe.db.get_value(CLAIM, name, "status")
	if status == CLAIM_VERIFIED:
		return
	notice = {"status": CLAIM_VERIFIED, "check_from": add_days(now_datetime(), HAND_SET_NOTICE_DAYS)}
	if status:
		claim = frappe.get_doc(CLAIM, name)
		claim.update(notice)
		_save(claim)
	else:
		claim = frappe.get_doc(
			{"doctype": CLAIM, "domain": domain.domain, "company": domain.company, **notice}
		)
		# Whoever created the domain (a Platform Admin, a patch) doesn't create claims themselves.
		claim.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	# as when a claim verifies: the domain is taken, the other clinics' pending claims can't succeed
	pending = {"domain": domain.domain, "status": CLAIM_PENDING, "name": ["!=", claim.name]}
	for other in frappe.get_all(CLAIM, filters=pending, pluck="name"):
		_delete(CLAIM, other)
	_ask_for_the_record(claim)


def _ask_for_the_record(claim) -> None:
	record = _("a TXT record named {0} with the value {1}").format(
		txt_name(claim.domain), verification_token(claim.company, claim.domain)
	)
	notice = _(
		"{0} is your clinic's address without ever having been verified. In {1} days it starts being"
		" checked every day, like every clinic's own domain. Before then, publish {2} in its DNS and"
		" keep it there. Without that record, {0} stops being your clinic's address."
	).format(claim.domain, HAND_SET_NOTICE_DAYS, record)
	notify_clinic_admins(claim.company, notice)
	# Never to a mailbox on the domain itself: if it has already changed hands, whoever holds it now
	# would receive the value, publish it and be verified.
	recipients, withheld = _admin_mailboxes(claim.company, claim.domain)
	_email(recipients, _("Publish a verification record for {0}").format(claim.domain), notice, claim.company)
	told = _(
		"{0} of {1} was created by hand and has a claim now: it is checked like any clinic domain in"
		" {2} days. The clinic has to publish {3} before then."
	).format(claim.domain, claim.company, HAND_SET_NOTICE_DAYS, record)
	if not recipients:
		told += " " + _("None of the clinic's admins could be emailed: give the clinic the record yourself.")
	notify_platform_admins(told + _not_emailed(withheld, claim.domain), "Company", claim.company)


def _failing(claim) -> bool:
	return bool(claim.failing_since or claim.unreachable_since or claim.withdrawal_due_since)


def suspect_domains() -> set[str]:
	"""Clinics' own domains whose mail may be in other hands: verified domains that have stopped
	verifying (from the first failed daily check until they verify again) and domains withdrawn for
	it (Clinic Reset Hold, until a Platform Admin deletes it). No set-password link, invitation or
	activation mail goes to an address on one of them (`passwords.held_domain`): whoever receives
	that mail could take over the account, on any host where its user may sign in."""
	failing = frappe.get_all(
		CLAIM,
		filters={"status": CLAIM_VERIFIED},
		or_filters={
			"failing_since": ["is", "set"],
			"unreachable_since": ["is", "set"],
			"withdrawal_due_since": ["is", "set"],
		},
		pluck="domain",
	)
	return {*failing, *frappe.get_all(RESET_HOLD, pluck="name")}


def _users_on(domain: str) -> int:
	"""How many enabled users have their address on `domain` or a subdomain of it."""
	addresses = frappe.get_all(
		"User",
		filters={"enabled": 1},
		or_filters=[["email", "like", f"%@{domain}"], ["email", "like", f"%.{domain}"]],
		pluck="email",
	)
	return sum(on_domain(address, domain) for address in addresses)


def _addresses_on(doctype: str, domain: str, filters: dict, fields: list[str]) -> list:
	"""Rows of `doctype` matching `filters` whose `email` is on `domain` or a subdomain of it."""
	like = [["email", "like", f"%@{domain}"], ["email", "like", f"%.{domain}"]]
	rows = frappe.get_all(doctype, filters=filters, or_filters=like, fields=["email", *fields])
	return [row for row in rows if on_domain(row.email, domain)]  # `like` is only a first cut


def cancel_links(domain: str) -> int:
	"""Cancel the unused links already sent to mailboxes on `domain` or a subdomain of it, when it
	becomes one of suspect_domains(): pending staff invites (`token_hash`), new clinics' activation
	links (`activation_hash`) and Frappe set-password keys (`reset_password_key`), whichever clinic
	sent them. Using one is refused while the domain is held; without this, a link sent before the
	hold would work again once it ends, although the mailbox may have changed hands meanwhile.
	Statuses and expiry dates stay as they are (the clinic admin's list doesn't change); a resend
	after the hold sends a new link. Returns how many links were cancelled. Nothing is emailed."""
	cancelled = 0
	for row in _addresses_on(INVITE, domain, {"status": "Pending", "token_hash": ["is", "set"]}, ["name"]):
		frappe.db.set_value(INVITE, row.name, "token_hash", None, update_modified=False)
		cancelled += 1
	for row in _addresses_on(SIGNUP, domain, {"activation_hash": ["is", "set"]}, ["name"]):
		cleared = {"activation_hash": None, "activation_expires_on": None}
		frappe.db.set_value(SIGNUP, row.name, cleared, update_modified=False)
		cancelled += 1
	# disabled users too: one re-enabled after the hold would find their old key working
	for row in _addresses_on("User", domain, {"reset_password_key": ["is", "set"]}, ["name"]):
		frappe.db.set_value("User", row.name, "reset_password_key", None, update_modified=False)
		cancelled += 1
	return cancelled


def cancel_held_links(doc, method=None) -> None:
	"""Clinic Reset Hold.after_insert: however a hold is made (`_hold_set_password_links`, or by
	hand), the links already sent to its domain's mailboxes are cancelled. The count is left in
	the hold's flags for the Platform Admins' notice."""
	doc.flags.links_cancelled = cancel_links(doc.domain)


def _cancelled(count: int) -> str:
	if not count:
		return ""
	if count == 1:
		told = _(
			"1 link already sent to an address on it (a staff invitation, activation or set-password"
			" link) was cancelled: a new one can be sent once the hold ends."
		)
	else:
		told = _(
			"{0} links already sent to addresses on it (staff invitations, activation and set-password"
			" links) were cancelled: new ones can be sent once the hold ends."
		).format(count)
	return " " + told


def _report_failing(claim) -> None:
	"""The first failed check of a verified domain: from now on it is one of suspect_domains(). The
	links already sent to its mailboxes are cancelled, also when no user is on it yet (a pending
	invite or a new clinic's admin has none)."""
	cancelled = cancel_links(claim.domain)
	on_hold = _users_on(claim.domain)
	if not (on_hold or cancelled):
		return
	if on_hold:
		told = _(
			"{0} ({1}) stopped verifying. Until it verifies again, no set-password link, invitation or"
			" activation mail goes to the {2} users whose address is on it."
		).format(claim.domain, claim.company, on_hold)
	else:  # only links were sent to it: no user has an address on it yet
		told = _(
			"{0} ({1}) stopped verifying. Until it verifies again, no invitation or activation mail"
			" goes to addresses on it."
		).format(claim.domain, claim.company)
	notify_platform_admins(
		told + _cancelled(cancelled) + " " + _("If the domain has changed hands, change those addresses."),
		"Company",
		claim.company,
	)


def _withdraw(claim, unreachable: bool = False) -> None:
	held = frappe.db.exists("Clinic Domain", {"name": claim.domain, "company": claim.company})
	# Another address of the clinic: its platform subdomain, or another domain of its own. Not a
	# name deeper under the platform (created by hand): the wildcard certificate doesn't cover it.
	others = platform_subdomain(claim.company) or _own_domains(claim.company, besides=claim.domain)
	# An Archived clinic (purged or about to be) gets no more days, no new address and no email:
	# nobody is left there. Its domain is withdrawn like any second domain.
	archived = lifecycle.status_of(claim.company) == lifecycle.ARCHIVED
	# Once its last days have begun the clinic has a second address, the platform subdomain it was
	# given on the first of them: the days it was promised still run to their end.
	only = bool(held and (not others or claim.withdrawal_due_since)) and not archived
	if only and not _last_days_over(claim, unreachable):
		return
	subdomain, was_primary = None, False
	if held:
		was_primary = bool(frappe.db.get_value("Clinic Domain", claim.domain, "is_primary"))
		if only:
			# the one from the first of its last days; a new one if there was no platform domain then
			subdomain = platform_subdomain(claim.company) or _assign_platform_subdomain(claim.company)
		_delete("Clinic Domain", claim.domain)
		primary = subdomain or (was_primary and _primary_after_withdrawal(claim.company))
		if primary:
			_make_primary(frappe.get_doc("Clinic Domain", primary))
	_delete(CLAIM, claim.name)  # its on_trash keeps the domain's mail on hold (hold_on_removal)
	if only or was_primary:
		# The clinic's sessions were on this host. For an only domain: again (as on the first of
		# its last days), for whatever was started on it since.
		_end_access(claim.company)
	if unreachable:
		reason = _("{0} was removed from your clinic: its DNS no longer answers.")
	else:
		reason = _("{0} was removed from your clinic: its verification record is no longer published.")
	reason = reason.format(claim.domain)
	notify_clinic_admins(claim.company, reason)
	withheld = 0
	if only:
		# the clinic's staff knew no other address: an in-app notice alone would never reach them
		if subdomain:
			where = _("Your clinic is now at {0}. Everyone has to sign in again there.").format(
				f"{_scheme()}://{subdomain}"
			)
		else:
			where = _("Your clinic has no address at the moment. Please contact the platform's support.")
		subject = _("{0} was removed from your clinic").format(claim.domain)
		withheld = email_clinic_admins(claim.company, subject, f"{reason} {where}", claim.domain)
	withdrawn = _("{0} was withdrawn from {1}: remove its nginx entry and certificate.").format(
		claim.domain, claim.company
	)
	if only and subdomain:
		withdrawn += " " + _("It was the clinic's only domain: the clinic is now at {0}.").format(subdomain)
	elif only:
		withdrawn += " " + _("It was the clinic's only domain: the clinic has no address now. Add one.")
	if only or was_primary:
		withdrawn += " " + _("Its members' sessions, API keys and OAuth tokens were ended.")
	notify_platform_admins(withdrawn + _not_emailed(withheld, claim.domain), "Company", claim.company)


def _not_emailed(withheld: int, domain: str) -> str:
	if not withheld:
		return ""
	return " " + _("{0} of the clinic's admins have addresses on {1} and were not emailed.").format(
		withheld, domain
	)


_WITHDRAWN, _RECOVERED = "withdrawn", "recovered"


def _hold_set_password_links(domain: str, company: str, why: str = _WITHDRAWN) -> None:
	"""Keep a domain among suspect_domains() although its claim is gone, or verifies again after
	days of failing, until a Platform Admin deletes the Clinic Reset Hold. They are told once."""
	if frappe.db.exists(RESET_HOLD, domain):
		return
	hold = {"doctype": RESET_HOLD, "domain": domain, "company": company, "withdrawn_on": now_datetime()}
	hold = frappe.get_doc(hold)
	# The scheduler, or the clinic admin whose removal of a failing domain must not lift the hold.
	hold.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	if why == _RECOVERED:
		told = _(
			"{0} ({1}) verifies again after days of failing. Its record is public, so that doesn't show"
			" who holds the domain: mail to addresses on it ({2} users today) stays on hold. Check the"
			" domain with the clinic, then delete its Clinic Reset Hold."
		)
	else:
		told = _(
			"{0} was taken off {1} while it no longer verified: its mail may be in other hands. Mail to"
			" addresses on it ({2} users today) stays on hold. Change those addresses, or delete its"
			" Clinic Reset Hold once they are confirmed."
		)
	told = told.format(domain, company, _users_on(domain)) + _cancelled(hold.flags.links_cancelled)
	notify_platform_admins(told, RESET_HOLD, domain)


def hold_on_removal(claim) -> None:
	"""Clinic Domain Claim.on_trash: however a verified domain's claim goes (the daily job's
	withdrawal, the clinic admin's `remove_domain`, a deletion in the desk), a domain that no longer
	verifies stays among suspect_domains(). Otherwise tidying up a dead domain would reopen Forgot
	Password for its mailboxes. A domain that verifies at that moment gets no hold."""
	if claim.status != CLAIM_VERIFIED:
		return
	# (also for a domain created by hand that is removed during its notice period: it never showed
	# a record, so nothing says whose it is now)
	if _failing(claim):
		_hold_set_password_links(claim.domain, claim.company)
	else:
		hold_unless_verifying(claim.domain, claim.company)


def hold_unless_verifying(domain: str, company: str) -> None:
	"""A verified domain is leaving `company`: its mail goes on hold (a Clinic Reset Hold) unless
	the clinic's verification record is published at this moment. For `hold_on_removal`, and for a
	verified domain that has no claim to delete (the purge of a clinic whose domain was verified
	by hand)."""
	try:
		if _record_published(company, domain):
			return
	except DnsLookupFailed:
		pass  # no answer is no proof either
	_hold_set_password_links(domain, company)


def hold_mail(doc, method=None) -> None:
	"""Email Queue.before_insert: no email at all goes to an address on a suspect domain, whatever
	sends it (set-password and sign-in links, one-time codes, notifications, reports). If nobody is
	left, the email is kept as an error instead of being sent to no one. If some are left, it goes
	to them. Either way its `error` field (shown on the email in the desk) says how many were left
	out and on which domains: no addresses or display names, which the message's own headers
	hold for whoever needs them."""
	suspect = sorted(suspect_domains())
	if not suspect or not doc.recipients:
		return

	def held_on(row) -> str | None:
		return next((domain for domain in suspect if on_domain(row.recipient, domain)), None)

	held = [domain for domain in (held_on(row) for row in doc.recipients) if domain]
	if not held:
		return
	doc.set("recipients", [row for row in doc.recipients if not held_on(row)])
	doc.error = "Not sent to {} {} on {}: no longer verified as a clinic's domain.".format(
		len(held), "recipient" if len(held) == 1 else "recipients", ", ".join(sorted(set(held)))
	)
	if not doc.recipients:
		doc.status = "Error"


def _end_access(company: str) -> None:
	"""End every session, API key and OAuth token of the clinic's members (staff and portal
	clients). None of them is tied to a host: a cookie, key or token that a browser or an
	integration sent to whoever now holds the clinic's domain (an old bookmark, a configured URL)
	would work on any address of the clinic. Members sign in again; integrations need new keys."""
	from frappe.utils.password import remove_encrypted_password

	members = set(
		frappe.get_all("User Permission", filters={"allow": "Company", "for_value": company}, pluck="user")
	)
	if frappe.get_meta("Patient").has_field("company"):
		members.update(
			frappe.get_all("Patient", filters={"company": company, "user_id": ["is", "set"]}, pluck="user_id")
		)
	members = sorted(members)
	# One call for them all: the session cache is scanned once per call. Not Frappe's
	# clear_sessions, which commits: half a withdrawal would be permanent.
	sessions.end_sessions(members, reason="The clinic's domain no longer verifies")
	for start in range(0, len(members), MEMBER_CHUNK):
		chunk = members[start : start + MEMBER_CHUNK]
		tokens = {"user": ["in", chunk], "status": "Active"}
		frappe.db.set_value("OAuth Bearer Token", tokens, "status", "Revoked")
		codes = {"user": ["in", chunk], "validity": "Valid"}
		frappe.db.set_value("OAuth Authorization Code", codes, "validity", "Invalid")
		keyed = {"name": ["in", chunk], "api_key": ["is", "set"]}
		for user in frappe.get_all("User", filters=keyed, pluck="name"):
			frappe.db.set_value("User", user, "api_key", None)
			remove_encrypted_password("User", user, "api_secret")


def _last_days_over(claim, unreachable: bool) -> bool:
	"""A clinic's only verified domain (a clinic set up by hand, with no platform subdomain) that is
	due for withdrawal is kept ONLY_DOMAIN_GRACE_DAYS longer, so the clinic can publish its record
	again; the counts are not started again. Not for ever: a lapsed domain can be registered by
	someone else, who would then receive the clinic's logins. Returns whether those days are over.

	On the first of them everyone at the clinic is signed out, the clinic gets a platform subdomain
	(somewhere to sign in again that isn't the domain in doubt, and where set-password links can
	go), and the platform and the clinic are told."""
	now = now_datetime()
	if claim.withdrawal_due_since:
		over = get_datetime(claim.withdrawal_due_since) <= add_days(now, -ONLY_DOMAIN_GRACE_DAYS)
		if not over:
			_save(claim)
		return over
	claim.withdrawal_due_since = now
	_save(claim)
	_end_access(claim.company)
	subdomain = _assign_platform_subdomain(claim.company)  # None: no platform domain is configured
	if unreachable:
		notice = _(
			"{0} can no longer be verified as your clinic's: its DNS no longer answers. Unless its"
			" verification record can be read again within {1} days, {0} is removed from your clinic."
		)
	else:
		notice = _(
			"{0} can no longer be verified as your clinic's: its verification record is no longer"
			" published. Unless it is published again within {1} days, {0} is removed from your clinic."
		)
	notice = notice.format(claim.domain, ONLY_DOMAIN_GRACE_DAYS)
	notice += " " + _("To be safe, everyone at your clinic was signed out and API keys were removed.")
	if subdomain:
		notice += " " + _("Your clinic is also at {0} from now on: please sign in there.").format(
			f"{_scheme()}://{subdomain}"
		)
	notify_clinic_admins(claim.company, notice)
	record = _("The record to publish: a TXT record named {0} with the value {1}").format(
		txt_name(claim.domain), verification_token(claim.company, claim.domain)
	)
	subject = _("{0} is about to be removed from your clinic").format(claim.domain)
	withheld = email_clinic_admins(claim.company, subject, f"{notice} {record}", claim.domain)
	told = _(
		"{0} no longer verifies and is the only domain of {1}. The clinic was told, and its members'"
		" sessions, API keys and OAuth tokens were ended; unless its record is published again, the"
		" domain is withdrawn in {2} days."
	).format(claim.domain, claim.company, ONLY_DOMAIN_GRACE_DAYS)
	if subdomain:
		told += " " + _("The clinic was given {0} as a second address.").format(subdomain)
	notify_platform_admins(told + _not_emailed(withheld, claim.domain), "Company", claim.company)
	return False


def _slug_base(company: str) -> str:
	"""A platform label made from the clinic's name."""
	name = frappe.db.get_value("Clinic Account", {"company": company}, "clinic_name") or company
	plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
	slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:30].strip("-")
	return slug if len(slug) >= 3 else "clinic"


def _assign_platform_subdomain(company: str) -> str | None:
	"""Create a platform subdomain for a clinic that has none (the wildcard DNS record and
	certificate cover it), under the same rules as a signup's address. A name that is a reserved
	label or holds a brand name is not used at all ("support-1a2b3c" would look like the
	platform's own address): the clinic gets "clinic-<random>". None if no platform domain is
	configured."""
	from clinic_network import provisioning  # provisioning imports this module

	base = platform_domain()
	if not base:
		return None
	name = _slug_base(company)
	neutral = is_reserved(name) or provisioning.has_brand(name)
	stems = ["clinic", "clinic"] if neutral else [name, name, "clinic", "clinic"]
	candidates = [] if neutral else [name]
	candidates += [f"{stem}-{frappe.generate_hash(length=6).lower()}" for stem in stems]
	slug = next((candidate for candidate in candidates if provisioning.slug_available(candidate)), None)
	if not slug:
		frappe.throw(_("No platform address could be found for {0}.").format(company))
	host = f"{slug}.{base}"
	subdomain = {"doctype": "Clinic Domain", "domain": host, "company": company, "tls_status": TLS_ACTIVE}
	# the scheduler, or a Platform Admin running the daily check by hand (who may create domains)
	frappe.get_doc({**subdomain, "is_primary": 0, "dns_verified": 1}).insert()
	return host


def _scheme() -> str:
	return settings().url_scheme or "https"


def _own_domains(company: str, besides: str | None = None) -> list[str]:
	"""The clinic's verified domains that are not under the platform domain, oldest first."""
	names = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="name",
		order_by="creation asc",
	)
	return [name for name in names if name != besides and platform_label(name) is None]


def _primary_after_withdrawal(company: str) -> str | None:
	"""Which domain becomes primary again when the clinic's own primary domain is withdrawn: its
	platform subdomain, or (a clinic set up by hand) its oldest other domain of its own. Never a
	name deeper under the platform: the wildcard certificate doesn't cover it.

	Only for that. Never use it to build a link that carries a secret: it can return a clinic's
	own domain, whose DNS is in other hands."""
	return platform_subdomain(company) or next(iter(_own_domains(company)), None)


def _isolated(name: str, fn, *args) -> None:
	"""Run one domain's check: a failure is logged and undone, with what it queued for the commit
	(a certificate request, say), without touching the other domains; each is committed on its own."""
	try:
		with transaction.atomic("clinic_domain"):
			fn(*args)
	except transaction.TransactionLost as lost:
		# Rolled back in full, the transaction held only this domain's check (the previous one was
		# committed), so the job may go on; otherwise nothing more can be committed on it.
		if not lost.rolled_back:
			raise
		_log_failure(name)
	except Exception:
		_log_failure(name)
	_commit()


def _log_failure(name: str) -> None:
	frappe.clear_messages()
	frappe.log_error(
		title=f"Clinic domain: check failed for {name}", reference_doctype=CLAIM, reference_name=name
	)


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


def notify_users(users, subject: str, doctype: str, name: str) -> None:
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
	notify_users(tenancy.platform_staff(users), subject, doctype, name)


def _clinic_admins(company: str) -> list[str]:
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user"
	)
	admins = frappe.get_all(
		"Has Role",
		filters={"role": CLINIC_ADMIN, "parenttype": "User", "parent": ["in", members or [""]]},
		pluck="parent",
	)
	contact = frappe.db.get_value("Clinic Account", {"company": company}, "primary_contact")
	if contact and tenancy.user_clinics(contact) != {company}:
		contact = None  # a contact who has left the clinic
	return sorted({*admins, *([contact] if contact else [])})


def notify_clinic_admins(company: str, subject: str) -> None:
	notify_users(_clinic_admins(company), subject, "Company", company)


def _admin_mailboxes(company: str, suspect_domain: str) -> tuple[list[str], int]:
	"""(the clinic's admins to email about `suspect_domain`, how many were left out because their
	own mailbox is on it). If the domain has changed hands, so has its mail, and these emails carry
	the record to publish or the clinic's new address."""
	recipients, withheld = [], 0
	for user in _clinic_admins(company):
		enabled, address = frappe.db.get_value("User", user, ["enabled", "email"]) or (0, None)
		if not enabled:
			continue
		if on_domain(address or user, suspect_domain):
			withheld += 1
		else:
			recipients.append(user)
	return recipients, withheld


def email_clinic_admins(company: str, subject: str, message: str, suspect_domain: str) -> int:
	"""Email the clinic's admins about `suspect_domain`, except those whose own mailbox is on it.
	Returns how many admins were left out for that reason."""
	recipients, withheld = _admin_mailboxes(company, suspect_domain)
	_email(recipients, subject, message, company)
	return withheld


def _email(recipients: list[str], subject: str, message: str, company: str) -> None:
	"""Best effort: the job that withdraws a domain must not depend on outgoing mail."""
	if not recipients:
		return
	try:
		_send_mail(recipients, subject, message)
	except frappe.OutgoingEmailError:
		frappe.clear_messages()
		frappe.log_error(title=f"Clinic domain notice not sent to {company}")


def _send_mail(recipients: list[str], subject: str, message: str) -> None:
	# Email Queue: sent only if the transaction commits.
	frappe.sendmail(recipients=recipients, subject=subject, message=message)
