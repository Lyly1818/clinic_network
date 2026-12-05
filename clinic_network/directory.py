"""The optional public directory of clinics and providers (spec 3.5, 2; specs/007-directory).

The only Guest read of clinic data in the app. It reads an explicit field allow-list (below), never
a permission-checked or wildcard read, builds a projection with exactly CLINIC_KEYS and
PROVIDER_KEYS, and caches it. The lifecycle status is read live on every call, so a clinic leaves
the directory the moment it stops being Trial or Active.

A provider is published only with their own consent (FR-008): the clinic proposes a row, and the
practitioner's linked user (Healthcare Practitioner.user_id), staff of that clinic only, consents
to the exact public name and specialty, and to their public profile (specs/035-public-profile), from
their consent page. They can withdraw at any time.

The public profiles are read through three Guest endpoints for the web client (`list_therapists`,
`get_therapist`, `therapist_photo`), from the same cached projection. Two more (`get_slots`,
`request_booking`) hand a published therapist to a clinical app's `clinic_directory_*` hooks
(specs/046-directory-booking): the app answers with open times or records a booking request.
"""

import hashlib
import ipaddress
import json
import re
from contextlib import suppress
from urllib.parse import urlparse

import frappe
import redis
from frappe import _
from frappe.utils import (
	add_days,
	cint,
	escape_html,
	flt,
	format_datetime,
	get_datetime,
	getdate,
	now_datetime,
	today,
)

from clinic_network import api, domains, lifecycle, provisioning, support_access, tenancy

LISTING = "Clinic Directory Listing"
PROVIDER = "Clinic Directory Provider"
SESSION_TYPE = "Clinic Directory Session Type"
LICENCE = "Clinic Directory Licence"
CONSENT = "Clinic Directory Consent"
PRACTITIONER = "Healthcare Practitioner"
ADMIN_ROLE = "Clinic Admin"
GIVEN, WITHDRAWN, SUPERSEDED = "Given", "Withdrawn", "Superseded"
LISTED_STATUSES = (lifecycle.TRIAL, lifecycle.ACTIVE)

CACHE_KEY = "clinic_network:directory"
GENERATION_KEY = "clinic_network:directory:generation"
LOCK_KEY = "clinic_network:directory:rebuild"
CACHE_SECONDS = 600  # backstop for changes made without document hooks
LOCK_SECONDS = 30  # a crashed rebuild frees the lock after this
LOCK_WAIT_SECONDS = 5  # then rebuild without the lock rather than keep a visitor waiting
LINK_NOTICE_DAYS = 30  # a consent by an account linked more recently than this is notified

CLINIC_KEYS = ("booking_link", "languages", "location", "name", "providers", "specialty", "virtual")
PROVIDER_KEYS = ("booking_link", "languages", "location", "name", "specialty", "virtual")
# A public therapist (list_therapists, get_therapist): the web client's row names (spec 035).
THERAPIST_KEYS = (
	"accepts_new_clients",
	"approach",
	"availability_exceptions",
	"availability_rules",
	"bio",
	"booking_link",
	"city",
	"clinic_name",
	"country",
	"formats",
	"free_consult",
	"full_name",
	"id",
	"instant_booking",
	"is_sample",
	"kind",
	"languages",
	"licences",
	"photo",
	"presence",
	"quote",
	"services",
	"slug",
	"specialities",
	"styles",
	"therapist_licences",
	"title",
	"years_experience",
)
# get_therapist adds the profile page's "Approach" and "Care details" text.
PROFILE_KEYS = ("ages", "also_helps_with", "approach_name", "approach_why", "care_types", "methods")
# The practitioner's own public fields: the consent covers them (with name and specialty). The
# clinic's settings (slug, location, formats, languages, prices, ...) may change without asking.
PERSONAL_FIELDS = (
	"title",
	"kind",
	"years_experience",
	"approach",
	"specialities",
	"styles",
	"quote",
	"bio",
	*PROFILE_KEYS,
)
KINDS = ("psychologist", "couples", "child")
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SLUG_LENGTH = (3, 60)
COUNTRY = re.compile(r"[A-Z]{2}")
BIO_LENGTH, QUOTE_LENGTH = 600, 280
# A photo is served from the platform's domain: only these, recognised by their first bytes (never
# SVG or anything a browser could run).
PHOTO_TYPES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG\r\n\x1a\n": "image/png"}
READS_PER_HOUR = 3600  # per IP; the web client's server reads from one address (spec 035)
BOOKINGS_PER_HOUR = 20  # booking requests per IP (spec 046)
BOOKINGS_PER_THERAPIST_HOUR = 10  # per published therapist: a script can't hold all their times
BOOKINGS_PER_PLATFORM_HOUR = 300  # all booking requests: a ceiling on what the platform sends
SLOT_DAYS = 31  # get_slots answers from today for at most this many days
MAX_SLOTS = 1000  # slots in one answer
MAX_HOURS_ROWS = 200  # weekly rules or exceptions in one answer
VALUE_LENGTHS = {"client_name": 140, "whatsapp_number": 32, "email": 140, "starts_at": 40}

# Hooks a clinical app implements for a published therapist (spec 046): each gets the therapist's
# company and practitioner, never a Guest's input for them; the first answer that isn't None wins.
AVAILABILITY_HOOK = "clinic_directory_availability"
SLOTS_HOOK = "clinic_directory_slots"
BOOKING_HOOK = "clinic_directory_booking_request"
RULE_KEYS = ("weekday", "start", "end", "timeZone")
EXCEPTION_KEYS = ("date", "start", "end", "kind")
EXCEPTION_KINDS = ("off", "extra")

# The allow-list: every field the directory reads. Nothing is read from Company or Patient.
LISTING_FIELDS = [
	"name",
	"company",
	"display_name",
	"specialty",
	"location",
	"virtual",
	"languages",
	"booking_link",
	"country",
	"currency",
]
PROVIDER_FIELDS = [
	"parent",
	"practitioner",
	"display_name",
	"specialty",
	"location",
	"virtual",
	"languages",
	"booking_link",
	"slug",
	"in_person",
	"photo",
	"instant_booking",
	"free_consult",
	"accepts_new_clients",
	*PERSONAL_FIELDS,
]
SESSION_TYPE_FIELDS = [
	"name",
	"parent",
	"practitioner",
	"session_name",
	"minutes",
	"format",
	"sessions_count",
	"price",
	"active",
]
LICENCE_FIELDS = ["parent", "practitioner", "country", "regulator", "number", "expires_on"]
PRACTITIONER_FIELDS = ["name", "company", "practitioner_name", "user_id"]
CONSENT_FIELDS = [
	"company",
	"practitioner",
	"user",
	"published_name",
	"published_specialty",
	"published_profile",
]


# --- values ----------------------------------------------------------------------------------------


def is_https_url(value: str | None) -> bool:
	url = urlparse((value or "").strip())
	return url.scheme == "https" and bool(url.netloc) and not any(c.isspace() for c in value)


def validate_booking_link(value: str | None, label: str) -> None:
	if value and not is_https_url(value):
		frappe.throw(_("{0} must be a web address starting with https://").format(label))


def normalise_languages(value: str | None) -> str:
	"""'english,  French ,' -> 'English, French' (duplicates dropped, order kept)."""
	seen = []
	for part in (value or "").split(","):
		part = part.strip()
		part = part[:1].upper() + part[1:]
		if part and part.casefold() not in (s.casefold() for s in seen):
			seen.append(part)
	return ", ".join(seen)


