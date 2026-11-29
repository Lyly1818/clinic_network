# Contract: Directory (`clinic_network.directory`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5 (Directory), 2
(Platform: no access to clinic data). Lifecycle: `specs/002-clinic-account-lifecycle/contracts/lifecycle.md`.

## Data

**Clinic Directory Listing** (scope `direct`, one per clinic, `name` = its Company; module Clinic
Network). Permissions: Clinic Admin (read, write, create), System Manager (all). No Guest,
no platform role (the listing is the clinic's data until it is published).

| Field | Type | Rule |
| --- | --- | --- |
| `company` | Link Company | required, unique, set once; stamped from the clinic |
| `listed` | Check | default 0: "Show this clinic in the public directory" |
| `display_name` | Data | required; the public name |
| `specialty` | Data | optional, free text |
| `location` | Data | optional, free text (for example "Lyon, France") |
| `virtual` | Check | offers virtual sessions |
| `languages` | Data | optional, comma-separated; stored normalised (`English, French`) |
| `booking_link` | Data (URL) | optional; `https://` only |
| `providers` | Table Clinic Directory Provider | |

**Clinic Directory Provider** (child, scope `via_parent`).

| Field | Type | Rule |
| --- | --- | --- |
| `practitioner` | Link Healthcare Practitioner | required; once per listing; same clinic (generic link check) |
| `listed` | Check | default 0 |
| `specialty`, `location`, `languages`, `booking_link` | Data | optional; empty = the clinic's value (specialty: then the practitioner's Medical Department) |
| `virtual` | Check | |

## Reader

```python
from clinic_network import directory

directory.LISTED_STATUSES          # ("Trial", "Active")
directory.CLINIC_KEYS              # keys of a public clinic entry
directory.PROVIDER_KEYS            # keys of a public provider entry
directory.public_entries(q=None, virtual=False) -> list[dict]
directory.clear_cache(doc=None, method=None)   # doc_events handler
```

`public_entries()` output, sorted by clinic name, providers by name:

```python
[{
	"name": "Sunrise Therapy Rooms",          # listing.display_name
	"specialty": "Counselling" | None,
	"location": "Lyon, France" | None,
	"virtual": True,
	"languages": ["English", "French"],
	"booking_link": "https://..." | None,
	"providers": [{
		"name": "Jane Doe",                     # Healthcare Practitioner.practitioner_name
		"specialty": "Psychology" | None,       # row, else Medical Department, else clinic's
		"location": ... , "virtual": ..., "languages": [...], "booking_link": ...,  # row, else clinic's
	}],
}]
```

Exactly these keys; nothing else (no Company, no record names, no internal ids).

### What is read (the allow-list)

| DocType | Fields read | Shown |
| --- | --- | --- |
| Clinic Directory Listing | `name`, `company`, `display_name`, `specialty`, `location`, `virtual`, `languages`, `booking_link` (where `listed` = 1) | all but `name`, `company` |
| Clinic Directory Provider | `parent`, `practitioner`, `specialty`, `location`, `virtual`, `languages`, `booking_link` (where `listed` = 1) | all but `parent`, `practitioner` |
| Healthcare Practitioner | `name`, `company`, `practitioner_name`, `department` (where `status` = Active) | `practitioner_name`, `department` |
| Clinic Account | `status`, through `lifecycle.status_of` | never |

Nothing is read from Company or Patient.

- The build reads with `frappe.get_all(..., fields=<the list above>)` inside
  `api.cross_clinic("Public directory: ...")`, so every rebuild is logged in Cross Clinic Access
  Log. It is cached in Redis (`clinic_network:directory`, 10 minutes).
- The lifecycle check is **not cached with it**: each call keeps only clinics whose
  `lifecycle.status_of(company)` is in `LISTED_STATUSES` at that moment.
- A provider is kept only if its practitioner is Active and its `company` equals the listing's
  `company` (also enforced on save by the generic link check).
- `q` keeps entries whose name, specialty, location or languages (of the clinic or one of its
  providers) contain it, case-insensitively; `virtual=True` keeps virtual clinics and providers.

## Page

`/directory` (`templates/pages/directory.py`, `templates/pages/directory.html`), `no_cache = 1`,
`sitemap = 0`.

- **Not a `www/` page, on purpose.** Frappe's website search (`frappe.search.web_search`,
  `allow_guest`) indexes every `www/**/*.html` of every app after each `bench migrate`
  (`build_index_for_all_routes`), rendering it once as Guest in a job with no clinic host. A copy of
  the directory in that index would outlive opt-out and lifecycle changes until the next migrate
  and answer on every host, clinic domains included. Frappe serves `templates/pages/` the same way
  as `www/` (`website/router.py`) but never indexes it. `TestNotInSearchIndex` fails if the page
  moves back to `www/`.

- Platform host (`tenancy.request_clinic() is None`): renders `public_entries(q, virtual)` from the
  query string `q` and `virtual=1`, for anyone, Guest included.
- A clinic's host: `frappe.PageDoesNotExistError` (404).
- Every published value is HTML-escaped in the template; booking links are rendered only if they
  are `https://` URLs (checked again at render).

## Cache invalidation (`hooks_parts/directory.py`)

`directory.clear_cache` drops the cache now, after commit and after rollback (as
`tenancy.clear_domain_cache`), on: Clinic Directory Listing `on_update` / `on_trash` /
`after_rename`; Healthcare Practitioner `on_update` / `on_trash` / `after_rename`; Medical Department
`on_update` / `on_trash` / `after_rename`. Clinic Account status is read live (above), so lifecycle
events need no listener.

## Known limits

- A change made without document hooks (`frappe.db.set_value` on a practitioner's name or status)
  shows after at most 10 minutes.
- No JSON endpoint and no search-index copy: the rendered page is the only public surface (see
  Page). A later booking front end (Wave 6) should call `public_entries()` from a guest endpoint
  rather than read DocTypes.
- Each cache rebuild writes one Cross Clinic Access Log row (user Guest when a visitor triggered
  it): at most one per 10 minutes plus one after each listing, practitioner or Medical Department
  change. There is no rebuild lock, so visitors arriving together on a cold cache may each rebuild.
- No pagination: every view filters the whole (cached) list and reads each listed clinic's status.
  Fine for tens of clinics; put an nginx `limit_req` on `/directory` in production.
