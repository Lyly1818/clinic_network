# Feature Specification: Directory (optional public page)

**Feature Branch**: `007-directory`

**Created**: 2026-11-28

**Status**: Draft (revised 2026-11-29: practitioner consent, after the Wave 2 batch B review)

**Input**: Wave 2 task card B2 (`wave2/task-cards.md`): "Opt-in per clinic and per provider. Public
page on the platform host listing name, specialty, location or Virtual, languages, booking link.
No patient data, ever. Only Active/Trial clinics are listed (by `lifecycle`). Guest reads go
through an explicit field allow-list (no `get_list` on clinic DocTypes as Guest); a test shows that
no other field of Healthcare Practitioner or Company leaks."

Source spec sections: 3.5 (Platform admin area, row "Directory (optional)": "Public page of clinics
and providers: name, specialty, location or Virtual, languages, booking link; no patient data"),
2 (glossary, Platform: "billing, provisioning, directory; no access to clinic data"). Builds on
`specs/002-clinic-account-lifecycle/contracts/lifecycle.md` (`lifecycle.status_of`).

Contract: [contracts/directory.md](contracts/directory.md).

**User decision (2026-11-29)**: practitioners must consent. This is a mental-health network, and
listing a practitioner publishes their name next to a specialty, so the clinic admin's opt-in is
not enough: the clinic proposes, the practitioner consents (User Story 5).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic chooses to appear in the public directory and proposes its providers (Priority: P1)

A clinic admin opens the clinic's **Clinic Directory Listing**, ticks "Show in the public
directory", writes what the public should read (public name, specialty, location or Virtual,
languages, booking link) and proposes providers, one row each. Nothing is public until they do; a
provider who isn't proposed never appears, and a proposed provider appears only once they have
consented themselves (User Story 5).

**Why this priority**: the directory is optional (spec 3.5). Publishing anything about a clinic or
a provider must be their own choice: the clinic's for the clinic, the provider's for the provider.

**Independent Test**: create a listing for Clinic A with one provider proposed and one not; both
consent; the public page shows Clinic A and only the proposed provider. Untick the clinic: it
disappears.

**Acceptance Scenarios**:

1. **Given** a clinic with no listing, or a listing with "Show" unticked, **When** anyone opens the
   directory, **Then** the clinic and its providers are absent.
2. **Given** a listed clinic, **When** a provider row is not proposed, the practitioner is Disabled,
   or the practitioner hasn't consented, **Then** that provider is absent and the clinic is still
   shown.
3. **Given** Clinic B's admin, **When** they add Clinic A's practitioner to Clinic B's listing,
   **Then** saving is refused (a listing can't link to another clinic's records).
4. **Given** Clinic A's admin, **When** they try to open, list or change Clinic B's listing through
   any path, **Then** they are refused (the listing is a `direct` clinic record).
5. **Given** a booking link that isn't an `https://` URL (for example `javascript:...`), **When**
   the listing is saved, **Then** it is refused.
6. **Given** a System Manager or Administrator (access class `all`, on the platform host), **When**
   they tick "Show" on any clinic's listing, **Then** saving is refused: only the clinic's own
   Clinic Admin publishes the clinic. Anyone with write access can untick it.
7. **Given** a provider row with no specialty, **When** it is saved, **Then** the practitioner's
   Medical Department is copied into it, so what would be published is on the row.

---

### User Story 2 - Only clinics that are open for business are listed (Priority: P1)

A clinic in Trial or Active is listed if it opted in. A clinic that is Past due, Suspended,
Cancelled or Archived is not, even if it opted in, and comes back by itself once it is Active
again (opt-in is kept).

**Why this priority**: the card's second criterion. A patient must not be sent to book with a
clinic that can't take appointments (Suspended and later) or that is in a payment dispute.

**Independent Test**: drive a test clinic through every lifecycle status with real transitions;
it is on the page exactly in Trial and Active.

**Acceptance Scenarios**:

1. **Given** an opted-in clinic, **When** its status is Trial or Active, **Then** it is listed.
2. **Given** an opted-in clinic, **When** its status is Past due, Suspended, Cancelled or
   Archived, **Then** it is not listed, and neither are its providers.