def _languages(value: str | None) -> list[str]:
	return [part for part in normalise_languages(value).split(", ") if part]


def _link(value: str | None) -> str | None:
	return value.strip() if is_https_url(value) else None  # checked again: never render another scheme


def provider_name(row, practitioner_name: str | None) -> str | None:
	"""The provider's public name: the row's Public Name, else the practitioner's name."""
	return (row.get("display_name") or "").strip() or practitioner_name or None


def provider_specialty(row) -> str | None:
	return (row.get("specialty") or "").strip() or None


def _text(value) -> str | None:
	if isinstance(value, str) or value is None:
		return (value or "").strip() or None
	return value


def _licence(row) -> dict:
	return {
		"country": _text(row.get("country")),
		"regulator": _text(row.get("regulator")),
		"number": _text(row.get("number")),
		"expires_on": str(row.expires_on) if row.get("expires_on") else None,
	}


def personal_profile(row, licences=(), photo_hash: str | None = None) -> str:
	"""The practitioner's own public fields as canonical JSON: what a consent covers besides the
	name and specialty. `licences`: theirs; `photo_hash`: the photo's content hash."""
	profile = {field: _text(row.get(field)) for field in PERSONAL_FIELDS}
	profile["years_experience"] = cint(row.get("years_experience")) or None
	profile["photo"] = photo_hash
	profile["licences"] = sorted(
		(_licence(licence) for licence in licences), key=lambda d: json.dumps(d, sort_keys=True)
	)
	return json.dumps(profile, sort_keys=True, separators=(",", ":"))


# A consent given before profiles covers a row whose personal fields are all empty.
EMPTY_PROFILE = personal_profile({})


def _same_profile(consented: str | None, current: str) -> bool:
	"""Whether two personal profiles hold the same values. Compared field by field, a missing or empty
	value reading as None: a field added later doesn't void the consents given before it."""
	a, b = json.loads(consented or EMPTY_PROFILE), json.loads(current)
	return all((a.get(key) or None) == (b.get(key) or None) for key in a.keys() | b.keys())


def consent_covers(consent, name: str | None, specialty: str | None, profile: str = EMPTY_PROFILE) -> bool:
	"""A consent covers a row while its public name, specialty and personal profile are the ones
	consented to."""
	return (
		(consent.published_name or "") == (name or "")
		and (consent.published_specialty or "") == (specialty or "")
		and _same_profile(consent.get("published_profile"), profile)
	)


# --- who may publish ---------------------------------------------------------------------------------


def check_may_list(doc) -> None:
	"""Clinic Directory Listing validate: only the clinic's own Clinic Admin turns `listed` on.
	System Manager and Administrator (access class `all`) can't publish a clinic, nor can anyone
	inside a cross_clinic block; anyone with write can still turn it off."""
	if not doc.listed:
		return
	if not doc.is_new() and frappe.db.get_value(LISTING, doc.name, "listed"):
		return  # already on: editing a listed clinic's text isn't publishing it
	kind, clinic = tenancy.access()
	if kind != tenancy.CLINIC or clinic != doc.company or ADMIN_ROLE not in frappe.get_roles():
		frappe.throw(
			_("Only the clinic's own Clinic Admin can show the clinic in the directory."),
			frappe.PermissionError,
		)


def fill_provider_specialty(row) -> None:
	"""An empty specialty is filled from the practitioner's Medical Department on save, so what is
	published is on the row, visible and editable (and covered by the provider's consent)."""
	if not provider_specialty(row) and row.practitioner:
		row.specialty = frappe.db.get_value(PRACTITIONER, row.practitioner, "department") or None


# --- public profiles: what a listing must hold (spec 035) -------------------------------------------


def photo_type(content: bytes | None) -> str | None:
	"""The image type of a photo from its first bytes: JPEG, PNG or WebP, else None."""
	content = content or b""
	if isinstance(content, str):  # File.get_content decodes what reads as text
		content = content.encode()
	for magic, kind in PHOTO_TYPES.items():
		if content.startswith(magic):
			return kind
	if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
		return "image/webp"
	return None


def _photo_file(listing: str, file_url: str | None):
	"""The File a provider row's photo names, if it is attached to this listing (else None)."""
	if not file_url:
		return None
	return frappe.db.get_value(
		"File",
		{"file_url": file_url, "attached_to_doctype": LISTING, "attached_to_name": listing, "is_folder": 0},
		["name", "content_hash"],
		as_dict=True,
	)


def _slug_taken(slug: str, listing: str) -> bool:
	"""Whether another listing (any clinic's) uses `slug`. Reads only whether one exists."""
	with api.cross_clinic("Directory: check that a profile address is free"):
		return bool(
			frappe.get_all(
				PROVIDER,
				filters={"parenttype": LISTING, "slug": slug, "parent": ["!=", listing]},
				limit=1,
				pluck="name",
			)
		)


def validate_profiles(doc) -> None:
	"""Clinic Directory Listing validate: the public profile fields, session types and licences."""
	doc.country = (doc.country or "").strip().upper() or None
	if doc.country and not COUNTRY.fullmatch(doc.country):
		frappe.throw(_("Country must be a two-letter code, such as ZA."))
	before = doc.get_doc_before_save()
	old_slugs = {row.name: row.slug for row in (before.providers if before else [])}
	providers, seen = set(), set()
	for row in doc.providers:
		providers.add(row.practitioner)
		row.slug = (row.slug or "").strip() or None
		for field in ("specialities", "styles"):
			row.set(field, normalise_languages(row.get(field)) or None)
		label = _("Row {0}").format(row.idx)
		if len(row.bio or "") > BIO_LENGTH:
			frappe.throw(_("{0}: the bio has at most {1} characters.").format(label, BIO_LENGTH))
		if len(row.quote or "") > QUOTE_LENGTH:
			frappe.throw(_("{0}: the quote has at most {1} characters.").format(label, QUOTE_LENGTH))
		if row.photo and (not before or row.photo != _before_value(before, row, "photo")):
			_validate_photo(doc.name, row.photo, label)
		if not row.slug:
			continue
		if not (SLUG_LENGTH[0] <= len(row.slug) <= SLUG_LENGTH[1] and SLUG.fullmatch(row.slug)):
			frappe.throw(
				_(
					"{0}: the address must be {1} to {2} lower-case letters or digits, in words joined by "
					"single hyphens (for example amira-k)."
				).format(label, *SLUG_LENGTH)
			)
		if row.slug in seen or (row.slug != old_slugs.get(row.name) and _slug_taken(row.slug, doc.name)):
			frappe.throw(_("The address {0} is taken. Please choose another.").format(row.slug))
		seen.add(row.slug)
		if not (row.title or "").strip() or row.kind not in KINDS or cint(row.years_experience) <= 0:
			frappe.throw(
				_("{0}: a public profile needs a title, a kind and the years of experience.").format(label)
			)
		if not (row.virtual or row.in_person):
			frappe.throw(_("{0}: a public profile offers virtual or in-person sessions.").format(label))
		if not doc.country:
			frappe.throw(_("A public profile needs the listing's country."))
	for row in doc.session_types:
		label = _("Session type row {0}").format(row.idx)
		if row.practitioner not in providers:
			frappe.throw(_("{0}: the practitioner isn't a provider in this listing.").format(label))
		if cint(row.minutes) <= 0:
			frappe.throw(_("{0}: the length must be more than 0 minutes.").format(label))
		if row.sessions_count in (None, ""):
			row.sessions_count = 1
		if cint(row.sessions_count) < 1:
			frappe.throw(_("{0}: a session type has at least 1 session.").format(label))
		if flt(row.price) < 0:
			frappe.throw(_("{0}: the price can't be negative.").format(label))
		if flt(row.price) and not doc.currency:
			frappe.throw(_("Choose the currency of the session prices."))
		row.currency = doc.currency
	for row in doc.licences:
		row.country = (row.country or "").strip().upper()
		if row.practitioner not in providers:
			frappe.throw(
				_("Licence row {0}: the practitioner isn't a provider in this listing.").format(row.idx)
			)
		if not COUNTRY.fullmatch(row.country):
			frappe.throw(_("Licence row {0}: country must be a two-letter code, such as ZA.").format(row.idx))


