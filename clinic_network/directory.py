"""The optional public directory of clinics and providers (spec 3.5, 2; specs/007-directory).

The only Guest read of clinic data in the app. It reads an explicit field allow-list (below), never
a permission-checked or wildcard read, builds a projection with exactly CLINIC_KEYS and
PROVIDER_KEYS, and caches it. The lifecycle status is read live on every call, so a clinic leaves
the directory the moment it stops being Trial or Active.
"""

from urllib.parse import urlparse

import frappe
from frappe import _

from clinic_network import api, lifecycle

LISTING = "Clinic Directory Listing"
PROVIDER = "Clinic Directory Provider"
LISTED_STATUSES = (lifecycle.TRIAL, lifecycle.ACTIVE)
CACHE_KEY = "clinic_network:directory"
CACHE_SECONDS = 600

CLINIC_KEYS = ("booking_link", "languages", "location", "name", "providers", "specialty", "virtual")
PROVIDER_KEYS = ("booking_link", "languages", "location", "name", "specialty", "virtual")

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
]
PROVIDER_FIELDS = ["parent", "practitioner", "specialty", "location", "virtual", "languages", "booking_link"]
PRACTITIONER_FIELDS = ["name", "company", "practitioner_name", "department"]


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


# --- build (cached) --------------------------------------------------------------------------------


def _build() -> list[dict]:
	"""Opted-in clinics with their opted-in, Active providers, from the allow-listed fields. Spans
	clinics by nature, so it runs inside a logged cross_clinic block (once per rebuild)."""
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
				"Healthcare Practitioner",
				filters={"name": ["in", [r.practitioner for r in rows] or [""]], "status": "Active"},
				fields=PRACTITIONER_FIELDS,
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
		providers = []
		for row in rows:
			practitioner = practitioners.get(row.practitioner)
			if row.parent != listing.name or not practitioner or practitioner.company != listing.company:
				continue
			providers.append(
				{
					"name": practitioner.practitioner_name,
					"specialty": row.specialty or practitioner.department or clinic["specialty"],
					"location": row.location or clinic["location"],
					"virtual": bool(row.virtual),
					"languages": _languages(row.languages) or clinic["languages"],
					"booking_link": _link(row.booking_link) or clinic["booking_link"],
				}
			)
		providers.sort(key=lambda p: (p["name"] or "").casefold())
		# `company` stays out of the public entry: kept beside it for the live status check only
		built.append({"company": listing.company, "entry": {**clinic, "providers": providers}})
	built.sort(key=lambda b: (b["entry"]["name"] or "").casefold())
	return built


def _cached() -> list[dict]:
	built = frappe.cache.get_value(CACHE_KEY, expires=True)
	if built is None:
		built = _build()
		frappe.cache.set_value(CACHE_KEY, built, expires_in_sec=CACHE_SECONDS)
	return built


def _drop_cache():
	frappe.cache.delete_value(CACHE_KEY)


def clear_cache(doc=None, method=None):
	"""doc_events: drop the cache now, and again when the transaction ends (as
	tenancy.clear_domain_cache), so neither a rolled-back nor a not-yet-committed change sticks."""
	_drop_cache()
	if getattr(frappe.local, "db", None):
		frappe.db.after_commit.add(_drop_cache)
		frappe.db.after_rollback.add(_drop_cache)


# --- public view -----------------------------------------------------------------------------------


def _matches(entry: dict, q: str) -> bool:
	def text(e):
		return " ".join([e["name"] or "", e["specialty"] or "", e["location"] or "", *e["languages"]])

	return q in " ".join([text(entry), *(text(p) for p in entry["providers"])]).casefold()


def public_entries(q: str | None = None, virtual: bool = False) -> list[dict]:
	"""The directory as the public may read it: listed clinics in Trial or Active (status read now),
	each with exactly CLINIC_KEYS, its providers with exactly PROVIDER_KEYS."""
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
