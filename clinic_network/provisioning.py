"""Self-service signup and clinic provisioning (spec 3.1, 3.5, 5.1;
specs/003-provisioning/contracts/provisioning.md).

signup (guest, platform host) → email confirmation → verify_signup claims the slug and Company
name and queues `provision`, which builds the whole clinic in one transaction. Provisioning knows
of billing only the plan the signup chose (billing.plans, specs/034-solo-plans/a1c-signup.md):
billing reacts to the Clinic Account's `Signup` lifecycle event.
"""

import hashlib
import hmac
import importlib
import ipaddress
import re
import secrets
import unicodedata
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import add_to_date, cint, escape_html, get_datetime, now_datetime, validate_email_address

from clinic_network import domains, passwords, tenancy, transaction, user_links
from clinic_network.billing import plans

SIGNUP = "Clinic Signup"
PENDING, VERIFIED, PROVISIONED, FAILED, EXPIRED = "Pending", "Verified", "Provisioned", "Failed", "Expired"
HELD, RELEASED = "Held", "Released"
QUEUED = (VERIFIED, PROVISIONED, FAILED)  # confirmations that count against the platform-wide caps

CLINIC_ADMIN_ROLES = (domains.CLINIC_ADMIN, "Healthcare Administrator")
SIGNUPS_PER_HOUR = 5  # per IP (IPv6: per /64)
CONFIRMATIONS_PER_HOUR = 10  # per IP (IPv6: per /64)
ACTIVATIONS_PER_HOUR = 10  # per IP (IPv6: per /64)
MAILS_PER_ADDRESS = 3  # per day
SIGNUP_RETENTION_DAYS = 30  # unconfirmed signups are deleted after this (data minimisation)
MAX_ATTEMPTS = 3  # provisioning attempts before a person has to look (a job that kills its worker)
RELEASE_CHUNK = 50  # signups per transaction in a bulk release

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]")
_CLINIC_NAME = re.compile(r"[^\W_][\w .,&'()-]{1,79}")
_PERSON_NAME = re.compile(r"[^\W\d_][^\W\d_ .'-]*(?:[ .'-]+[^\W\d_]+)*\.?")


class SlugUnavailable(frappe.ValidationError):
	pass


class CommitDuringBuild(frappe.ValidationError):
	pass


# --- install and migrate ---------------------------------------------------------------------------


def ensure_setup() -> None:
	"""The Clinic Admin role, Healthcare Service Unit.is_virtual (spec 3.1, 5.1), and ERPNext's
	regional Custom Fields (see ensure_regional_fields)."""
	if not frappe.db.exists("Role", domains.CLINIC_ADMIN):
		frappe.get_doc({"doctype": "Role", "role_name": domains.CLINIC_ADMIN, "desk_access": 1}).insert()
	create_custom_fields(
		{
			"Healthcare Service Unit": [
				{
					"fieldname": "is_virtual",
					"label": "Virtual Location",
					"fieldtype": "Check",
					"insert_after": "is_group",
					"description": "A location without premises; its appointments need a telehealth link.",
					"module": "Clinic Network",
				}
			]
		},
		update=True,
	)
	ensure_regional_fields()


def ensure_regional_fields() -> None:
	"""Create the ERPNext regional Custom Fields of the countries open for signup, now (migrate, or
	when the settings change). Inserting a Company runs its country's regional setup, which creates
	them on first use: a schema change, and so a commit in the middle of provisioning. Once they
	exist unchanged, that setup changes no schema. Only the allowed countries: Italy, South Africa
	and the UAE define the same fields differently and rewrite each other's on every Company."""
	for country in allowed_countries():
		try:
			module = importlib.import_module(f"erpnext.regional.{frappe.scrub(country)}.setup")
		except ImportError:
			continue
		if make_custom_fields := getattr(module, "make_custom_fields", None):
			make_custom_fields()


def allowed_countries() -> list[str]:
	"""Countries open for signup (a person opens one after its country review, spec 7 and 12)."""
	lines = (domains.settings().signup_countries or "").splitlines()
	return [line.strip() for line in lines if line.strip()]


# --- validation ------------------------------------------------------------------------------------


def check_slug(slug: str | None) -> str:
	"""The normalised slug, or SlugUnavailable: malformed, reserved and taken get one answer."""
	slug = (slug or "").strip().lower()
	if not slug_available(slug):
		frappe.throw(_("This address is not available. Choose another one."), SlugUnavailable)
	return slug


def slug_available(slug: str) -> bool:
	"""Whether a normalised slug is well-formed, not reserved, not a brand name and not taken."""
	return bool(
		_SLUG.fullmatch(slug)
		and "--" not in slug
		and not domains.is_reserved(slug)
		and not has_brand(slug)
		and not _slug_taken(slug)
	)


def has_brand(slug: str) -> bool:
	"""Whether a slug holds one of the platform's brand names, however it is hyphenated."""
	brands = [re.sub(r"[^a-z0-9]", "", brand.lower()) for brand in domains.brand_names()]
	return any(brand and brand in slug.replace("-", "") for brand in brands)


def _slug_taken(slug: str) -> bool:
	return bool(
		frappe.db.exists("Clinic Domain", f"{slug}.{domains.platform_domain()}")
		or frappe.db.exists(SIGNUP, {"claimed_slug": slug})
	)