def _before_value(before, row, field):
	for old in before.providers:
		if old.name == row.name:
			return old.get(field)
	return None


def _validate_photo(listing: str, file_url: str, label: str) -> None:
	file = _photo_file(listing, file_url)
	if not file:
		frappe.throw(_("{0}: upload the photo to this listing.").format(label))
	if not photo_type(frappe.get_doc("File", file.name).get_content()):
		frappe.throw(_("{0}: the photo must be a JPEG, PNG or WebP image.").format(label))


# --- build (cached) --------------------------------------------------------------------------------


def _staff_only_of(users: set[str], company_of: dict[str, str]) -> set[str]:
	"""Users that are enabled staff (a Company User Permission) of their clinic and of no other
	clinic, and are linked to exactly one practitioner. Runs inside the build's cross_clinic block."""
	if not users:
		return set()
	enabled = set(frappe.get_all("User", filters={"name": ["in", list(users)], "enabled": 1}, pluck="name"))
	staff: dict[str, set[str]] = {}
	for p in frappe.get_all(
		"User Permission",
		filters={"user": ["in", list(users)], "allow": "Company"},
		fields=["user", "for_value"],
	):
		staff.setdefault(p.user, set()).add(p.for_value)
	links: dict[str, int] = {}
	for user in frappe.get_all(PRACTITIONER, filters={"user_id": ["in", list(users)]}, pluck="user_id"):
		links[user] = links.get(user, 0) + 1
	return {
		user
		for user in users & enabled
		if company_of[user] in staff.get(user, ())
		and tenancy.user_clinics(user) == {company_of[user]}
		and links.get(user) == 1
	}


def _build() -> list[dict]:
	"""Opted-in clinics with their proposed, consented, Active providers, from the allow-listed
	fields. Spans clinics by nature, so it runs inside a logged cross_clinic block (once per
	rebuild)."""
	with api.cross_clinic("Public directory: build the list of opted-in clinics and providers"):
		listings = frappe.get_all(LISTING, filters={"listed": 1}, fields=LISTING_FIELDS)
		rows = frappe.get_all(
			PROVIDER,
			filters={
				"parenttype": LISTING,
				"parent": ["in", [d.name for d in listings] or [""]],
				"listed": 1,
			},
			fields=PROVIDER_FIELDS,
			order_by="idx asc",
		)
		practitioners = {
			p.name: p
			for p in frappe.get_all(
				PRACTITIONER,
				filters={"name": ["in", [r.practitioner for r in rows] or [""]], "status": "Active"},
				fields=PRACTITIONER_FIELDS,
			)
		}
		consents = {}
		for c in frappe.get_all(
			CONSENT,
			filters={"status": GIVEN, "practitioner": ["in", list(practitioners) or [""]]},
			fields=CONSENT_FIELDS,
			order_by="consented_on desc, creation desc",
		):
			consents.setdefault((c.company, c.practitioner), c)  # the latest one
		consenting = _staff_only_of(
			{c.user for c in consents.values()}, {c.user: c.company for c in consents.values()}
		)
		parents = {"parenttype": LISTING, "parent": ["in", [d.name for d in listings] or [""]]}
		session_types = frappe.get_all(
			SESSION_TYPE, filters={**parents, "active": 1}, fields=SESSION_TYPE_FIELDS, order_by="idx asc"
		)
		licences = frappe.get_all(LICENCE, filters=parents, fields=LICENCE_FIELDS, order_by="idx asc")
		photos = {
			(row.parent, row.photo): file for row in rows if (file := _photo_file(row.parent, row.photo))
		}
		fractions = {
			c.name: cint(c.fraction_units) or 100
			for c in frappe.get_all(
				"Currency",
				filters={"name": ["in", [d.currency for d in listings if d.currency] or [""]]},
				fields=["name", "fraction_units"],
			)
		}
	built = []
	for listing in listings:
		clinic = {
			"name": listing.display_name,
			"specialty": listing.specialty or None,
			"location": listing.location or None,
			"virtual": bool(listing.virtual),
			"languages": _languages(listing.languages),
			"booking_link": _link(listing.booking_link),
		}
		providers, therapists = [], []
		for row in rows:
			practitioner = practitioners.get(row.practitioner)
			if row.parent != listing.name or not practitioner or practitioner.company != listing.company:
				continue
			consent = consents.get((listing.company, practitioner.name))
			name, specialty = provider_name(row, practitioner.practitioner_name), provider_specialty(row)
			own_licences = [
				licence
				for licence in licences
				if licence.parent == listing.name and licence.practitioner == practitioner.name
			]
			photo = photos.get((listing.name, row.photo))
			profile = personal_profile(row, own_licences, photo.content_hash if photo else None)
			if (
				not consent
				or not practitioner.user_id
				or consent.user != practitioner.user_id  # the link moved to another account
				or consent.user not in consenting
				or not consent_covers(consent, name, specialty, profile)  # changed: needs fresh consent
			):
				continue
			provider = {
				"name": name,
				"specialty": specialty,
				"location": row.location or clinic["location"],
				"virtual": bool(row.virtual),
				"languages": _languages(row.languages) or clinic["languages"],
				"booking_link": _link(row.booking_link) or clinic["booking_link"],
			}
			providers.append(provider)
			own_sessions = [
				s for s in session_types if s.parent == listing.name and s.practitioner == practitioner.name
			]
			if therapist := _therapist(
				listing,
				row,
				provider,
				own_sessions,
				own_licences,
				photo,
				fractions.get(listing.currency, 100),
			):
				therapists.append(therapist)
		providers.sort(key=lambda p: (p["name"] or "").casefold())
		therapists.sort(key=lambda t: (t["entry"]["full_name"] or "").casefold())
		# `company` stays out of the public entry: kept beside it for the live status check only
		built.append(
			{
				"company": listing.company,
				"entry": {**clinic, "providers": providers},
				"therapists": therapists,
			}
		)
	built.sort(key=lambda b: (b["entry"]["name"] or "").casefold())
	return built