3. **Given** a listing whose Company has no Clinic Account (the platform's own Company), **Then**
   it is not listed.
4. **Given** a listed clinic that becomes Suspended, **When** the page is opened right after the
   transition, **Then** the clinic is already absent (the status is read live, not from a cache).

---

### User Story 3 - The public reads only what the clinic published (Priority: P1)

A visitor (Guest) on the platform's address sees a page of clinics and their listed providers with
exactly: name, specialty, location or "Virtual", languages and booking link. No other field of the
clinic's Company, its Clinic Account, its practitioners or anything about its patients is ever on
the page, and Guests get no read access to any clinic DocType.

**Why this priority**: the page is the only Guest read of clinic data in the whole app; an
over-broad read here would publish clinic data to the internet (constitution II, spec 2 "no access
to clinic data").

**Independent Test**: fill every other column of the listed practitioner and of the clinic's
Company with unique markers; render the page as Guest; no marker appears. The structure returned
by the reader has exactly the allow-listed keys.

**Acceptance Scenarios**:

1. **Given** a listed clinic and provider whose every other Healthcare Practitioner and Company
   column holds a unique marker, **When** a Guest renders the page, **Then** none of the markers
   appears, nor the Company's or practitioner's record name.
2. **Given** the reader's output, **Then** each clinic entry has exactly the keys `name`,
   `specialty`, `location`, `virtual`, `languages`, `booking_link`, `providers`, and each provider
   exactly `name`, `specialty`, `location`, `virtual`, `languages`, `booking_link`.
3. **Given** a Guest, **When** they list or get Clinic Directory Listing, Clinic Directory
   Provider, Healthcare Practitioner or Company through REST, **Then** nothing is returned.
4. **Given** published text containing HTML (`<script>`), **When** the page renders, **Then** it is
   shown as text, escaped.
5. **Given** any patient of the clinic, **Then** no patient name appears on the page.

---

### User Story 4 - The directory lives on the platform's address only (Priority: P2)

`/directory` is a page of the platform. It exists only on the configured platform domain
(Clinic Provisioning Settings `platform_domain`); on a clinic's own address, or any other host
pointed at the site, it doesn't exist (404), so a clinic's site never shows other clinics.

**Acceptance Scenarios**:

1. **Given** the platform domain, **When** a Guest requests `/directory`, **Then** they get the
   page (200).
2. **Given** a clinic's domain, a custom domain still waiting for verification, `www.` of the
   platform domain, or any other host, **When** anyone requests `/directory`, **Then** they get 404.
3. **Given** no platform domain configured, **Then** the page is 404 everywhere.

---

### User Story 5 - A practitioner consents to being listed, and can withdraw (Priority: P1)

The clinic proposes a provider; the practitioner decides. Signed in on their clinic's address as
the user linked to their Healthcare Practitioner record, they open `/directory-consent`, read the
consent text (what will be shown, where, and how to withdraw) and agree. They are listed from then
on, with exactly the public name and specialty they agreed to. They can withdraw at any time from
the same page, and their entry leaves the directory at once.

**Why this priority**: the user's decision of 2026-11-29. On a mental-health network a listing
publishes that a named person practises a specialty at a clinic; that is the practitioner's
choice, not the clinic's.

**Independent Test**: propose a provider; they are absent. Consent as the practitioner's linked
user; they are listed and the consent is recorded. Withdraw with the page cached; they are absent
on the next view.

**Acceptance Scenarios**:

1. **Given** a proposed provider who hasn't consented, **Then** they are absent.
2. **Given** the practitioner's linked user (`Healthcare Practitioner.user_id`), staff of that
   clinic only, **When** they consent, **Then** they are listed, and a Clinic Directory Consent
   records who consented, when, the exact consent text shown, and the name and specialty agreed to.
3. **Given** a listed provider and a warm cache, **When** they withdraw, **Then** the next view
   (on any worker) no longer shows them, and the consent records who withdrew and when.
4. **Given** the clinic is Suspended, **When** the practitioner withdraws, **Then** it works (a
   withdrawal is always possible).
5. **Given** the clinic's admin, **When** they try to consent for a practitioner (through the
   consent endpoint or by creating a consent record), **Then** they are refused. They can propose
   or remove a row only.
6. **Given** a System Manager or Administrator, **When** they try to consent for anyone, **Then**
   they are refused; nobody can edit a consent record.
7. **Given** a practitioner with no linked user, **Then** they can't be listed. **Given** a consent,
   **When** the practitioner's user link is removed or moved to another account, or that account is
   disabled or becomes staff of another clinic too, **Then** they are no longer listed.
8. **Given** a consented provider, **When** the clinic changes the row's public name or specialty,
   **Then** they are absent until they consent again to the new values. Changing the location,
   Virtual, languages or booking link (which the consent text says the clinic sets) needs no fresh
   consent.

### Edge Cases

- A listed clinic with no listed provider is shown on its own.
- A provider row may leave location, languages and booking link empty: the clinic's values are
  shown instead. An empty specialty is filled from the practitioner's Medical Department when the
  row is saved (visible and editable there); the clinic's specialty is never shown as a provider's.
- A provider row may leave its public name empty: the practitioner's name is shown.
- Virtual: a clinic or provider marked Virtual shows "Virtual" (with the location too, if one is
  given: hybrid practices).
- The same practitioner twice in one listing is refused.
- Changing a practitioner's name, status or user link shows on the page at once (the cache is
  dropped on those changes). A changed practitioner name with an empty row public name is a changed
  public name: it needs fresh consent.