def _clean(
	clinic_name, email, first_name, last_name, country, address_line1, city, pincode, just_me=False
) -> dict:
	names = _clean_names(first_name, last_name)
	if just_me:  # the clinic is the person (A1c)
		clinic_name = " ".join(name for name in names.values() if name)
		if len(clinic_name) > 80:
			frappe.throw(_("Your name is too long for the clinic's name: untick Just me and enter one."))
	clinic_name = " ".join(unicodedata.normalize("NFKC", clinic_name or "").split())
	if not _CLINIC_NAME.fullmatch(clinic_name):
		frappe.throw(_("Enter the clinic's name (2 to 80 letters, digits, spaces and & ' . , - ( ))."))
	if len(scripts_of(clinic_name)) > 1 or any(
		brand.casefold() in clinic_name.casefold() for brand in domains.brand_names()
	):
		frappe.throw(_("This clinic name can't be used. Choose another one."))
	email = (email or "").strip().lower()
	if len(email) > 140 or not validate_email_address(email):
		frappe.throw(_("Enter a valid email address."))
	country = country or domains.settings().default_country or "United States"
	_require_open_country(country)
	address = {"address_line1": address_line1, "city": city, "pincode": pincode}
	address = {k: " ".join((v or "").split()) or None for k, v in address.items()}
	if any(address.values()) and not (address["address_line1"] and address["city"]):
		frappe.throw(
			_("Enter the street and city of the clinic, or leave the address empty for a virtual clinic.")
		)
	if any(len(v) > 140 or "<" in v or ">" in v for v in address.values() if v):
		frappe.throw(_("Enter a plain street address."))
	return {"clinic_name": clinic_name, "email": email, **names, "country": country, **address}


def check_person_name(value: str, label: str, limit: int) -> None:
	"""Refuse a name `_PERSON_NAME` doesn't match, saying what a name may hold (signup, staff
	invites): "Enter your first and last name." alone sent people back to a field they had filled."""
	if not value:
		frappe.throw(_("Enter {0}.").format(label))
	if len(value) > limit or not _PERSON_NAME.fullmatch(value):
		frappe.throw(
			_(
				"Check {0}: use letters only, with spaces, hyphens (-), apostrophes (') or dots (.)"
				" between them, up to {1} characters."
			).format(label, limit)
		)


def _clean_names(first_name, last_name) -> dict:
	names = {}
	for field, label, value, required in (
		("first_name", _("your first name"), first_name, True),
		("last_name", _("your last name"), last_name, False),
	):
		value = " ".join((value or "").split())
		if required or value:
			check_person_name(value, label, 60)
		names[field] = value or None
	return names


def _signup_plan(plan_code: str | None) -> str | None:
	"""A plan on sale, or the default for an empty choice. Any other value gets one answer."""
	if plan_code and plan_code not in {p["plan_code"] for p in plans.on_sale()}:
		frappe.throw(_("Choose a plan from the list."))
	return plans.for_signup(plan_code)


def _require_open_country(country: str | None) -> None:
	if country not in allowed_countries() or not frappe.db.exists("Country", country):
		frappe.throw(_("Sign-up isn't open for this country yet. Choose a country from the list."))


def scripts_of(text: str) -> set[str]:
	"""Writing systems of the letters in `text` (Latin, Cyrillic, Greek, ...; Han, Hiragana and
	Katakana count as one). A name mixing them may imitate another (confusables)."""
	scripts = set()
	for char in text:
		if char.isalpha():
			script = unicodedata.name(char, "UNKNOWN").split(" ", 1)[0]
			scripts.add("CJK" if script in ("CJK", "HIRAGANA", "KATAKANA") else script)
	return scripts


def _platform_host_only() -> None:
	if tenancy.in_request() and tenancy.request_clinic():
		frappe.throw(_("Sign up on the platform's address."), frappe.PermissionError)


def _require_signup_open() -> None:
	if not cint(domains.settings().signup_enabled) or not domains.platform_domain():
		frappe.throw(_("Sign-up is not available at the moment."))


# --- signup and confirmation (guest) --------------------------------------------------------------


def _received() -> str:
	return _("Thank you. Check your inbox: we sent you an email to confirm your address.")


# Reviewed guest endpoint (specs/003 US2): rate-limited, platform host only, same answer for every email.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def signup(
	clinic_name: str,
	slug: str,
	email: str,
	first_name: str,
	last_name: str | None = None,
	country: str | None = None,
	address_line1: str | None = None,
	city: str | None = None,
	pincode: str | None = None,
	plan_code: str | None = None,
	just_me: str | int | None = None,
	challenge: str | None = None,
) -> str:
	"""Record a pending signup and email a confirmation link. The answer is the same whatever
	state the email address is in (no account enumeration). `plan_code`: a plan on sale, empty for
	the default; `just_me`: the clinic is the person, named after them (A1c)."""
	_limit_per_ip("signup", SIGNUPS_PER_HOUR)
	_platform_host_only()
	_require_signup_open()
	_check_challenge(challenge)
	just_me = cint(just_me)
	values = _clean(clinic_name, email, first_name, last_name, country, address_line1, city, pincode, just_me)
	values["slug"] = check_slug(slug)
	values["plan_code"] = _signup_plan(plan_code)
	values["just_me"] = just_me
	email = values["email"]
	if not _mail_allowed(email):
		return _received()
	if frappe.db.exists("User", email):
		_send_mail(email, _("Sign-up attempt with your address"), _existing_account_message())
		return _received()
	token = secrets.token_urlsafe(32)
	hours = cint(domains.settings().verification_hours) or 24
	doc = frappe.get_doc(
		{
			"doctype": SIGNUP,
			**values,
			"status": PENDING,
			"token_hash": _hash(token),
			"token_expires_on": add_to_date(now_datetime(), hours=hours),
			"request_ip": getattr(frappe.local, "request_ip", None),
		}
	)
	# A guest's signup: a platform record created only through this rate-limited endpoint.
	doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	link = f"{_platform_url()}/clinic-signup-verify?token={token}"
	_send_mail(email, _("Confirm your clinic sign-up"), _confirmation_message(doc, link, hours))
	return _received()


