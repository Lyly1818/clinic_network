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
| `listed` | Check | default 0: "Show this clinic in the public directory". Turning it on: the clinic's own Clinic Admin only (`directory.check_may_list`; refused for access class `all` and inside `api.cross_clinic`). Turning it off: anyone with write |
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
| `listed` | Check | default 0: the clinic **proposes** the provider; published only with their consent |
| `display_name` | Data | optional public name; empty = the practitioner's `practitioner_name` |
| `specialty` | Data | optional; filled from the practitioner's Medical Department on save when empty; never the clinic's |
| `location`, `languages`, `booking_link` | Data | optional; empty = the clinic's value |
| `virtual` | Check | |

**Clinic Directory Consent** (scope `direct`, `autoname: hash`). Permissions:
Clinic Admin and System Manager read only; nobody creates, writes or deletes. The controller refuses
every insert and save not made by `give_consent` / `withdraw_consent` (flag `directory_consent`),
Administrator included.

| Field | Type | Rule |
| --- | --- | --- |
| `company` | Link Company | the practitioner's clinic |
| `practitioner` | Link Healthcare Practitioner | |
| `user` | Link User | the account that consented (= `practitioner.user_id` at the time) |
| `status` | Select | `Given`, `Withdrawn` (by the practitioner), `Superseded` (by a newer consent) |
| `consented_on` | Datetime | |
| `ended_on`, `ended_by` | Datetime, Link User | set when Withdrawn or Superseded |
| `clinic_name`, `published_name`, `published_specialty` | Data | what was agreed to |
| `consent_text` | Long Text | the exact text shown (`directory.consent_text`) |

## Reader

```python
from clinic_network import directory

directory.LISTED_STATUSES          # ("Trial", "Active")
directory.CLINIC_KEYS              # keys of a public clinic entry
directory.PROVIDER_KEYS            # keys of a public provider entry
directory.public_entries(q=None, virtual=False) -> list[dict]
directory.clear_cache(doc=None, method=None)   # doc_events handler
directory.on_platform_host() -> bool           # request host == platform_domain

# the practitioner's consent (session user; whitelisted, POST)
directory.proposal_for(user=None) -> frappe._dict | None   # what the clinic proposes about them
directory.give_consent() -> {"consented": True}            # PermissionError if no proposal for them
directory.withdraw_consent() -> {"withdrawn": n}           # ends the caller's own Given consents
```

`proposal_for` (and so `give_consent`) returns something only when all hold: the user's access class
is `clinic`; in a request, the request's clinic is theirs; they hold a Company User Permission for
it (staff, not a portal patient); exactly one Healthcare Practitioner has `user_id` = them, it is
Active and belongs to their clinic; and the clinic's listing has a proposed row for it. One generic
refusal for every other case. A new consent supersedes the practitioner's earlier Given ones.
`withdraw_consent` runs its write inside `api.cross_clinic` so it works in every clinic status (a
Suspended clinic can't write otherwise).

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
		"name": "Jane Doe",                     # row display_name, else practitioner_name
		"specialty": "Psychology" | None,       # row (Medical Department copied in on save)
		"location": ... , "virtual": ..., "languages": [...], "booking_link": ...,  # row, else clinic's
	}],
}]
```

Exactly these keys; nothing else (no Company, no record names, no internal ids).

### What is read (the allow-list)

| DocType | Fields read | Shown |
| --- | --- | --- |
| Clinic Directory Listing | `name`, `company`, `display_name`, `specialty`, `location`, `virtual`, `languages`, `booking_link` (where `listed` = 1) | all but `name`, `company` |
| Clinic Directory Provider | `parent`, `practitioner`, `display_name`, `specialty`, `location`, `virtual`, `languages`, `booking_link` (where `listed` = 1) | all but `parent`, `practitioner` |
| Healthcare Practitioner | `name`, `company`, `practitioner_name`, `user_id` (where `status` = Active) | `practitioner_name` (when the row has no `display_name`) |
| Clinic Directory Consent | `company`, `practitioner`, `user`, `published_name`, `published_specialty` (where `status` = Given) | never (compared with the row) |
| User | `name` (where `enabled` = 1), for consenting users | never |
| User Permission | `user`, `for_value` (where `allow` = Company), for consenting users; and `tenancy.user_clinics` | never |
| Clinic Account | `status`, through `lifecycle.status_of` | never |

Nothing is read from Company or Patient.

- The build reads with `frappe.get_all(..., fields=<the list above>)` inside
  `api.cross_clinic("Public directory: ...")`, so every rebuild is logged in Cross Clinic Access
  Log. It is cached in Redis (`clinic_network:directory`, 10 minutes).
- The lifecycle check is **not cached with it**: each call keeps only clinics whose
  `lifecycle.status_of(company)` is in `LISTED_STATUSES` at that moment.
- A provider is kept only if its practitioner is Active and its `company` equals the listing's
  `company` (also enforced on save by the generic link check), and the latest Given consent for
  (listing company, practitioner) is by the practitioner's current `user_id`, that user is enabled,
  staff of that clinic only (`tenancy.user_clinics(user) == {company}` and a Company User
  Permission for it) and linked to that one practitioner, and the consent's `published_name` and
  `published_specialty` equal the row's current public name and specialty.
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

- The platform domain (`directory.on_platform_host()`: the request host, normalised, equals
  Clinic Provisioning Settings `platform_domain`): renders `public_entries(q, virtual)` from the
  query string `q` and `virtual=1`, for anyone, Guest included.
- Any other host (a clinic's, an unverified custom domain, `www.` of the platform domain), or no
  platform domain configured: `frappe.PageDoesNotExistError` (404).
- Every published value is HTML-escaped in the template; booking links are rendered only if they
  are `https://` URLs (checked again at render).