- A search box filters by text (name, specialty, location, languages) and a "Virtual" tick; filters
  only narrow the allow-listed data already built.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: A new `direct` DocType **Clinic Directory Listing** (one per clinic, named after its
  Company) holds the clinic's opt-in and published values; its child table **Clinic Directory
  Provider** (`via_parent`) holds each provider's opt-in and published values. Nothing is listed by
  default.
- **FR-002**: Only users of the clinic with the **Clinic Admin** role (and System Manager outside
  clinics) can create and change the clinic's listing; the generic isolation hooks keep it inside
  the clinic. Turning the listing's `listed` on is the clinic's own Clinic Admin's alone: refused
  for access class `all` (System Manager, Administrator) and inside `api.cross_clinic`.
- **FR-003**: A listing's booking links must be `https://` URLs; a practitioner appears at most once
  per listing; a listing can only name its own clinic's practitioners.
- **FR-004**: `directory.public_entries()` returns the public view built from an explicit field
  allow-list (contract), never from a permission-checked or wildcard read; it is the only Guest
  read path. Guests get no DocType permission on any directory or clinic DocType.
- **FR-005**: A clinic is in the public view only when its listing is ticked and
  `lifecycle.status_of(company)` is Trial or Active, read on every page view. A provider only when
  its row is proposed, the practitioner is Active and belongs to the listing's Company, and the
  practitioner has consented (FR-008) to the row's current public name and specialty.
- **FR-006**: The page `/directory` renders the public view on the configured platform domain only
  (Clinic Provisioning Settings `platform_domain`), for everyone, Guest included; on any other host
  it is 404. All published text is HTML-escaped.
- **FR-007**: The cross-clinic read that builds the view runs inside `api.cross_clinic(reason)` (so
  each rebuild writes one Cross Clinic Access Log row) and is cached with a generation number. The
  generation is bumped when a listing, a consent, a practitioner, a User or a User Permission
  changes: at once, and again after the transaction commits or rolls back. A cached build is served
  only at the generation it was built at, so a rebuild that read the data before a change committed
  is never served after it. One rebuild runs at a time (a Redis lock). The cache also expires after
  10 minutes, for changes made without document hooks. Clinic Account status is not cached (FR-005).
  The build starts a fresh database snapshot after reading the generation (REPEATABLE READ: an
  earlier read in the same transaction would otherwise pin the data from before the change).
- **FR-008**: A provider is published only with the practitioner's own consent, a **Clinic Directory
  Consent** (`direct`) written by `directory.give_consent()` for the session user only, who must be
  the user linked to the practitioner (`Healthcare Practitioner.user_id`), linked to no other
  practitioner, enabled, staff (a Company User Permission) of that clinic and of no other, acting on
  that clinic's address. It records the user, the time, the consent text shown, and the public name
  and specialty consented to. No role may create or change a consent record any other way
  (Administrator included); the clinic's admin, platform users and System Manager can't consent, nor
  can a support account under a grant (specs/008-support-access), which can't withdraw one either.