def _invalid_link():
	frappe.throw(_("This link is invalid or has expired."))


# Reviewed guest endpoint (specs/003 US2): rate-limited, single-use hashed token, one error text.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def verify_signup(token: str) -> str:
	"""Confirm the email address: claim the slug and Company name, then queue the job once, or
	hold the signup for a Platform Admin when the platform-wide caps are reached."""
	_limit_per_ip("verify_signup", CONFIRMATIONS_PER_HOUR)
	_platform_host_only()
	_require_signup_open()
	name = (
		frappe.db.get_value(SIGNUP, {"token_hash": _hash(token), "status": PENDING}, "name")
		if token
		else None
	)
	if not name:
		_invalid_link()
	doc = frappe.get_doc(SIGNUP, name, for_update=True)
	if doc.status != PENDING or not doc.token_hash or get_datetime(doc.token_expires_on) < now_datetime():
		_invalid_link()
	if frappe.db.exists("User", doc.email):
		frappe.throw(
			_(
				"This sign-up can't be completed. If you already have an account, sign in on your clinic's address."
			)
		)
	check_slug(doc.slug)
	_require_open_country(doc.country)  # the list may have changed since the signup
	doc.update(
		{
			"claimed_slug": doc.slug,  # unique: a concurrent confirmation of the same slug fails here
			"company": _company_name(doc),  # unique
			"status": HELD if _over_caps() else VERIFIED,
			"verified_on": now_datetime(),
			"token_hash": None,
			"token_expires_on": None,
		}
	)
	_save(doc)
	if doc.status == HELD:
		_report_hold(doc)
	else:
		_enqueue(doc.name)
	return _("Thank you. We are setting up your clinic and will email you a link to sign in.")


def _over_caps() -> bool:
	"""Platform-wide limits on new clinics per hour and per day (counted at confirmation)."""
	settings = domains.settings()
	now = now_datetime()
	for hours, cap in ((1, settings.max_clinics_per_hour), (24, settings.max_clinics_per_day)):
		since = add_to_date(now, hours=-hours)
		if frappe.db.count(SIGNUP, {"status": ["in", QUEUED], "verified_on": [">=", since]}) >= cint(cap):
			return True
	return False


def _report_hold(doc) -> None:
	key = frappe.cache.make_key("clinic_network:signup_hold_reported")
	# one alert per hour, however many signups are held
	if frappe.cache.set(key, 1, ex=60 * 60, nx=True):  # nosemgrep: frappe-cache-breaks-multitenancy
		domains.notify_platform_admins(
			_(
				"New clinic sign-ups are held: the hourly or daily limit is reached. Review them in Clinic Signup."
			),
			SIGNUP,
			doc.name,
		)


def _company_name(doc) -> str:
	"""The clinic's name, or "<name> (<slug>)" if a Company or a claim has it: never an existing
	Company."""
	for candidate in (doc.clinic_name, f"{doc.clinic_name} ({doc.slug})"):
		if not frappe.db.exists("Company", candidate) and not frappe.db.exists(
			SIGNUP, {"company": candidate}
		):
			return candidate
	frappe.throw(_("This clinic name can't be used. Sign up again with another name."))


def _enqueue(signup: str) -> None:
	frappe.enqueue(
		"clinic_network.provisioning.provision",
		queue="long",
		timeout=1800,
		signup=signup,
		enqueue_after_commit=True,
		job_id=f"clinic-provision-{signup}",
		deduplicate=True,
	)


@frappe.whitelist(methods=["POST"])
def retry(signup: str) -> None:
	"""Platform Admin: provision a Held signup, or run a Failed one again from the start."""
	tenancy.only_platform(domains.PLATFORM_ADMIN_ROLES)
	doc = frappe.get_doc(SIGNUP, signup, for_update=True)
	if doc.status not in (FAILED, HELD):
		frappe.throw(_("Only a held or failed signup can be provisioned."))
	doc.update({"status": VERIFIED, "error": None, "attempts": 0})
	_save(doc)
	_enqueue(doc.name)