def _therapist(listing, row, provider: dict, sessions, licences, photo, fraction: int) -> dict | None:
	"""A published provider as a public therapist (THERAPIST_KEYS, and PROFILE_KEYS apart), or None
	when the row has no address or lacks what the web client needs. `photo` (the File's name and
	content hash) stays beside the entry, never in it."""
	formats = [f for f, on in (("virtual", row.virtual), ("in_person", row.in_person)) if on]
	if (
		not row.slug
		or not (row.title or "").strip()
		or row.kind not in KINDS
		or cint(row.years_experience) <= 0
		or not formats
		or not provider["languages"]
		or not listing.country
	):
		return None
	current = [
		licence
		for licence in licences
		if not licence.expires_on or getdate(licence.expires_on) >= getdate(today())
	]
	entry = {
		"id": row.slug,
		"slug": row.slug,
		"full_name": provider["name"],
		"title": row.title.strip(),
		"kind": row.kind,
		"approach": (row.approach or "").strip(),
		"specialities": _languages(row.specialities)
		or ([provider["specialty"]] if provider["specialty"] else []),
		"languages": provider["languages"],
		"city": provider["location"],
		"country": listing.country,
		"formats": formats,
		"years_experience": cint(row.years_experience),
		"styles": _languages(row.styles),
		"quote": (row.quote or "").strip(),
		"instant_booking": bool(row.instant_booking),
		"free_consult": bool(row.free_consult),
		"is_sample": False,
		"presence": {"live": False},
		"therapist_licences": [{"country": licence.country, "number": licence.number} for licence in current],
		"licences": [
			{
				"country": licence.country,
				"regulator": licence.regulator or None,
				"number": licence.number or None,
				"expires_at": str(licence.expires_on) if licence.expires_on else None,
			}
			for licence in current
		],
		"services": [
			{
				"id": s.name,
				"name": s.session_name,
				"minutes": cint(s.minutes),
				"format": s.format or None,
				"sessions_count": cint(s.sessions_count) or 1,
				"price_minor": round(flt(s.price) * fraction) if flt(s.price) else None,
				"currency": listing.currency if flt(s.price) else None,
				"active": True,
			}
			for s in sessions
		],
		"availability_rules": [],  # the schedule's, with slots (card A6)
		"availability_exceptions": [],
		"bio": (row.bio or "").strip() or None,
		"photo": (
			f"/api/method/clinic_network.directory.therapist_photo?slug={row.slug}&v={photo.content_hash[:12]}"
			if photo
			else None
		),
		"accepts_new_clients": bool(row.accepts_new_clients),
		"booking_link": provider["booking_link"],
		"clinic_name": listing.display_name,
	}
	profile = {field: (row.get(field) or "").strip() for field in PROFILE_KEYS}
	# the practitioner stays beside the entry, for the clinical app's hooks only (spec 046)
	return {
		"entry": entry,
		"profile": profile,
		"photo": dict(photo) if photo else None,
		"practitioner": row.practitioner,
	}


def _generation() -> int | None:
	"""The cache generation, bumped on every change after it commits. None: Redis is unreachable
	(nothing is cached then)."""
	try:
		key = frappe.cache.make_key(GENERATION_KEY)  # per site
		# A raw read of the INCR counter: get_value would unpickle it.
		value = frappe.cache.get(key)  # nosemgrep: frappe-cache-breaks-multitenancy
		return int(value or 0)
	except redis.exceptions.RedisError:
		return None


def _cached_for(generation: int | None) -> list[dict] | None:
	"""The cached build if it was built at `generation`. A build started before a change committed
	carries the older generation, so it is never served after the change (the rebuild race)."""
	if generation is None:
		return None
	cached = frappe.cache.get_value(CACHE_KEY, expires=True, use_local_cache=False)
	if isinstance(cached, dict) and cached.get("generation") == generation:
		return cached["built"]
	return None


def _cached() -> list[dict]:
	built = _cached_for(_generation())
	if built is not None:
		return built
	# One rebuild at a time (one Cross Clinic Access Log row, not one per waiting visitor)
	lock = frappe.cache.lock(
		frappe.cache.make_key(LOCK_KEY), timeout=LOCK_SECONDS, blocking_timeout=LOCK_WAIT_SECONDS
	)
	try:
		locked = lock.acquire()
	except redis.exceptions.RedisError:
		locked = False
	try:
		generation = _generation()  # read before the build: a change committing during it bumps it
		if locked and (built := _cached_for(generation)) is not None:
			return built  # built by the visitor we waited for
		cacheable = _fresh_snapshot()
		built = _build()
		if generation is not None and cacheable:
			frappe.cache.set_value(
				CACHE_KEY, {"generation": generation, "built": built}, expires_in_sec=CACHE_SECONDS
			)
		return built
	finally:
		if locked:
			with suppress(redis.exceptions.RedisError):
				lock.release()


def _fresh_snapshot() -> bool:
	"""Make the build read what is committed now, after the generation was read. MariaDB runs at
	REPEATABLE READ: a transaction keeps the snapshot of its first read, so a build in a request
	that read anything before a withdrawal committed would see the withdrawn provider and be
	tagged with the generation bumped after that commit (served for up to CACHE_SECONDS).

	A transaction that hasn't written and has no commit callbacks queued has nothing to keep: it is
	rolled back, and the build's first read starts a new snapshot. Any other keeps its snapshot (and
	its writes and callbacks), and its build is not cached. Returns whether the build may be cached. In tests the test's own
	transaction always holds the fixtures' writes; the build is cached there so the cache can be
	tested (TestPageEndToEnd covers the rollback with a second connection)."""
	db = frappe.db
	if not (
		db.transaction_writes
		or len(db.after_commit)  # a rollback would drop them (as frappe.db.read_only() checks)
		or len(db.before_commit)
		or db._disable_transaction_control
		or db.in_read_only_transaction
	):
		db.rollback()
		return True
	return bool(frappe.flags.in_test)


def _invalidate():
	with suppress(redis.exceptions.RedisError):
		frappe.cache.incr(frappe.cache.make_key(GENERATION_KEY))
	frappe.cache.delete_value(CACHE_KEY)


def clear_cache(doc=None, method=None, *args, **kwargs):
	"""doc_events: invalidate now, and again when the transaction ends. The bump after commit is
	what matters: a rebuild that read the data before the commit is tagged with an older
	generation and is never served (a withdrawal can't be undone by a racing rebuild).
	`after_rename` passes (old, new, merge) as well; they are not needed (specs/045)."""
	_invalidate()
	if getattr(frappe.local, "db", None):
		frappe.db.after_commit.add(_invalidate)
		frappe.db.after_rollback.add(_invalidate)


# --- public view -----------------------------------------------------------------------------------


def on_platform_host() -> bool:
	"""The request is on the configured platform domain itself (not a clinic's domain, nor any other
	host pointed at the site, such as a custom domain still waiting for verification)."""
	base = domains.platform_domain()
	return bool(base) and tenancy.normalise_host(frappe.local.request.host) == base


def _matches(entry: dict, q: str) -> bool:
	def text(e):
		return " ".join([e["name"] or "", e["specialty"] or "", e["location"] or "", *e["languages"]])

	return q in " ".join([text(entry), *(text(p) for p in entry["providers"])]).casefold()


