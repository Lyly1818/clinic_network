# Feature Specification: Suspension and Banners (enforcing the capability matrix)

**Feature Branch**: `005-suspension`

**Created**: 2026-11-28

**Status**: Draft

**Input**: Wave 2 task card A3 (`wave2/task-cards.md`): "Enforce `lifecycle.can()` across the site
for clinic members on their clinic ... Desk banner ... portal neutral message ... isolation-style
test harness: each state × each capability × Desk/API/files."

Source spec sections: 3.6 (subscription lifecycle: what a clinic can do in each state), 12
(Phase 2: "A failed payment moves the clinic through Past due to Suspended, with export still
available"). Builds on `specs/002-clinic-account-lifecycle/contracts/lifecycle.md`.

Contract: [contracts/suspension.md](contracts/suspension.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A Suspended clinic can read, export and sign started notes, and nothing else (Priority: P1)

When the grace period after a failed payment ends, the clinic is Suspended. Its staff can still
open and export every record and sign notes they had started, so patient care and the clinic's
legal duties aren't interrupted by billing. They can't book appointments or change records.

**Why this priority**: it is the state spec 3.6 defines most precisely and the one Phase 2's
acceptance test exercises; and the matrix is worthless if any path (REST, import, file upload,
an upstream button that writes with `db.set_value`) lets a suspended clinic write anyway.

**Independent Test**: put a test clinic in each status and try every capability through every
path (Desk, REST with an API key, OAuth, files, Data Import, print and export).

**Acceptance Scenarios**:

1. **Given** a Suspended clinic, **When** its staff open, list, search, print or export its
   records, **Then** they succeed.
2. **Given** a Suspended clinic, **When** its staff (or a portal client) create an appointment
   through Desk, REST or the portal, **Then** it is refused with a message naming the suspension.
3. **Given** a Suspended clinic, **When** its staff insert, save, submit, cancel, delete or
   rename a clinic record, upload a file, run a Data Import or bulk edit, or press a Marley button
   that writes without document hooks, **Then** it is refused.
4. **Given** a Suspended clinic and a clinical app that classifies a write as signing a started
   note, **When** staff sign an existing draft, **Then** it succeeds; **When** they create a new
   one, **Then** it is refused.
5. **Given** a Trial, Active or Past due clinic, **When** the same actions are tried, **Then**
   they behave as before this feature.

---

### User Story 2 - A Cancelled clinic can only download its export; an Archived one can't sign in (Priority: P1)

After cancellation the clinic has 90 days to download its data. Its users can sign in, but the
only thing they reach is the export. After the window (Archived) nobody from the clinic can sign
in or use an existing session, key or token.

**Why this priority**: the clinic is the data controller and must get its export; and once the
clinic is closed, a forgotten API key mustn't keep working.

**Acceptance Scenarios**:

1. **Given** a Cancelled clinic, **When** its staff sign in, **Then** they succeed and any Desk
   page leads to `/clinic-export`, which shows the days left and the download.
2. **Given** a Cancelled clinic, **When** its staff call any API other than the export download,
   logout and the banner (REST read, report export, print, private file), **Then** it is refused.
3. **Given** an Archived clinic, **When** its staff or clients sign in with a password, or call
   the API with a session, an API key or an OAuth token, **Then** it is refused.

---

### User Story 3 - Staff see why, patients see a neutral message (Priority: P2)

Staff of a Past due, Suspended or Cancelled clinic see a banner in Desk with the state and the
date that matters (days before suspension; days before deletion). Patients on the portal never
see billing details: when booking isn't available they see a neutral message.

**Acceptance Scenarios**:

1. **Given** a Past due clinic, **When** staff open Desk, **Then** a billing banner shows the days
   left before suspension.
2. **Given** a Suspended or Cancelled clinic, **When** staff open Desk (or `/clinic-export`),
   **Then** the matching banner shows.
3. **Given** any request to the banner, **When** it names another clinic, **Then** the argument
   is ignored: the company comes from `api.current_clinic()` only.
4. **Given** a Past due clinic, **When** a patient opens the portal, **Then** no banner shows;
   **Given** a Suspended clinic, **Then** a neutral message shows.

---

### User Story 4 - Nobody else is affected (Priority: P1)

Platform users, Administrator, scheduled jobs and Companies that aren't clinics are unaffected,
and Marley's own test suite stays green with clinic_network installed.

### Edge Cases

- A member of two clinics (Wave 1: sees nothing) or a guest writing a suspended clinic's record
  through a guest-allowed upstream method: the record's own company is checked.
- A record that is a side effect of reading (the read audit row of a print, a Prepared Report):
  allowed, or reading would break.
- The clinic's status changes while a user is signed in: the next request sees the new status
  (no capability is cached across requests beyond Frappe's document cache, which a transition
  clears).
- A clinical app's classifier returns a capability that isn't a write (`read`): error, never an
  allow.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Clinic members of a clinic whose `sign_in` is false MUST be refused at login and on
  every request (session cookie, API key, OAuth bearer).
- **FR-002**: Members of a clinic whose `read` is false MUST reach only the export download,
  logout, the banner and `/clinic-export`; other pages redirect there, other API calls get 403.
- **FR-003**: Members of a clinic whose `read` is false MUST be refused clinic records by the
  permission hooks too (defence in depth).
- **FR-004**: Every write to a clinic record by a restricted actor MUST need the capability of
  contracts/suspension.md (`write`, `create_appointments` or `sign_started_notes`), on every
  document path (insert, save, submit, cancel, update after submit, delete, rename) and on the
  reviewed upstream methods that write without document hooks.
- **FR-005**: Exports that read records (print, PDF, report export, Data Export) MUST need `read`
  and `export`; the export task's download (`clinic_export_methods`) MUST need `export`.
- **FR-006**: Clinical apps MUST be able to mark a write as `sign_started_notes` or a DocType as
  an appointment DocType through hooks, without importing anything but `clinic_network.api`.
- **FR-007**: The banner MUST take the company from `api.current_clinic()` only, show staff the
  state and deadline from `lifecycle.deadlines()`, and show patients only a neutral message.
- **FR-008**: Actors of access class `all` and Companies that aren't clinics MUST NOT be
  restricted; no Wave 1 refusal may be loosened.
- **FR-009**: `lifecycle.py`, `scope.py` and `clinic_network.api` MUST NOT change (enforcement is
  added through this feature's own hooks part). `tenancy.py` changes in one place only: its request
  check refuses Frappe's MCP endpoint and Frappe Flow to clinic members (FR-010).
- **FR-010**: No request route MAY dispatch a method after the request checks have run without
  being refused to clinic members: Frappe's `/api/v2/mcp` and Frappe Flow (`/flow`, `frappe.flow.*`
  methods, Flow DocTypes' functions and document methods) are refused to access classes `clinic`
  and `nobody`, and to platform staff, in every status: everyone but access class `all` (the user's
  decision for Flow), and Frappe's API routes and request dispatch are pinned by a test. Flow is
  also closed where no request check runs: its records (every route, triggers firing as their
  `run_as`), its daemon callback, and its role, with a patch for existing data.
- **FR-011**: A Suspended clinic's prepared (background) reports MUST complete: the job's own
  writes (its Prepared Report row and result File) are allowed inside that job only.

### Key Entities

None new. Reads Clinic Account through `lifecycle` only.

## Success Criteria *(mandatory)*

- **SC-001**: For every status × capability × path in the harness, the outcome matches spec 3.6
  (table copied in the test, not imported from code).
- **SC-002**: The Wave 1 isolation suite, the lifecycle suite and Marley's regression stay green.
- **SC-003**: Every whitelisted Marley method that writes without document hooks is either gated
  or reviewed as not writing clinic data (structural test).

## Decisions on spec gaps (proposed; for a person)

1. **Suspended writes** (spec 3.6 says only "no new appointments"). Enforced now: the matrix as
   written (no `write`). Proposed split for a person to approve, needing two new capabilities in
   `lifecycle.py`: `cancel_appointments` (Suspended ✓) and `record_safety` (Suspended ✓, for
   risk and safety records a clinical app declares). See the PR's "Decisions for you".
2. **Cancelled**: Desk is unreachable; `/clinic-export` replaces it. The Cancelled banner shows
   there.
3. **Portal visitors** (guests) on a suspended clinic's address see the same neutral notice as
   patients.
4. **Framework records** (the member's own User profile, password, notification settings) stay
   writable in every state that allows sign-in: they aren't clinic data.
5. **Administrative suspension** (abuse, legal, security) is not built: it needs a lifecycle
   state or hold of its own (person's decision).