@frappe.whitelist(methods=["POST"])
def release_held(
	since: str | None = None,
	until: str | None = None,
	ip: str | None = None,
	email_domain: str | None = None,
	all: int | str | None = None,  # the endpoint argument: all=1
) -> int:
	"""Platform Admin: release Held signups together (after a flood, say): those confirmed in a time
	window, from one network (an IP; IPv6 by /64) or with one email domain; or every one, only with
	an explicit all=1. Each signer is told to sign up again.

	Returns how many matched. They are released by a background job (there can be thousands), which
	tells the caller the outcome in a notification."""
	tenancy.only_platform(domains.PLATFORM_ADMIN_ROLES)
	if not (since or until or ip or email_domain or cint(all)):
		frappe.throw(_("Say which held signups to release, or pass all=1 to release every one."))
	if ip:
		try:
			ipaddress.ip_address(ip.strip())
		except ValueError:
			# anything else would be compared as text: "unknown" matches every signup with no address
			frappe.throw(_("Enter a valid IP address."))
	filters = [["status", "=", HELD]]
	if since:
		filters.append(["verified_on", ">=", get_datetime(since)])
	if until:
		filters.append(["verified_on", "<=", get_datetime(until)])
	rows = frappe.get_all(SIGNUP, filters=filters, fields=["name", "request_ip", "email"])
	if ip:
		rows = [r for r in rows if ip_bucket(r.request_ip) == ip_bucket(ip)]
	if email_domain:
		suffix = "@" + email_domain.strip().lower().lstrip("@")
		rows = [r for r in rows if (r.email or "").lower().endswith(suffix)]
	if rows:
		frappe.enqueue(
			"clinic_network.provisioning.release_held_job",
			queue="long",
			timeout=3600,
			names=[r.name for r in rows],
			requested_by=frappe.session.user,
			enqueue_after_commit=True,
		)
	return len(rows)


def release_held_job(names: list[str], requested_by: str) -> None:
	"""Background job of release_held: RELEASE_CHUNK signups per transaction. A signup that is no
	longer Held (retried or released meanwhile), is gone, or fails is left alone and counted; it
	never undoes the others."""
	released = 0
	for start in range(0, len(names), RELEASE_CHUNK):
		released += _release_chunk(names[start : start + RELEASE_CHUNK])
	domains.notify_users(
		[requested_by],
		_(
			"Bulk release finished: {0} released, {1} left alone (no longer held, or failed: see the"
			" Error Log)."
		).format(released, len(names) - released),
		domains.SETTINGS,
		domains.SETTINGS,
	)
	_commit()


def _release_chunk(names: list[str]) -> int:
	"""Release these signups in one transaction and commit it. Returns how many were released."""
	released = 0
	try:
		for name in names:
			released += _release_if_held(name)
	except transaction.TransactionLost as lost:
		# A deadlock or a lost connection undid the whole transaction: this chunk so far (the
		# earlier chunks are committed). Rolled back in full, the job may go on with the next chunk;
		# otherwise nothing more can be committed on this connection.
		if not lost.rolled_back:
			raise
		released = 0
		frappe.clear_messages()
		frappe.log_error(title=f"Clinic signups: bulk release lost a chunk ({names[0]} to {names[-1]})")
	_commit()
	return released


def _release_if_held(name: str) -> int:
	try:
		# atomic(), not a bare savepoint: a row that fails also loses what it queued for the commit
		with transaction.atomic("clinic_release"):
			try:
				doc = frappe.get_doc(SIGNUP, name, for_update=True)
			except frappe.DoesNotExistError:
				# Deleted since the request: nothing to release, and nothing to look into. Only
				# for the signup itself: a record missing while it is released is a failure.
				frappe.clear_messages()
				return 0
			if doc.status != HELD:
				return 0
			_release(doc)
	except transaction.TransactionLost:
		raise
	except Exception:
		frappe.clear_messages()
		frappe.log_error(
			title=f"Clinic signup {name}: bulk release failed", reference_doctype=SIGNUP, reference_name=name
		)
		return 0
	return 1


@frappe.whitelist(methods=["POST"])
def resend_activation(signup: str) -> None:
	"""Platform Admin: email a new activation link (the old one stops working) to a clinic admin who
	never set a password, for example after the link expired."""
	tenancy.only_platform(domains.PLATFORM_ADMIN_ROLES)
	doc = frappe.get_doc(SIGNUP, signup, for_update=True)
	if doc.status != PROVISIONED or not _awaits_activation(doc):
		frappe.throw(_("This signup's admin has no activation pending."))
	_send_activation(doc, _activation_host(doc.company))
	_save(doc)


@frappe.whitelist(methods=["POST"])
def release(signup: str) -> None:
	"""Platform Admin, after review: free a Held or Failed signup's slug and Company name. Never for
	a clinic that ever existed (its address and name stay taken)."""
	tenancy.only_platform(domains.PLATFORM_ADMIN_ROLES)
	doc = frappe.get_doc(SIGNUP, signup, for_update=True)
	if doc.status not in (FAILED, HELD):
		frappe.throw(_("Only a held or failed signup can be released."))
	_release(doc)


def _release(doc) -> None:
	if doc.company and (
		frappe.db.exists("Clinic Account", {"company": doc.company})
		or frappe.db.exists("Clinic Lifecycle Event", {"company": doc.company})
	):
		frappe.throw(_("This signup's clinic exists or existed; its address can't be released."))
	doc.update({"status": RELEASED, "claimed_slug": None, "company": None})
	_save(doc)
	try:
		_send_mail(
			doc.email,
			_("Your clinic sign-up was not completed"),
			_(
				"We could not set up {0} from your sign-up, and the address you chose is free again. If you"
				" still want a clinic on the platform, please sign up again at {1}."
			).format(escape_html(doc.clinic_name), f"{_platform_url()}/clinic-signup"),
		)
	except frappe.OutgoingEmailError:
		# cleaning up (after a flood, say) must not depend on outgoing mail
		frappe.clear_messages()
		frappe.log_error(title=f"Clinic signup {doc.name}: release notice not sent")


# --- the job ---------------------------------------------------------------------------------------