def public_entries(q: str | None = None, virtual: bool = False) -> list[dict]:
	"""The directory as the public may read it: listed clinics in Trial or Active (status read now),
	each with exactly CLINIC_KEYS, its consented providers with exactly PROVIDER_KEYS."""
	entries = []
	for built in _cached():
		if lifecycle.status_of(built["company"]) not in LISTED_STATUSES:
			continue
		entry = {**built["entry"], "providers": [dict(p) for p in built["entry"]["providers"]]}
		if virtual:
			entry["providers"] = [p for p in entry["providers"] if p["virtual"]]
			if not entry["virtual"] and not entry["providers"]:
				continue
		if q and not _matches(entry, q.strip().casefold()):
			continue
		entries.append(entry)
	return entries


# --- public profiles (Guest endpoints for the web client; spec 035) ------------------------------------


def _limit_reads() -> None:
	"""READS_PER_HOUR per IP (IPv4 address or IPv6 /64), across the three endpoints."""
	if not tenancy.in_request():
		return
	bucket = provisioning.ip_bucket(getattr(frappe.local, "request_ip", None))
	key = frappe.cache.make_key(f"rl:clinic_network.directory.reads:{bucket}")
	frappe.cache.set(key, 0, ex=60 * 60, nx=True)  # nosemgrep: frappe-cache-breaks-multitenancy
	if frappe.cache.incrby(key, 1) > READS_PER_HOUR:
		frappe.throw(_("Too many requests. Please try again later."), frappe.RateLimitExceededError)


def _public_therapists() -> list[dict]:
	"""The published therapists (with their profile text and photo beside each), on the platform's
	own domain only; a clinic's address, or any other host, lists none."""
	_limit_reads()
	if not tenancy.in_request() or tenancy.request_clinic() or not on_platform_host():
		return []
	return [
		{**therapist, "company": built["company"]}
		for built in _cached()
		if lifecycle.status_of(built["company"]) in LISTED_STATUSES
		for therapist in built.get("therapists") or []
	]


def _copy(entry: dict) -> dict:
	return json.loads(json.dumps(entry))  # the cached build is never handed out


def _find(slug) -> dict | None:
	if not isinstance(slug, str) or not slug:
		_public_therapists()  # still counted
		return None
	return next((t for t in _public_therapists() if t["entry"]["slug"] == slug), None)


# Reviewed guest endpoints (spec 035): rate-limited, platform host only, read only the cached
# projection of consented providers (the allow-list above).
@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def list_therapists() -> list[dict]:
	"""Every published therapist, with exactly THERAPIST_KEYS, by name."""
	therapists = [_with_hours(t) for t in _public_therapists()]
	return sorted(therapists, key=lambda t: (t["full_name"] or "").casefold())


@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def get_therapist(slug: str | None = None) -> dict | None:
	"""One published therapist with THERAPIST_KEYS and PROFILE_KEYS; None for unknown and
	unpublished alike."""
	therapist = _find(slug)
	return {**_with_hours(therapist), **therapist["profile"]} if therapist else None


@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def therapist_photo(slug: str | None = None, v: str | None = None) -> None:
	"""The photo of a published therapist, inline; 404 otherwise. The one clinic file a Guest can
	read: only the File the consented row names, only while its content is the one consented to."""
	therapist = _find(slug)
	_serve_photo(therapist and therapist["photo"], slug)


# --- open slots and booking requests (spec 046) ------------------------------------------------------


def _first_answer(hook: str, *args):
	"""The first answer that isn't None. Only a Guest's request reaches the clinical app: its hooks
	run as the caller, and a signed-in caller (a platform operator) would read with their own
	permissions. Swapping the session user mid-request isn't safe (`frappe.set_user` resets the
	request's form and session), so a signed-in caller gets no hours, no slots and no booking."""
	if frappe.session.user != "Guest":
		return None
	for path in frappe.get_hooks(hook) or []:
		answer = frappe.get_attr(path)(*args)
		if answer is not None:
			return answer
	return None


def _quietly(hook: str, *args):
	"""A read hook's answer, or None when it fails: logged, never shown to the Guest."""
	try:
		return _first_answer(hook, *args)
	except Exception:
		frappe.clear_messages()
		frappe.log_error(title=f"Directory hook {hook} failed")
		return None


_TIME = re.compile(r"\d{2}:\d{2}(:\d{2})?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ZONE = re.compile(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*")
# Each public value's check (the web client's WeeklyRule and AvailabilityException).
_VALUES = {
	"weekday": lambda v: type(v) is int and 1 <= v <= 7,
	"start": lambda v: isinstance(v, str) and bool(_TIME.fullmatch(v)),
	"end": lambda v: isinstance(v, str) and bool(_TIME.fullmatch(v)),
	"timeZone": lambda v: isinstance(v, str) and len(v) <= 64 and bool(_ZONE.fullmatch(v)),
	"date": lambda v: isinstance(v, str) and bool(_DATE.fullmatch(v)),
	"kind": lambda v: v in EXCEPTION_KINDS,
}


def _only(rows, keys, required) -> list[dict]:
	"""`rows` as dicts with at most `keys`, each value of the public type: a hook's answer never adds
	a key or free text to the public shape. A row missing a `required` key, or with a bad value, is
	dropped."""
	if not isinstance(rows, list | tuple):
		return []
	kept = []
	for row in rows[:MAX_HOURS_ROWS]:
		if not isinstance(row, dict) or not all(k in row for k in required):
			continue
		if all(_VALUES[k](row[k]) for k in keys if k in row):
			kept.append({k: row[k] for k in keys if k in row})
	return kept


def _with_hours(therapist: dict) -> dict:
	"""The public entry with the clinical app's weekly hours and time off (read per request: they
	change outside the directory's documents)."""
	entry = _copy(therapist["entry"])
	hours = _quietly(AVAILABILITY_HOOK, therapist["company"], therapist["practitioner"])
	hours = hours if isinstance(hours, dict) else {}
	entry["availability_rules"] = _only(hours.get("rules"), RULE_KEYS, RULE_KEYS)
	entry["availability_exceptions"] = _only(hours.get("exceptions"), EXCEPTION_KEYS, ("date", "kind"))
	return entry


def _service(therapist: dict, service) -> dict | None:
	"""One of the therapist's published (active) session types: `service` is its `id`; None picks
	the first."""
	services = [s for s in therapist["entry"]["services"] if cint(s.get("minutes")) > 0]
	if service in (None, ""):
		return services[0] if services else None
	return next((s for s in services if s["id"] == service), None)


def _bookable(therapist: dict | None) -> bool:
	"""Published, accepting new clients, and booked through Lumen (no outside booking link)."""
	entry = therapist and therapist["entry"]
	return bool(entry and entry["accepts_new_clients"] and not entry["booking_link"])


def _date_range(from_date, to_date) -> tuple[str, str] | None:
	"""From today (or `from_date`) for at most SLOT_DAYS days; None for anything else."""
	first, last = (from_date or None), (to_date or None)
	for value in (first, last):
		if value is not None and not (isinstance(value, str) and _DATE.fullmatch(value)):
			return None
	try:
		start = max(getdate(first or today()), getdate(today()))
		end = getdate(last) if last else add_days(start, SLOT_DAYS - 1)
	except Exception:
		return None
	if end < start or (end - start).days >= SLOT_DAYS:
		return None
	return str(start), str(end)