### Consent page

`/directory-consent` (`templates/pages/directory_consent.py`, `directory-consent.html`), `no_cache`,
`sitemap = 0`. On a clinic's host only (404 elsewhere); Guest is redirected to sign in. Shows
`proposal_for()` for the session user: the consent text, whether they are listed, consented to
older values (and so not listed) or not yet consented, an "I agree" button (`give_consent`) and,
when they have a Given consent, "Withdraw my consent" (`withdraw_consent`). Both POST with the
session's CSRF token.

## Cache (`hooks_parts/directory.py`)

- **Value**: `clinic_network:directory` = `{"generation": g, "built": [...]}`, 10 minutes.
- **Generation**: `clinic_network:directory:generation`, a Redis counter (`INCR`). A cached value is
  served only when its `generation` equals the counter now. A rebuild reads the counter *before*
  it reads the data.
- **Invalidation**: `directory.clear_cache` bumps the counter (and deletes the value) now, after
  commit and after rollback. The bump after commit is what closes the race: a rebuild on another
  worker that read the data before the commit stores it under an older generation, which is never
  served. Hooked on `on_update` / `on_trash` / `after_rename` of Clinic Directory Listing, Clinic
  Directory Consent, Healthcare Practitioner, User and User Permission. Clinic Account status is
  read live (above), so lifecycle events need no listener.
- **Rebuild lock**: `clinic_network:directory:rebuild` (`frappe.cache.lock`, 30 s timeout). A
  visitor on a cold cache takes it, re-checks the cache and builds; others wait up to 5 s and then
  get the cached build (or build without the lock, if the holder is slow or Redis fails).
- **Redis down**: nothing is cached; every view builds.

## Known limits

- A change made without document hooks (`frappe.db.set_value` on a practitioner's name, status or
  user link) shows after at most 10 minutes. Consents and withdrawals always go through document
  hooks.
- No JSON endpoint and no search-index copy: the rendered page is the only public surface (see
  Page). A later booking front end (Wave 6) should call `public_entries()` from a guest endpoint
  rather than read DocTypes.
- Each cache rebuild writes one Cross Clinic Access Log row (user Guest when a visitor triggered
  it): at most one per 10 minutes plus one after each change listed under Cache. The rebuild lock
  keeps visitors arriving together on a cold cache to one rebuild (unless it takes over 5 s).
- Each withdrawal writes one Cross Clinic Access Log row too (its write runs in `cross_clinic`).
- A clinic admin who links a practitioner to an account they control can consent as that account
  (spec, Assumptions).
- No pagination: every view filters the whole (cached) list and reads each listed clinic's status.
  Fine for tens of clinics; put an nginx `limit_req` on `/directory` in production.