def provision(signup: str) -> None:
	"""Build the clinic of a Verified signup in one transaction, holding the signup's row lock.
	All or nothing: a failure rolls everything back (including what Signup listeners did) and
	marks the signup Failed. Running it again is safe."""
	with _as_administrator():
		if not _count_attempt(signup):
			return
		doc = frappe.get_doc(SIGNUP, signup, for_update=True)
		if doc.status != VERIFIED:
			return
		frappe.flags.clinic_provisioning_build = True
		frappe.flags.clinic_provisioning_commit_refused = False
		frappe.db.before_commit.add(_refuse_commit)
		try:
			_build(doc)
			if frappe.flags.get("clinic_provisioning_commit_refused"):
				_commit_attempted()  # someone swallowed the guard's error: still fail the attempt
		except Exception as e:
			error, traceback = f"{type(e).__name__}: {e}"[:1000], frappe.get_traceback()
			# The build is over: the guard no longer applies to recording its failure. ERPNext's
			# tree rebuild switches Frappe's commit-on-many-writes on and, interrupted by the guard,
			# leaves it on: switch it off again.
			frappe.flags.clinic_provisioning_build = False
			frappe.db.auto_commit_on_many_writes = 0
			_rollback()
			_record_failure(signup, error, traceback)
		else:
			doc.update({"status": PROVISIONED, "provisioned_on": now_datetime(), "error": None})
			_save(doc)
		finally:
			frappe.flags.clinic_provisioning_build = False
		_commit()


def _count_attempt(signup: str) -> bool:
	"""Count the attempt and commit the count before building: a job that kills its worker leaves
	no other trace, and would be queued again every hour for ever. After MAX_ATTEMPTS the signup is
	Failed and waits for a Platform Admin."""
	doc = frappe.get_doc(SIGNUP, signup, for_update=True)
	if doc.status != VERIFIED:
		return False
	doc.attempts = cint(doc.attempts) + 1
	gave_up = doc.attempts > MAX_ATTEMPTS
	if gave_up:
		doc.update({"status": FAILED, "error": f"Gave up after {MAX_ATTEMPTS} attempts that never finished."})
	_save(doc)
	if gave_up:
		domains.notify_platform_admins(
			_("Provisioning of {0} never finished in {1} attempts.").format(doc.clinic_name, MAX_ATTEMPTS),
			SIGNUP,
			signup,
		)
	_commit()
	return not gave_up


def _commit_attempted():
	frappe.throw(_("A commit was attempted while the clinic was being built."), CommitDuringBuild)


def _refuse_commit() -> None:
	"""before_commit while a clinic is being built: anything that commits would make part of the
	clinic permanent and release the signup's lock. Upstream does it in two ways: DDL (it commits
	first), and ERPNext's rebuild of the whole Account tree on every new Company, which commits
	once the transaction passes Frappe's max_writes_per_transaction (200,000 by default: about
	2,000 clinics at 97 accounts each; raise that site setting well before). Abort instead;
	provision() then rolls the whole attempt back. Frappe removes a callback before calling it, so
	the guard puts itself back, and it sets a flag in case the caller swallows the error."""
	if frappe.flags.get("clinic_provisioning_build"):
		frappe.flags.clinic_provisioning_commit_refused = True
		frappe.db.before_commit.add(_refuse_commit)
		_commit_attempted()


def _build(doc) -> None:
	if not domains.platform_domain():
		frappe.throw(_("The platform domain is not configured."))
	_require_open_country(doc.country)  # the list may have changed since the confirmation
	host = f"{doc.claimed_slug}.{domains.platform_domain()}"
	if frappe.db.exists("Company", doc.company):
		frappe.throw(
			_("Company {0} already exists; a signup never takes over a Company.").format(doc.company)
		)
	if frappe.db.exists("Clinic Domain", host) or frappe.db.exists("User", doc.email):
		frappe.throw(_("The address or the admin's email of this signup is already in use."))
	company = _create_company(doc)
	_create_account(doc, company)  # before any user of the clinic exists
	_create_domain(company, host)
	_create_location(doc, company)
	user = _create_admin(doc, company)
	_create_practitioner(doc, company, user.name if cint(doc.just_me) else None)
	account = frappe.get_doc("Clinic Account", company)
	account.primary_contact = user.name
	account.save()
	_send_activation(doc, _activation_host(company))


def _activation_host(company: str) -> str:
	"""Where activation links go: the clinic's verified platform subdomain and nothing else
	(passwords.platform_subdomain never returns a clinic's own domain, whose DNS is in other hands).
	Without one, nothing is sent."""
	host = passwords.platform_subdomain(company)
	if not host:
		frappe.throw(_("This clinic has no verified platform address to send the activation link to."))
	return host


def _create_company(doc) -> str:
	from frappe.geo.country_info import get_country_info

	currency = (get_country_info(doc.country) or {}).get("currency")
	frappe.get_doc(
		{
			"doctype": "Company",
			"company_name": doc.company,
			"abbr": _abbreviation(doc.claimed_slug),
			"default_currency": currency if currency and frappe.db.exists("Currency", currency) else "USD",
			"country": doc.country,
			"create_chart_of_accounts_based_on": "Standard Template",
			"chart_of_accounts": "Standard",
		}
	).insert()
	return doc.company


def _abbreviation(slug: str) -> str:
	base = re.sub(r"[^a-z0-9]", "", slug).upper()[:6]
	candidate, n = base, 2
	while frappe.db.exists("Company", {"abbr": candidate}):
		candidate, n = f"{base[:5]}{n}", n + 1
	return candidate