# Reviewed guest endpoint (spec 046): A2's rules (platform host, published therapist, reads limit);
# the minutes are the published session type's, and the clinical app gets the therapist's company
# and practitioner from the projection.
@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def get_slots(
	slug: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	service: str | None = None,
) -> list[dict]:
	"""A published therapist's open slots for one of their session types, as
	[{"starts_at", "ends_at"}] ISO UTC; [] for an unknown or unpublished slug or service, a
	therapist who takes no booking requests here, or a range outside today + SLOT_DAYS."""
	therapist = _find(slug)
	session = _bookable(therapist) and _service(therapist, service)
	dates = _date_range(from_date, to_date)
	if not session or not dates:
		return []
	slots = _quietly(
		SLOTS_HOOK, therapist["company"], therapist["practitioner"], *dates, cint(session["minutes"])
	)
	if not isinstance(slots, list | tuple):
		return []
	return [
		{"starts_at": slot["starts_at"], "ends_at": slot["ends_at"]}
		for slot in slots[:MAX_SLOTS]
		if isinstance(slot, dict)
		and isinstance(slot.get("starts_at"), str)
		and isinstance(slot.get("ends_at"), str)
		and len(slot["starts_at"]) <= 32
		and len(slot["ends_at"]) <= 32
	]


def _count(name: str, limit: int) -> None:
	key = frappe.cache.make_key(f"rl:clinic_network.directory.{name}")
	frappe.cache.set(key, 0, ex=60 * 60, nx=True)  # nosemgrep: frappe-cache-breaks-multitenancy
	if frappe.cache.incrby(key, 1) > limit:
		frappe.throw(_("Too many requests. Please try again later."), frappe.RateLimitExceededError)


def _ip_bucket() -> str:
	"""The IPv4 address or IPv6 /64; every address that doesn't parse shares one counter, so a
	forged header can't open a fresh one."""
	ip = (getattr(frappe.local, "request_ip", None) or "").strip()
	try:
		ipaddress.ip_address(ip)
	except ValueError:
		return "unparsed"
	return provisioning.ip_bucket(ip)


def _limit_bookings(slug: str | None = None) -> None:
	"""Per IP, then per therapist and for the whole platform (each per hour): a script can't hold
	all of one therapist's times, nor send through the platform at volume."""
	if not tenancy.in_request():
		return
	if slug is None:
		_count(f"bookings:{_ip_bucket()}", BOOKINGS_PER_HOUR)
		_count("bookings-platform", BOOKINGS_PER_PLATFORM_HOUR)
	else:
		_count(f"bookings-slug:{hashlib.sha256(slug.encode()).hexdigest()}", BOOKINGS_PER_THERAPIST_HOUR)


def _check_challenge(challenge) -> None:
	"""The signup's challenge hook (`clinic_signup_challenge`, a CAPTCHA or Turnstile adapter)."""
	hooks = frappe.get_hooks("clinic_signup_challenge")
	verifier = frappe.get_attr(hooks[-1]) if hooks else None
	if verifier and not verifier(challenge, getattr(frappe.local, "request_ip", None)):
		frappe.throw(_("Please complete the check and try again."))


def _cannot_book():
	# One message for unknown, unpublished, not accepting and outside booking alike.
	frappe.throw(_("This therapist can't take booking requests here."))


def _check_lengths(values: dict) -> None:
	for field, limit in VALUE_LENGTHS.items():
		value = values.get(field)
		if value is not None and (not isinstance(value, str) or len(value) > limit):
			frappe.throw(_("Please check your details."))


def _ask(therapist: dict, values: dict) -> dict:
	"""The booking hook's answer. A refusal the app raises with `frappe.throw` (a plain
	ValidationError) reaches the Guest as it is; any other error is logged and answered with one
	message, so no DocType, record name or field reaches them."""
	try:
		answer = _first_answer(BOOKING_HOOK, therapist["company"], therapist["practitioner"], values)
	except frappe.RateLimitExceededError:
		raise
	except Exception as error:
		if type(error) is frappe.ValidationError:
			raise
		frappe.clear_messages()
		frappe.log_error(title=f"Directory hook {BOOKING_HOOK} failed")
		frappe.throw(_("We couldn't record your request. Please try again later."))
	if not isinstance(answer, dict) or not answer.get("reference") or not answer.get("held_until"):
		_cannot_book()
	return answer


# Reviewed guest endpoint (spec 046): rate-limited and challenged before anything is read; then
# A2's rules; the clinical app validates the Guest's values and records the request.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def request_booking(
	slug: str | None = None,
	service: str | None = None,
	starts_at: str | None = None,
	client_name: str | None = None,
	whatsapp_number: str | None = None,
	email: str | None = None,
	consent_to_contact: bool | int | str | None = 0,
	challenge: str | None = None,
) -> dict:
	"""Ask a published therapist for one open slot. Returns {"reference", "held_until"}."""
	_limit_bookings()
	_check_challenge(challenge)
	therapist = _find(slug)
	if not _bookable(therapist):
		_cannot_book()
	session = _service(therapist, service) if service else None
	if not session:
		frappe.throw(_("Please choose a session."))
	values = {
		"client_name": client_name,
		"whatsapp_number": whatsapp_number,
		"email": email or None,
		"starts_at": starts_at,
		"minutes": cint(session["minutes"]),
		"session_name": session["name"],
		"session_format": session["format"],
		"consent_to_contact": consent_to_contact in (1, True, "1", "true"),
	}
	_check_lengths(values)
	_limit_bookings(slug)
	answer = _ask(therapist, values)
	return {"reference": str(answer["reference"]), "held_until": str(answer["held_until"])}


def _serve_photo(photo: dict | None, filename: str) -> None:
	"""Answers with the photo File `photo` names (`name`, `content_hash`), inline, while its content is
	still that hash and an image; else 404."""
	file = photo and frappe.get_doc("File", photo["name"])
	if not file or file.content_hash != photo["content_hash"]:
		raise frappe.DoesNotExistError
	content = file.get_content()
	kind = photo_type(content)
	if not kind:
		raise frappe.DoesNotExistError
	frappe.local.response.update(
		{
			"type": "download",
			"filename": f"{filename}.{kind.split('/')[1]}",
			"filecontent": content,
			"content_type": kind,
			"display_content_as": "inline",
		}
	)


# --- the practitioner's consent ------------------------------------------------------------------------


@frappe.whitelist(methods=["GET"])
def proposal_photo(v: str | None = None) -> None:
	"""The photo the session user's clinic proposes to publish, for their consent page; 404 for anyone
	else (proposal_for's rules). `v` only busts the browser's cache."""
	proposal = proposal_for()
	_serve_photo(proposal and proposal.photo, "photo")


def _refuse():
	# One message for every reason: it never says whether a listing or a practitioner exists.
	frappe.throw(_("There is no directory listing for you to consent to."), frappe.PermissionError)


