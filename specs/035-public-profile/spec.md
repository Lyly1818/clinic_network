# A2: Public therapist profiles and directory endpoints (`035-public-profile`)

Source: change spec "Lumen Solo Therapist Pivot", Change 2 and card A2; spec 3.5 (Directory), 2
(Platform: no access to clinic data). Builds on `specs/007-directory` (listing, provider rows,
consent, cached projection). Depends on ADR-005 (`has_feature`); changes nothing in
`clinic_network.api`.

## Decisions (a person, 2026-12-05)

- The profile carries the web client's full therapist shape, not only Change 2's list: title, kind,
  approach, specialities, styles, quote, years of experience, free consult, instant booking,
  licences, as well as slug, bio, photo, session types and accepts new clients.
- The Guest endpoints live in `clinic_network.directory` (no change to `clinic_network.api`, no
  ADR): `/api/method/clinic_network.directory.list_therapists` and `.get_therapist`.
- Open slots and "next available" are A6's (`mental_health`, through a hook clinic_network will
  define then). A2 returns none. Weekly hours come from the same schedule, so they arrive with A6
  too: A2 returns `availability_rules: []` and `availability_exceptions: []`.

## Data

Frappe can't nest a table in a child row, so a provider's session types and licences are tables on
the listing, each row naming its practitioner (who must have a provider row in the same listing).

**Clinic Directory Listing** (adds):

| Field | Type | Rule |
| --- | --- | --- |
| `country` | Data | ISO 3166-1 alpha-2, upper case; required once a provider has a slug |
| `currency` | Link Currency | the session prices' currency; required once a session type has a price |
| `session_types` | Table Clinic Directory Session Type | |
| `licences` | Table Clinic Directory Licence | |

**Clinic Directory Provider** (adds; the clinic proposes, the practitioner consents):

| Field | Type | Rule |
| --- | --- | --- |
| `slug` | Data | the public address; lower-case words joined by `-`, 3 to 60 characters, unique on the site (across clinics) |
| `title` | Data | e.g. "Clinical psychologist"; required with a slug |
| `kind` | Select | `psychologist`, `couples`, `child`; required with a slug |
| `years_experience` | Int | more than 0 with a slug |
| `in_person` | Check | beside the existing `virtual`; at least one with a slug |
| `approach` | Data | one line |
| `specialities`, `styles` | Small Text | comma-separated, stored normalised as `languages` is |
| `quote` | Small Text | 280 characters at most |
| `bio` | Small Text | 600 characters at most |
| `photo` | Attach Image | a file attached to this listing (so private, as every clinic file is) |
| `approach_name`, `approach_why`, `also_helps_with`, `methods`, `care_types`, `ages` | Small Text | the profile page's "Approach" and "Care details" |
| `instant_booking`, `free_consult`, `accepts_new_clients` | Check | |

**Clinic Directory Session Type** (child of the listing, scope `via_parent`): `practitioner`
(Link Healthcare Practitioner, required), `session_name` (Data, required), `minutes` (Int, more than
0), `format` (Select: empty, `virtual`, `in_person`), `sessions_count` (Int, default 1, at least 1),
`price` (Currency in the listing's `currency`), `active` (Check, default 1).

**Clinic Directory Licence** (child of the listing, scope `via_parent`): `practitioner`, `country`
(alpha-2), `regulator` (Data), `number` (Data), `expires_on` (Date).

**Clinic Directory Consent** (adds): `published_profile` (Long Text): the practitioner's own public
fields as they consented to them, as canonical JSON.

`whatsapp_number` is A3's (read from the clinic's WhatsApp account, never typed): not added here.
"Fee from" is not stored: it is the lowest active price, computed.

## Consent

The consent now covers everything about the person: name, specialty, title, kind, years of
experience, approach, specialities, styles, quote, bio, the photo (by content hash), the profile
text and the licences. Changing any of them takes the provider off the directory until they consent
again (as name and specialty do today). The clinic's own settings may change without asking:
slug, location, country, virtual and in person, languages, booking link, session types and prices,
currency, accepts new clients, instant booking, free consult.

A consent given before A2 has no `published_profile`: it still covers a row whose new personal
fields are all empty, so today's listings stay published.

The consent text lists every covered value, as it lists name and specialty today, and the clinic's
settings on the profile (address, country, formats, session types and prices, the three flags),
saying that those may change without asking. Consents are compared field by field (a key either
side lacks reads as empty), so a personal field added later doesn't void the consents given before.