def _create_account(doc, company: str) -> None:
	account = frappe.get_doc(
		{"doctype": "Clinic Account", "clinic_name": doc.clinic_name, "company": company}
	)
	# The plan chosen at signup, or the default if a person took it off sale since; a site without
	# plan rows keeps the account's insert default.
	if plan_code := plans.for_signup(doc.plan_code):
		account.plan_code = plan_code
		account.flags.plan_change = True
	account.flags.lifecycle_reason = _("Self-service signup {0}").format(doc.name)
	account.insert()  # Trial or Active (the plan's trial); creates the clinic's data key (crypto)


def _create_domain(company: str, host: str) -> None:
	# The wildcard DNS record and certificate cover every platform subdomain (spec 3.1).
	frappe.get_doc(
		{
			"doctype": "Clinic Domain",
			"domain": host,
			"company": company,
			"is_primary": 1,
			"dns_verified": 1,
			"tls_status": domains.TLS_ACTIVE,
		}
	).insert()


def _root_unit(company: str) -> str:
	return frappe.db.get_value(
		"Healthcare Service Unit",
		{"company": company, "is_group": 1, "parent_healthcare_service_unit": ["is", "not set"]},
		"name",
	)


def _create_location(doc, company: str) -> str:
	"""The first location: a unit group with the clinic's address, or Virtual (spec 3.1)."""
	virtual = not doc.address_line1
	unit = frappe.get_doc(
		{
			"doctype": "Healthcare Service Unit",
			"healthcare_service_unit_name": _("Virtual") if virtual else doc.clinic_name,
			"is_group": 1,
			"is_virtual": int(virtual),
			"parent_healthcare_service_unit": _root_unit(company),
			"company": company,
		}
	).insert()
	if not virtual:
		frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": doc.clinic_name,
				"address_type": "Office",
				"address_line1": doc.address_line1,
				"city": doc.city,
				"pincode": doc.pincode,
				"country": doc.country,
				"company": company,
				"links": [
					{"link_doctype": "Company", "link_name": company},
					{"link_doctype": "Healthcare Service Unit", "link_name": unit.name},
				],
			}
		).insert()
	return unit.name


def _create_practitioner(doc, company: str, user: str | None) -> None:
	# Linked to the admin's user only for "Just me": Marley adds a Healthcare Practitioner User
	# Permission for all DocTypes, limiting the admin to that practitioner's records. For a clinic of
	# one that's the intent; an admin of a larger clinic would lose sight of colleagues' records.
	frappe.get_doc(
		{
			"doctype": "Healthcare Practitioner",
			"first_name": doc.first_name,
			"last_name": doc.last_name,
			"status": "Active",
			"company": company,
			"user_id": user,
		}
	).insert()


def _create_admin(doc, company: str):
	user = frappe.get_doc(
		{
			"doctype": "User",
			"email": doc.email,
			"first_name": doc.first_name,
			"last_name": doc.last_name,
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": role} for role in CLINIC_ADMIN_ROLES],  # never System Manager (ADR-002)
		}
	).insert()
	frappe.get_doc(
		{
			"doctype": "User Permission",
			"user": user.name,
			"allow": "Company",
			"for_value": company,
			"apply_to_all_doctypes": 1,
			"is_default": 1,
		}
	).insert()
	frappe.defaults.set_user_default("Company", company, user.name)
	return user


def _send_activation(doc, host: str) -> None:
	"""Email a single-use activation link on the clinic's platform subdomain (the admin signs in
	only on the clinic's addresses). Never on a clinic's own domain: whoever controls that domain's
	DNS would receive the token. Only the token's hash is kept; Frappe's short-lived reset key is
	made at the click."""
	if domain := passwords.held_domain(doc.email):
		# a clinic domain that no longer verifies: its mail may be in other hands
		frappe.throw(_("Mail to addresses on {0} is on hold: the domain no longer verifies.").format(domain))
	token = secrets.token_urlsafe(32)  # 256 bits
	days = cint(domains.settings().activation_days) or 7
	doc.update(
		{"activation_hash": _hash(token), "activation_expires_on": add_to_date(now_datetime(), days=days)}
	)  # saved with the signup when the build succeeds
	link = f"{_scheme()}://{host}/clinic-activate?token={token}"
	message = _(
		"Your clinic {0} is ready at {1}. Set your password to sign in: {2}<br><br>The link can be used"
		" once, within {3} days."
	).format(escape_html(doc.clinic_name), f"{_scheme()}://{host}", f'<a href="{link}">{link}</a>', days)
	_send_mail(doc.email, _("Your clinic is ready"), message)


# Reviewed guest endpoint (specs/003 US1): rate-limited, the clinic's own host only, single-use
# hashed token, one error text.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def activate(token: str) -> str:
	"""The new clinic admin's "clinic is ready" link: burn the token, make a fresh Frappe reset key
	and return the set-password page to go to. Frappe's short expiry starts now, not at the email."""
	_limit_per_ip("activate", ACTIVATIONS_PER_HOUR)
	name = _signup_by_activation(token)
	if not name:
		# A clinic staff invite's link (specs/011-staff-invites): the same page, endpoint, rate limit
		# and answers.
		from clinic_network import staff

		return staff.accept(token)
	doc = frappe.get_doc(SIGNUP, name, for_update=True)
	if (
		# compared again under the row lock: a resend may have replaced the token since the lookup
		not hmac.compare_digest(doc.activation_hash or "", _hash(token))
		or get_datetime(doc.activation_expires_on) < now_datetime()
		or not _on_platform_subdomain(doc)
		or not _awaits_activation(doc)
		# its mailbox is on a clinic domain that stopped verifying: the same answer, nothing burned
		or passwords.held_domain(doc.email)
	):
		_invalid_link()
	doc.update({"activation_hash": None, "activation_expires_on": None, "activated_on": now_datetime()})
	_save(doc)
	return set_password_page(doc.email)