def proposal_for(user: str | None = None) -> frappe._dict | None:
	"""What the clinic proposes to publish about `user` (default: the session user), or None.
	Only for the practitioner's own linked user, staff of that one clinic, on that clinic's address;
	never for a platform user, System Manager or Administrator (their access class isn't `clinic`), nor
	for a support account under a grant (its access class is `clinic`, but it is no member)."""
	user = user or frappe.session.user
	kind, clinic = tenancy.access(user)
	if kind != tenancy.CLINIC or tenancy.user_clinics(user) != {clinic}:
		return None
	if tenancy.in_request() and tenancy.request_clinic() != clinic:
		return None
	if not frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": clinic}):
		return None  # a portal patient, not staff
	linked = frappe.get_all(
		PRACTITIONER,
		filters={"user_id": user},
		fields=["name", "company", "practitioner_name", "status"],
		limit=2,
	)
	if len(linked) != 1 or linked[0].company != clinic or linked[0].status != "Active":
		return None
	practitioner = linked[0]
	listing = frappe.db.get_value(
		LISTING,
		{"company": clinic},
		["name", "display_name", "location", "virtual", "languages", "booking_link", "country", "currency"],
		as_dict=True,
	)
	if not listing:
		return None
	rows = frappe.get_all(
		PROVIDER,
		filters={
			"parenttype": LISTING,
			"parent": listing.name,
			"practitioner": practitioner.name,
			"listed": 1,
		},
		fields=PROVIDER_FIELDS,
		limit=1,
	)
	if not rows:
		return None
	row = rows[0]
	licences = frappe.get_all(
		LICENCE,
		filters={"parenttype": LISTING, "parent": listing.name, "practitioner": practitioner.name},
		fields=LICENCE_FIELDS,
		order_by="idx asc",
	)
	photo = _photo_file(listing.name, row.photo)
	proposal = frappe._dict(
		company=clinic,
		practitioner=practitioner.name,
		user=user,
		clinic_name=listing.display_name,
		name=provider_name(row, practitioner.practitioner_name),
		specialty=provider_specialty(row),
		location=row.location or listing.location or None,
		virtual=bool(row.virtual),
		languages=_languages(row.languages) or _languages(listing.languages),
		booking_link=_link(row.booking_link) or _link(listing.booking_link),
		profile=personal_profile(row, licences, photo.content_hash if photo else None),
		has_photo=bool(photo),
		photo=photo,
		slug=row.slug or None,
		in_person=bool(row.in_person),
		country=listing.country or None,
		session_types=frappe.get_all(
			SESSION_TYPE,
			filters={
				"parenttype": LISTING,
				"parent": listing.name,
				"practitioner": practitioner.name,
				"active": 1,
			},
			fields=["session_name", "minutes", "price"],
			order_by="idx asc",
		),
		currency=listing.currency or None,
		accepts_new_clients=bool(row.accepts_new_clients),
		instant_booking=bool(row.instant_booking),
		free_consult=bool(row.free_consult),
	)
	proposal.consent_text = consent_text(proposal)
	proposal.digest = proposal_digest(proposal)
	proposal.consent = current_consent(clinic, practitioner.name)
	proposal.covered = bool(
		proposal.consent
		and proposal.consent.user == user
		and consent_covers(proposal.consent, proposal.name, proposal.specialty, proposal.profile)
	)
	return proposal


def current_consent(company: str, practitioner: str):
	consents = frappe.get_all(
		CONSENT,
		filters={"company": company, "practitioner": practitioner, "status": GIVEN},
		fields=["name", "user", "consented_on", *CONSENT_FIELDS[3:]],
		order_by="consented_on desc, creation desc",
		limit=1,
	)
	return consents[0] if consents else None


def consent_text(p) -> str:
	"""The text the practitioner reads and agrees to; stored with their consent, word for word."""
	none = _("(none)")
	lines = [
		_(
			"I agree that {0} lists me in the public directory of this platform. Anyone on the internet "
			"can read it, and it shows that I work at {0}."
		).format(p.clinic_name),
		"",
		_("What will be shown:"),
		_("Name: {0}").format(p.name or none),
		_("Specialty: {0}").format(p.specialty or none),
		_("Location: {0}").format(p.location or none),
		_("Virtual sessions: {0}").format(_("Yes") if p.virtual else _("No")),
		_("Languages: {0}").format(", ".join(p.languages) or none),
		_("Booking link: {0}").format(p.booking_link or none),
		*_profile_lines(p),
		*_clinic_lines(p),
		"",
		_(
			"This consent covers the name and specialty above, and my public profile: if {0} changes "
			"any of them, I am taken off the directory until I agree again. {0} sets the rest and may "
			"change it without asking me again: the location, country, Virtual and in-person sessions, "
			"languages, booking link, profile address, session names, lengths and prices, currency, "
			"and whether I accept new clients, take instant bookings and offer a free consultation."
		).format(p.clinic_name),
		"",
		_(
			"I can withdraw this consent at any time from my directory consent page; my entry then "
			"leaves the directory at once."
		),
	]
	return "\n".join(lines)


PROFILE_LABELS = {
	"title": "Title",
	"kind": "Kind",
	"years_experience": "Years of experience",
	"approach": "Approach",
	"specialities": "Specialities",
	"styles": "Styles",
	"quote": "Quote",
	"bio": "Bio",
	"approach_name": "Approach name",
	"approach_why": "Why this approach",
	"also_helps_with": "Also helps with",
	"methods": "Methods",
	"care_types": "Care types",
	"ages": "Ages",
}


def _yes_no(value) -> str:
	return _("Yes") if value else _("No")


def _clinic_lines(p) -> list[str]:
	"""The clinic's settings on a public profile, for the consent text (none without a profile
	address: such a row is in the directory list only)."""
	if not p.get("slug"):
		return []
	lines = [
		_("Profile address: {0}").format(p.slug),
		_("Country: {0}").format(p.country or _("(none)")),
		_("In-person sessions: {0}").format(_yes_no(p.in_person)),
		_("Accepts new clients: {0}").format(_yes_no(p.accepts_new_clients)),
		_("Instant booking: {0}").format(_yes_no(p.instant_booking)),
		_("Free consultation: {0}").format(_yes_no(p.free_consult)),
	]
	for session in p.session_types or ():
		lines.append(
			_("Session: {0}, {1} minutes, {2}").format(
				session.session_name,
				session.minutes,
				f"{flt(session.price):.2f} {p.currency or ''}".strip() if session.price else _("no price"),
			)
		)
	return lines


def proposal_digest(p) -> str:
	"""What the practitioner is shown, as a hash: the consent page sends it back, so a consent is
	recorded only for the text and profile they read."""
	return hashlib.sha256(f"{p.consent_text}\x00{p.profile}".encode()).hexdigest()


def _profile_lines(p) -> list[str]:
	"""The public profile's filled-in values, for the consent text (none for an empty profile)."""
	profile = json.loads(p.get("profile") or EMPTY_PROFILE)
	lines = [
		_("{0}: {1}").format(_(label), profile[field])
		for field, label in PROFILE_LABELS.items()
		if profile.get(field) not in (None, "")
	]
	if p.get("has_photo"):
		lines.append(_("Photo: the photo shown on this page"))
	for licence in profile["licences"]:
		lines.append(
			_("Licence: {0} {1}, {2}{3}").format(
				licence["country"],
				licence["regulator"] or "",
				licence["number"],
				_(", expires {0}").format(licence["expires_on"]) if licence["expires_on"] else "",
			)
		)
	return [_("Public profile:"), *lines] if lines else []


def _end(name: str, status: str, user: str) -> None:
	doc = frappe.get_doc(CONSENT, name)
	doc.status = status
	doc.ended_on = now_datetime()
	doc.ended_by = user
	doc.flags.directory_consent = True
	# Written for the practitioner, who holds no permission on the DocType (nobody does: the
	# controller refuses any other write).
	doc.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