- **FR-009**: The practitioner can withdraw at any time, in any clinic status, with
  `directory.withdraw_consent()`; the consent is marked Withdrawn with who and when, and the
  provider leaves the public view on the next page view (FR-007).
- **FR-010**: A consent covers the public name and specialty it records. When either changes on the
  row (or the practitioner's name changes while the row's public name is empty), the provider is not
  published until they consent again; a new consent supersedes the old one. The clinic's location,
  Virtual, languages and booking link are shown in the consent text as set by the clinic and need no
  fresh consent.
- **FR-011**: A consent given by an account that holds Clinic Admin, or by an account linked to the
  practitioner in the last 30 days, is emailed to the practitioner's own address on file, to the
  account linked to the practitioner before it, and to the clinic's other Clinic Admins, and the consent records that (and who was told). The clinic's Clinic
  Admins can read their clinic's consents (who, when, linked since when), never write them.

### Key Entities

- **Clinic Directory Listing** (`direct`): company, listed, display_name, specialty, location,
  virtual, languages, booking_link, providers.
- **Clinic Directory Provider** (`via_parent`): practitioner, listed (the clinic's proposal),
  display_name, specialty, location, virtual, languages, booking_link.
- **Clinic Directory Consent** (`direct`): company, practitioner, user, status (Given, Withdrawn,
  Superseded), consented_on, ended_on, ended_by, clinic_name, published_name, published_specialty,
  consent_text.

## Success Criteria *(mandatory)*

- **SC-001**: The leak test (US3 scenario 1) passes: no marker from any other Healthcare
  Practitioner or Company column, and no patient name, on the rendered page.
- **SC-002**: Across all six lifecycle statuses, an opted-in clinic is listed exactly in Trial and
  Active.
- **SC-003**: Clinic A's admin is refused Clinic B's listing on every path of the isolation
  harness; Guests are refused every directory and clinic DocType through REST.
- **SC-004**: No consent, not listed; consent, listed; withdrawal with a warm cache, gone on the
  next view; the clinic admin, a platform System Manager and Administrator can't consent, and the
  latter two can't turn `listed` on; a support account under a grant can neither give nor withdraw
  a consent, even when a practitioner record is linked to it.

## Assumptions (gaps in the spec filled here; listed under "Decisions for you" in the PR)

- **Published values live in the listing, not on Company or Healthcare Practitioner.** The spec
  names the public fields but no source for them; Marley has no languages or booking-link field,
  and "location" there is a Healthcare Service Unit whose name may be internal ("Room 3"). The
  clinic writes the public text itself. Only the practitioner's name, status and user link are read
  from Healthcare Practitioner, live; the Medical Department is copied into the row on save.
- **Location is free text plus a Virtual tick**, not a link to a Healthcare Service Unit: a unit's
  name can be internal ("Room 3"), and the clinic should choose what the public reads.
- **Platform host = exactly the configured `platform_domain`** (changed after review: before, any
  host that wasn't a clinic's verified domain, which included unverified custom domains). Not
  `www.` of it.
- **Consent covers name and specialty; fresh consent on change** (the other option was to lock
  those fields once consented). The other published values are named in the consent text as the
  clinic's.
- **The user link is the clinic's.** `Healthcare Practitioner.user_id` is set by whoever may edit
  the practitioner (the clinic's staff with Marley's roles). A clinic admin who links a practitioner
  to an account they control can consent as that account: a consent proves the linked account
  agreed, not the person. Mitigations: the consent is void once the link changes; the account must be
  staff of that clinic only and linked to no other practitioner; every consent records the account,
  whether it is a Clinic Admin and since when it is linked; and such consents (admin account, or
  linked in the last 30 days) are emailed to the practitioner's own address and the other admins
  (FR-011). Fully closing it needs a person-verified link, a follow-up.
- **No notification** to the practitioner when they are proposed: the clinic tells them; a
  follow-up if wanted.
- **Past due clinics are not listed** (the card says Active/Trial only).
- **Who edits**: the Clinic Admin role (the role billing's portal and provisioning already use).
- **No platform-wide off switch**: everyone starts opted out, so an unused directory is an empty
  page. A switch (or unpublishing the page) is a small follow-up if wanted.
- **Booking link** is whatever URL the clinic gives (its own booking page or a third-party one);
  the platform's own booking pages are Wave 6.