def set_password_page(user: str) -> str:
	"""Frappe's set-password page with a fresh reset key (`_reset_password` sends no email), so
	Frappe's short expiry starts now, not when the activation email was sent."""
	key = parse_qs(urlparse(frappe.get_doc("User", user)._reset_password()).query)["key"][0]
	return f"/update-password?key={key}"


def _signup_by_activation(token: str | None) -> str | None:
	if not token:
		return None
	return frappe.db.get_value(SIGNUP, {"activation_hash": _hash(token), "status": PROVISIONED}, "name")


def _on_platform_subdomain(doc) -> bool:
	"""The request is on the clinic's verified platform subdomain: the only address activation
	links are sent to. Not another host of the clinic (its own domain's DNS is in other hands)."""
	if not tenancy.in_request():
		return False
	host = tenancy.normalise_host(frappe.local.request.host)
	return tenancy.request_clinic() == doc.company and host == passwords.platform_subdomain(doc.company)


def awaits_activation(doc) -> bool:
	"""Clinic Signup onload: offer Resend Activation Link while the admin has no password."""
	return doc.status == PROVISIONED and _awaits_activation(doc)


def _awaits_activation(doc) -> bool:
	"""The signup's admin is enabled, still staff of that clinic (and only it), and has no password."""
	return bool(
		frappe.db.get_value("User", doc.email, "enabled")
		and tenancy.user_clinics(doc.email) == {doc.company}
		and not _has_password(doc.email)
	)


def _has_password(user: str) -> bool:
	auth = frappe.qb.Table("__Auth")
	return bool(
		frappe.qb.from_(auth)
		.select(auth.name)
		.where((auth.doctype == "User") & (auth.name == user) & (auth.fieldname == "password"))
		.limit(1)
		.run()
	)


def _record_failure(signup: str, error: str, traceback: str) -> None:
	doc = frappe.get_doc(SIGNUP, signup, for_update=True)
	doc.update({"status": FAILED, "error": error})
	_save(doc)
	frappe.log_error(
		title=f"Clinic provisioning failed: {signup}",
		message=traceback,
		reference_doctype=SIGNUP,
		reference_name=signup,
	)
	domains.notify_platform_admins(
		_("Provisioning of {0} failed: {1}").format(doc.clinic_name, error), SIGNUP, signup
	)


@contextmanager
def _as_administrator():
	"""The job builds a Company and its users: a system action, queued by a guest's confirmation."""
	previous = frappe.session.user
	# Reviewed: only provision() (a background job) uses this; the session user is restored.
	frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
	try:
		yield
	finally:
		frappe.set_user(previous)  # nosemgrep: frappe-setuser


def _rollback() -> None:
	# A full rollback, not a savepoint: Frappe keeps after-commit callbacks across a savepoint
	# rollback, so a listener's queued job would still run for a clinic that doesn't exist.
	frappe.db.rollback()
	tenancy.clear_domain_cache()
	tenancy.clear_membership_cache()
	tenancy.clear_local_cache("clinic_data_keys")


def _commit() -> None:
	# Background job only: the clinic, or the failure record, is committed as one unit.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


# --- guards on records clinics edit -----------------------------------------------------------------


def _practitioner_user_allowed(doc, user: str | None = None) -> bool:
	"""`user_id` may name only staff of the practitioner's own clinic. A clinic member's new
	practitioner without a company yet gets the member's clinic (it is stamped after the permission
	check)."""
	kind, clinic = tenancy.access(user)
	linked = doc.get("user_id")
	company = doc.get("company") or (clinic if kind == tenancy.CLINIC else None)
	if not linked or company not in tenancy.clinic_companies():
		return True  # nothing linked, or not a clinic's practitioner: upstream behaviour
	if not doc.is_new() and linked == frappe.db.get_value("Healthcare Practitioner", doc.name, "user_id"):
		return True  # unchanged
	staff = frappe.db.exists("User Permission", {"user": linked, "allow": "Company", "for_value": company})
	return bool(staff) and tenancy.user_clinics(linked) == {company}


def _refuse_practitioner_user(exception=None):
	# The generic Link-to-User guard (user_links) runs first for clinic members; the same answer
	# keeps the two guards from telling a member which one refused.
	user_links.refuse(exception or frappe.ValidationError)