The consent page shows the photo, through `directory.proposal_photo` (the session user's own
proposal only, `proposal_for`'s rules; 404 for anyone else). It carries a digest of the text and
profile shown (`proposal_digest`); `give_consent(digest)` refuses when the proposal changed since the
page was read, so a consent is recorded only for what the practitioner read.

## Endpoints (Guest, GET, platform host only, rate-limited per IP)

```python
directory.list_therapists() -> list[dict]          # every published therapist, by name
directory.get_therapist(slug: str) -> dict | None  # None for unknown and unpublished alike
directory.therapist_photo(slug: str)               # the image bytes of a published photo, or 404
```

A therapist is published when the provider is in today's directory (listed clinic in Trial or
Active, proposed row, Active practitioner, consent covering the row: `public_entries`'s rules) and
the row has a slug and the shape the web client needs (title, kind, years of experience, a format,
a language, the listing's country).

Each therapist has exactly `THERAPIST_KEYS`, in the web client's row names
(`specs/009-supabase-foundation-2/contracts/read-functions.md` in the web client), so its
`toTherapist` and availability code map them unchanged:

`id` (the slug), `slug`, `full_name`, `title`, `kind`, `approach`, `specialities`, `languages`,
`city`, `country`, `formats`, `years_experience`, `styles`, `quote`, `instant_booking`,
`free_consult`, `is_sample` (false), `presence` (`{"live": false}`), `therapist_licences`
(`country`, `number`), `licences` (`country`, `regulator`, `number`, `expires_at`), `services`
(`id`, `name`, `minutes`, `format`, `sessions_count`, `price_minor`, `currency`, `active`),
`availability_rules` (empty), `availability_exceptions` (empty), `bio`, `photo` (the photo route or
null), `accepts_new_clients`, `booking_link`, `clinic_name`.

`get_therapist` adds the profile text: `approach_name`, `approach_why`, `also_helps_with`,
`methods`, `care_types`, `ages` (`PROFILE_KEYS`).

Licences: only unexpired ones (no date, or a date from today on). Services: active ones only;
`price_minor` is the price in the currency's minor unit (`Currency.fraction_units`, default 100).

Like the `/directory` page, the endpoints answer only on the platform domain (a clinic's own address
never lists other clinics): elsewhere `list_therapists` returns `[]`, `get_therapist` `None`, and
the photo 404. They read only the cached projection, built from the field allow-list
(`PROVIDER_FIELDS`, `SESSION_TYPE_FIELDS`, `LICENCE_FIELDS`); nothing is read from Company, Patient
or any other column of Healthcare Practitioner. The photo is read from the File the provider row
names, inside the build's `cross_clinic` block, only when it is attached to that listing.

Withdrawing consent takes the therapist out at once (the cache is invalidated on the consent's
change, and is a backstop of 600 seconds otherwise).

## Acceptance

- [ ] A Guest sees name, title, bio, photo, fees and the other listed fields, and no other data:
      the leak test marks every other column of the practitioner, Company and listing.
- [ ] A row that isn't published (no consent, consent superseded by a change, clinic not Trial or
      Active, practitioner not Active, no slug, missing shape) is in neither endpoint, and its
      photo is 404.
- [ ] A changed personal field (bio, photo, licence, ...) takes the provider off until they
      consent again; a changed clinic setting (price, slug, ...) doesn't.
- [ ] A slug is unique across clinics; another clinic's slug is refused without naming the clinic.
- [ ] Withdrawing consent removes the therapist from both endpoints at once.
- [ ] The endpoints answer only on the platform domain and are rate-limited.

## For a person

- Licence verification: the web client shows only licences Lumen verified. Platform staff can't
  read clinic data (spec 2), so here a licence is published on the practitioner's consent, not on
  a check by Lumen. Who verifies, and how, is open.
- The rate limit counts per IP, and the web client's server calls from one address: the limit is
  set high (`READS_PER_HOUR`); exempting the web server would need a shared secret.
- The photo is the one clinic file a Guest can read: only through `therapist_photo`, only for a
  published therapist, only the file the row names, and the consent covers its content.

Left from the security review (`reviews/cn-a2-public-profile-review-ddd3905.md`, no High; M1 and M2
fixed here):

- Slugs (L2): a clinic admin learns whether a slug is used by any clinic, and two concurrent saves
  can take the same slug (no unique index). A unique index needs a decision on empty values.
- Photo response (L3): no `nosniff`, CSP or `Cache-Control` header, and the image isn't re-encoded,
  so PNG/WebP metadata (GPS) is kept.
- The consent binds to the File's MD5 `content_hash` (L4), not a hash of the bytes served; it holds
  because `file_guard` refuses `content_hash` writes.
- One rate-limit bucket per IP for the three endpoints (L5); the web server's IP shares it, so the
  proxy must overwrite `X-Forwarded-For`.