@frappe.whitelist(methods=["POST"])
def give_consent(digest: str | None = None) -> dict:
	"""The session user consents to what their clinic proposes about them (proposal_for). `digest`:
	the proposal's digest from the page they read; refused when the proposal changed since."""
	proposal = proposal_for()
	if not proposal:
		_refuse()
	if proposal.covered:
		return {"consented": True}
	if not digest or digest != proposal.digest:
		frappe.throw(
			_(
				"Your clinic changed what it proposes since you opened the page. Please reload it and read it again."
			),
			frappe.ValidationError,
		)
	for name in frappe.get_all(
		CONSENT,
		filters={"company": proposal.company, "practitioner": proposal.practitioner, "status": GIVEN},
		pluck="name",
	):
		_end(name, SUPERSEDED, proposal.user)
	doc = frappe.get_doc(
		{
			"doctype": CONSENT,
			"company": proposal.company,
			"practitioner": proposal.practitioner,
			"user": proposal.user,
			"status": GIVEN,
			"consented_on": now_datetime(),
			"clinic_name": proposal.clinic_name,
			"published_name": proposal.name,
			"published_specialty": proposal.specialty,
			"published_profile": proposal.profile,
			"consent_text": proposal.consent_text,
		}
	)
	doc.user_linked_on, previous_user = link_history(proposal.practitioner, proposal.user)
	doc.by_clinic_admin = int(ADMIN_ROLE in frappe.get_roles(proposal.user))
	reason = notice_reason(doc)
	recipients = (
		notice_recipients(proposal.company, proposal.practitioner, proposal.user, previous_user)
		if reason
		else []
	)
	doc.notified = "\n".join(recipients) or None
	doc.flags.directory_consent = True
	# The practitioner's own record, written for them (no role may create it; see the controller).
	doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	if recipients and not _send_notice(doc, recipients, reason):
		not_sent = _("(not sent: outgoing email isn't set up)")
		doc.db_set("notified", "\n".join([doc.notified, not_sent]))
	return {"consented": True}


# --- telling people about a consent they may not know of ------------------------------------------
# The clinic sets Healthcare Practitioner.user_id, so an admin can link a colleague's practitioner
# record to an account they control and consent as it. A consent proves the linked account agreed,
# not the person. That can't be told apart from an owner who is also the practitioner, so it is
# made visible instead: such consents are emailed to the practitioner's own address on file and to
# the clinic's other Clinic Admins, and recorded on the consent.


def link_history(practitioner: str, user: str) -> tuple:
	"""(when `user` was last linked to the practitioner, the account linked before them or None):
	from the newest Version of the practitioner that set user_id to them. Without one (linked when
	the record was created), (its creation, None). A link set without document hooks (db.set_value;
	no clinic user can do that) leaves no Version and reads as the creation."""
	for version in frappe.get_all(
		"Version",
		filters={"ref_doctype": PRACTITIONER, "docname": practitioner, "data": ["like", '%"user_id"%']},
		fields=["creation", "data"],
		order_by="creation desc",
	):
		changed = (frappe.parse_json(version.data or "{}") or {}).get("changed") or []
		for change in changed:
			if change[0] == "user_id" and len(change) > 2 and change[2] == user:
				return version.creation, change[1] or None
	return frappe.db.get_value(PRACTITIONER, practitioner, "creation"), None


def notice_reason(doc) -> str | None:
	"""Why this consent must be notified, or None."""
	if doc.by_clinic_admin:
		return _("the account that consented holds the Clinic Admin role")
	if doc.user_linked_on and get_datetime(doc.user_linked_on) > add_days(now_datetime(), -LINK_NOTICE_DAYS):
		return _("the account that consented was linked to this provider on {0}").format(
			format_datetime(doc.user_linked_on)
		)
	return None


def notice_recipients(
	company: str, practitioner: str, user: str, previous_user: str | None = None
) -> list[str]:
	"""The practitioner's own address on file (their primary contact's, not the linked account's),
	the account linked to the practitioner before the consenting one (its own address: a clinic's
	only admin can change the contact's address before relinking, not that account's), and the
	clinic's other enabled Clinic Admins."""
	recipients = []
	own = frappe.db.get_value(PRACTITIONER, practitioner, "email_id")
	if own:
		recipients.append(own.strip())
	if previous_user and previous_user != user:
		previous = frappe.db.get_value("User", previous_user, "email")
		if previous and previous not in recipients:
			recipients.append(previous)
	admins = set(
		frappe.get_all("Has Role", filters={"role": ADMIN_ROLE, "parenttype": "User"}, pluck="parent")
	)
	admins.discard(user)
	staff = frappe.get_all(
		"User Permission",
		filters={"allow": "Company", "for_value": company, "user": ["in", sorted(admins) or [""]]},
		pluck="user",
	)
	for email in frappe.get_all(
		"User",
		filters={"name": ["in", sorted(set(staff)) or [""]], "enabled": 1},
		pluck="email",
		order_by="name",
	):
		if email and email not in recipients:
			recipients.append(email)
	return recipients


def _send_notice(doc, recipients: list[str], reason: str) -> bool:
	"""Queue the notice; False when outgoing email isn't set up (logged for the platform: the
	practitioner's consent doesn't wait for the site's mail settings)."""
	e = escape_html
	message = "<br><br>".join(
		[
			_("{0} consented on {1} to list {2} in the public directory for {3}, as: {4}, {5}.").format(
				e(doc.user),
				e(format_datetime(doc.consented_on)),
				e(doc.published_name),
				e(doc.clinic_name or ""),
				e(doc.published_name),
				e(doc.published_specialty or _("no specialty")),
			),
			_(
				"You are told because {0}. A consent shows that this account agreed, not who the person is."
			).format(e(reason)),
			_(
				"If {0} didn't agree to this, a Clinic Admin of {1} can remove the provider from the clinic's "
				"Clinic Directory Listing; it leaves the directory at once."
			).format(e(doc.published_name), e(doc.clinic_name or "")),
		]
	)
	try:
		# Email Queue: sent only if the transaction commits; each recipient gets their own email.
		frappe.sendmail(
			recipients=recipients,
			subject=_("Directory: a consent to list {0}").format(doc.published_name),
			message=message,
		)
	except frappe.OutgoingEmailError:
		frappe.clear_messages()
		frappe.log_error(title=f"Directory consent {doc.name}: notice not sent", reference_doctype=CONSENT)
		return False
	return True


@frappe.whitelist(methods=["POST"])
def withdraw_consent() -> dict:
	"""The session user withdraws every consent they gave. Works whatever the clinic's status (a
	Suspended clinic can't write, but a withdrawal must always be possible), so the write runs in a
	logged cross_clinic block; it only ever ends the caller's own consents. Refused under a support
	grant: support access only reads, and a consent is the practitioner's own to end."""
	user = frappe.session.user
	if user in (None, "", "Guest") or support_access.active_grant(user, tenancy.request_clinic()):
		_refuse()
	# Only a caller with a consent to end opens the logged block (a former member still can); anyone
	# else learns nothing but that they have none, and leaves no log row.
	if not frappe.db.exists(CONSENT, {"user": user, "status": GIVEN}):
		return {"withdrawn": 0}
	with api.cross_clinic("Directory: a practitioner withdraws their own consent"):
		names = frappe.get_all(CONSENT, filters={"user": user, "status": GIVEN}, pluck="name")
		for name in names:
			_end(name, WITHDRAWN, user)
	return {"withdrawn": len(names)}