def practitioner_has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""has_permission for Healthcare Practitioner: the permission check is the only hook that runs
	before Frappe's link validation ("Could not find User ...") and Marley's own check (missing,
	disabled, already assigned), which would let any clinic admin probe other clinics' accounts
	through `user_id`. Every refusal gets one answer."""
	if ptype in ("create", "write") and tenancy.access(user)[0] != tenancy.ALL:
		if not _practitioner_user_allowed(doc, user):
			_refuse_practitioner_user(frappe.PermissionError)
	return True


def validate_practitioner_user(doc, method=None):
	"""before_validate: the same rule for code paths that skip the permission check."""
	if not frappe.flags.get("cross_clinic") and tenancy.access()[0] != tenancy.ALL:
		if not _practitioner_user_allowed(doc):
			_refuse_practitioner_user()


# --- daily job -------------------------------------------------------------------------------------


def expire_signups() -> None:
	"""Expire unconfirmed signups; delete unconfirmed and released ones after SIGNUP_RETENTION_DAYS
	(name, email and IP of people who never became a clinic). Held and Failed ones wait for a
	Platform Admin (provision or release)."""
	now = now_datetime()
	for name in frappe.get_all(
		SIGNUP, filters={"status": PENDING, "token_expires_on": ["<", now]}, pluck="name"
	):
		doc = frappe.get_doc(SIGNUP, name)
		doc.update({"status": EXPIRED, "token_hash": None})
		_save(doc)
	cutoff = add_to_date(now, days=-SIGNUP_RETENTION_DAYS)
	for name in frappe.get_all(
		SIGNUP,
		filters={"status": ["in", (PENDING, EXPIRED, RELEASED)], "creation": ["<", cutoff]},
		pluck="name",
	):
		# scheduler: runs as Administrator. Permanently: no Deleted Document copy of the name,
		# email, address and IP.
		frappe.delete_doc(SIGNUP, name, delete_permanently=True)


def requeue_stale() -> None:
	"""Hourly: queue again the Verified signups whose job was lost (a worker restart, a full
	queue). The job id deduplicates a job still queued; provision() does nothing once Provisioned."""
	cutoff = add_to_date(now_datetime(), hours=-1)
	for name in frappe.get_all(SIGNUP, filters={"status": VERIFIED, "modified": ["<", cutoff]}, pluck="name"):
		frappe.enqueue(
			"clinic_network.provisioning.provision",
			queue="long",
			timeout=1800,
			signup=name,
			job_id=f"clinic-provision-{name}",
			deduplicate=True,
		)


# --- internals -------------------------------------------------------------------------------------


def ip_bucket(ip: str | None) -> str:
	"""What a rate limit counts: the IPv4 address, or the IPv6 /64 (one subscriber's network)."""
	try:
		address = ipaddress.ip_address((ip or "").strip())
	except ValueError:
		return ip or "unknown"
	if address.version == 6:
		if address.ipv4_mapped:
			return str(address.ipv4_mapped)
		return str(ipaddress.ip_network(f"{address}/64", strict=False))
	return str(address)


def _limit_per_ip(endpoint: str, limit: int, seconds: int = 60 * 60) -> None:
	"""Frappe's rate_limit counts each full IPv6 address; this counts per /64. request_ip is the
	first X-Forwarded-For value: the proxy in front of the site must overwrite that header."""
	if not tenancy.in_request():
		return
	bucket = ip_bucket(getattr(frappe.local, "request_ip", None))
	key = frappe.cache.make_key(f"rl:clinic_network.provisioning.{endpoint}:{bucket}")
	frappe.cache.set(key, 0, ex=seconds, nx=True)  # nosemgrep: frappe-cache-breaks-multitenancy
	if frappe.cache.incrby(key, 1) > limit:
		frappe.throw(_("Too many requests. Please try again later."), frappe.RateLimitExceededError)


def _challenge_verifier():
	"""The `clinic_signup_challenge` hook (a CAPTCHA or Turnstile adapter), or None."""
	hooks = frappe.get_hooks("clinic_signup_challenge")
	return frappe.get_attr(hooks[-1]) if hooks else None


def _check_challenge(challenge: str | None) -> None:
	verifier = _challenge_verifier()
	if verifier and not verifier(challenge, getattr(frappe.local, "request_ip", None)):
		frappe.throw(_("Please complete the check and try again."))


def _hash(value: str) -> str:
	return hashlib.sha256((value or "").encode()).hexdigest()


def _mail_allowed(email: str) -> bool:
	"""At most MAILS_PER_ADDRESS signup emails per address per day, whatever the IP."""
	key = frappe.cache.make_key(f"clinic_network:signup_mail:{_hash(email)}")
	frappe.cache.set(key, 0, ex=24 * 60 * 60, nx=True)  # nosemgrep: frappe-cache-breaks-multitenancy
	return frappe.cache.incrby(key, 1) <= MAILS_PER_ADDRESS


def _scheme() -> str:
	return domains.settings().url_scheme or "https"


def _platform_url() -> str:
	return f"{_scheme()}://{domains.platform_domain()}"


def _save(doc) -> None:
	# Clinic Signup is a platform record that only this module changes, for a guest whose token
	# matched, a Platform Admin (only_for) or the job.
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


def _send_mail(recipient: str, subject: str, message: str) -> None:
	# Email Queue: sent only if the transaction commits.
	frappe.sendmail(recipients=[recipient], subject=subject, message=message)


def _confirmation_message(doc, link: str, hours: int) -> str:
	return _(
		"Someone asked to sign up {0} at {1}. If it was you, confirm your email address within {2} hours: {3}"
		"<br><br>If it wasn't you, ignore this email."
	).format(
		escape_html(doc.clinic_name),
		f"{doc.slug}.{domains.platform_domain()}",
		hours,
		f'<a href="{link}">{link}</a>',
	)


def _existing_account_message() -> str:
	return _(
		"Someone tried to sign up a clinic with this email address, which already has an account. If you"
		" already work with a clinic on the platform, sign in on your clinic's address. If it wasn't you,"
		" ignore this email."
	)
