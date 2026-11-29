# Feature Specification: Directory (optional public page)

**Feature Branch**: `007-directory`

**Created**: 2026-11-28

**Status**: Draft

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

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic chooses to appear in the public directory, provider by provider (Priority: P1)

A clinic admin opens the clinic's **Clinic Directory Listing**, ticks "Show in the public
directory", writes what the public should read (public name, specialty, location or Virtual,
languages, booking link) and ticks the providers who want to be listed. Nothing is public until
they do; a provider who isn't ticked never appears.

**Why this priority**: the directory is optional (spec 3.5). Publishing anything about a clinic or
a provider must be their own choice, made in their own clinic.

**Independent Test**: create a listing for Clinic A with one provider ticked and one not; the
public page shows Clinic A and only the ticked provider. Untick the clinic: it disappears.

**Acceptance Scenarios**:

1. **Given** a clinic with no listing, or a listing with "Show" unticked, **When** anyone opens the
   directory, **Then** the clinic and its providers are absent.
2. **Given** a listed clinic, **When** a provider row is unticked, or the practitioner is Disabled,
   **Then** that provider is absent and the clinic is still shown.
3. **Given** Clinic B's admin, **When** they add Clinic A's practitioner to Clinic B's listing,
   **Then** saving is refused (a listing can't link to another clinic's records).
4. **Given** Clinic A's admin, **When** they try to open, list or change Clinic B's listing through
   any path, **Then** they are refused (the listing is a `direct` clinic record).
5. **Given** a booking link that isn't an `https://` URL (for example `javascript:...`), **When**
   the listing is saved, **Then** it is refused.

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

`/directory` is a page of the platform. On a clinic's own address it doesn't exist (404), so a
clinic's site never shows other clinics.

**Acceptance Scenarios**:

1. **Given** the platform host (any host that isn't a clinic's verified domain), **When** a Guest
   requests `/directory`, **Then** they get the page (200).
2. **Given** a clinic's domain, **When** anyone requests `/directory`, **Then** they get 404.

### Edge Cases

- A listed clinic with no listed provider is shown on its own.
- A provider row may leave specialty, location, languages and booking link empty: the clinic's
  values are shown instead; specialty falls back to the practitioner's Medical Department.
- Virtual: a clinic or provider marked Virtual shows "Virtual" (with the location too, if one is
  given: hybrid practices).
- The same practitioner twice in one listing is refused.
- Renaming a Medical Department, or changing a practitioner's name or status, shows on the page at
  once (the cache is dropped on those changes).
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
  the clinic.
- **FR-003**: A listing's booking links must be `https://` URLs; a practitioner appears at most once
  per listing; a listing can only name its own clinic's practitioners.
- **FR-004**: `directory.public_entries()` returns the public view built from an explicit field
  allow-list (contract), never from a permission-checked or wildcard read; it is the only Guest
  read path. Guests get no DocType permission on any directory or clinic DocType.
- **FR-005**: A clinic is in the public view only when its listing is ticked and
  `lifecycle.status_of(company)` is Trial or Active, read on every page view. A provider only when
  its row is ticked, the practitioner is Active and belongs to the listing's Company.
- **FR-006**: The page `/directory` renders the public view on the platform host for everyone,
  Guest included; on a clinic's host it is 404. All published text is HTML-escaped.
- **FR-007**: The cross-clinic read that builds the view runs inside `api.cross_clinic(reason)` (so
  it is logged) and is cached; the cache is dropped when a listing, a practitioner, a Medical
  Department or a Clinic Account changes, and expires after 10 minutes in any case.

### Key Entities

- **Clinic Directory Listing** (`direct`): company, listed, display_name, specialty, location,
  virtual, languages, booking_link, providers.
- **Clinic Directory Provider** (`via_parent`): practitioner, listed, specialty, location, virtual,
  languages, booking_link.

## Success Criteria *(mandatory)*

- **SC-001**: The leak test (US3 scenario 1) passes: no marker from any other Healthcare
  Practitioner or Company column, and no patient name, on the rendered page.
- **SC-002**: Across all six lifecycle statuses, an opted-in clinic is listed exactly in Trial and
  Active.
- **SC-003**: Clinic A's admin is refused Clinic B's listing on every path of the isolation
  harness; Guests are refused every directory and clinic DocType through REST.

## Assumptions (gaps in the spec filled here; listed under "Decisions for you" in the PR)

- **Published values live in the listing, not on Company or Healthcare Practitioner.** The spec
  names the public fields but no source for them; Marley has no languages or booking-link field,
  and "location" there is a Healthcare Service Unit whose name may be internal ("Room 3"). The
  clinic writes the public text itself. Only the practitioner's name, Medical Department (as
  specialty fallback) and status are read from Healthcare Practitioner, live.
- **Location is free text plus a Virtual tick**, not a link to a Healthcare Service Unit (the
  `is_virtual` field arrives with provisioning, PR 5, still open).
- **Platform host = any host that isn't a clinic's** (`tenancy.request_clinic() is None`), as
  everywhere in Wave 1. Once provisioning's `platform_domain` setting is merged, the page could be
  limited to that exact host.
- **Past due clinics are not listed** (the card says Active/Trial only).
- **Who edits**: the Clinic Admin role (the role billing's portal and provisioning already use).
- **No platform-wide off switch**: everyone starts opted out, so an unused directory is an empty
  page. A switch (or unpublishing the page) is a small follow-up if wanted.
- **Booking link** is whatever URL the clinic gives (its own booking page or a third-party one);
  the platform's own booking pages are Wave 6.
