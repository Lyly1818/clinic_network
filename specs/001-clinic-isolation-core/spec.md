# Feature Specification: Clinic Isolation Core (Wave 1)

**Feature Branch**: `001-clinic-isolation-core`

**Created**: 2026-11-28

**Status**: Draft

**Input**: User description: "Implement Wave 1 to completion: the clinic_network core from
workflow.md section 5 and docs/spec.md Phase 1: api.py, scope registry, two-clinic test fixture,
isolation test harness, then the resolver and Clinic Domain, company fields with stamp/block
hooks, per-clinic crypto, audit log and same-clinic permission hooks. Gate: classification and
isolation suites green."

Source spec sections: 3.1–3.4, 3.7, 5.1, 7 (clinic isolation, field encryption, read audit),
10.1–10.5, 11, 12 (Phase 1).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Staff only ever see their own clinic's records (Priority: P1)

A receptionist at Clinic A signs in on Clinic A's address and works with patients, appointments,
encounters, providers and locations. Everything they can list, open, pick in a link field, search,
report on, print, export or download belongs to Clinic A. Clinic B's records don't exist for them,
whichever screen or interface they use, even if they know a record's identifier.

**Why this priority**: The platform hosts independent clinics in one installation. A single
cross-clinic leak is a health-data breach, so isolation is the product's precondition.

**Independent Test**: With two test clinics, each holding one record of every clinic-owned data
type, sign in as a Clinic A user and attempt every access path to each Clinic B record; every
attempt is refused or returns nothing, while the same paths to Clinic A records succeed.

**Acceptance Scenarios**:

1. **Given** Clinic A and Clinic B each have patients, **When** a Clinic A user lists patients,
   **Then** only Clinic A patients appear.
2. **Given** the identifier of a Clinic B patient, **When** a Clinic A user opens it directly,
   prints it or fetches it through the API, **Then** access is refused.
3. **Given** a Clinic B provider exists, **When** a Clinic A user searches providers in a link
   field, **Then** the Clinic B provider is not offered and can't be linked.
4. **Given** clinic-owned records in both clinics, **When** a Clinic A user runs a report,
   **Then** the report shows only Clinic A data, or the report is unavailable to clinic users if
   it can't be restricted.
5. **Given** a file attached to a Clinic B record, **When** a Clinic A user requests it,
   **Then** access is refused.

---

### User Story 2 - Each clinic's address leads to that clinic, and only its people get in (Priority: P1)

Each clinic has one or more web addresses. A request on a clinic's address is served as that
clinic. A person can sign in on a clinic's address only if they belong to that clinic (staff
granted to that clinic, or a client linked to one of its patients). Platform operators sign in
only on the platform's own address. Unknown addresses are treated as the platform.

**Why this priority**: The address is how the platform knows which clinic a request is for;
without it no record can be stamped or filtered.

**Independent Test**: Register two clinic addresses; sign in on each with users of each clinic
and with a platform operator; only the matching combinations succeed.

**Acceptance Scenarios**:

1. **Given** a verified address for Clinic A, **When** a request arrives on it, **Then** the
   request is served as Clinic A.
2. **Given** a Clinic A staff user, **When** they sign in on Clinic B's address, **Then** sign-in
   is refused with a message to use their clinic's address.
3. **Given** a Clinic A staff user, **When** they sign in on Clinic A's address, **Then** sign-in
   succeeds and their working clinic is Clinic A.
4. **Given** a platform operator, **When** they sign in on a clinic's address, **Then** sign-in is
   refused; on the platform address it succeeds.
5. **Given** an address that is registered but not verified, **When** a request arrives on it,
   **Then** it is not served as any clinic.
6. **Given** a Clinic A user authenticated by API credentials, **When** they call Clinic B's
   address, **Then** the call is refused.
7. **Given** an address's clinic assignment changes, **When** the next request arrives, **Then**
   it resolves to the new clinic without a restart.

---

### User Story 3 - Records belong to one clinic for life (Priority: P1)

When staff create a clinic-owned record, it is assigned to the clinic they are working in. They
can't assign it to another clinic, and nobody can later move it to another clinic.

**Why this priority**: Filtering by clinic is only as good as the clinic stamp on each record.

**Independent Test**: Create records as a Clinic A user with no clinic given, with Clinic A given
and with Clinic B given; then try to change a saved record's clinic.

**Acceptance Scenarios**:

1. **Given** a Clinic A user, **When** they create a patient without choosing a clinic, **Then**
   the patient belongs to Clinic A.
2. **Given** a Clinic A user, **When** they create a record naming Clinic B, **Then** creation is
   refused.
3. **Given** a saved Clinic A record, **When** anyone changes its clinic, **Then** the change is
   refused.
4. **Given** a data type the upstream healthcare product doesn't assign to a clinic (patients,
   providers), **When** the platform is installed, **Then** those records gain a clinic and it is
   required.

---

### User Story 4 - Nothing is shared by accident (Priority: P2)

The platform operator knows, for every kind of data installed, whether it belongs to a clinic,
belongs to a parent record, is shared reference data, is platform-only or is framework internals.
A kind of data that hasn't been classified is not readable by clinic users, and the automated
checks fail until someone classifies it.

**Why this priority**: Upstream updates add new data types; secure-by-default prevents a new type
from silently becoming visible across clinics.

**Independent Test**: Run the classification check on a fresh installation; it passes. Add an
unclassified data type; the check fails and clinic users can't read it.

**Acceptance Scenarios**:

1. **Given** a fresh installation, **When** the classification check runs, **Then** every
   installed data type has exactly one classification and every clinic-owned type carries a clinic.
2. **Given** a new unclassified data type, **When** a clinic user tries to read it, **Then** access
   is refused, and **When** the check runs, **Then** it fails naming the type.
3. **Given** a clinical module registers its own data types, **When** it is installed, **Then**
   their classifications are combined with the platform's without editing the platform.

---

### User Story 5 - Sensitive values are encrypted per clinic (Priority: P2)

Clinical modules can store sensitive text encrypted with a key that belongs to the clinic. A value
copied from one clinic's record into another clinic's record can't be read there. Keys are never
stored readable in the database.

**Why this priority**: Defence in depth: even a database copy or a misfiled value doesn't expose
another clinic's content.

**Independent Test**: Encrypt a value for Clinic A, decrypt it for Clinic A (matches), decrypt it
for Clinic B (fails); inspect stored data for readable keys (none).

**Acceptance Scenarios**:

1. **Given** text encrypted for Clinic A, **When** it is decrypted for Clinic A, **Then** the
   original text is returned.
2. **Given** text encrypted for Clinic A, **When** it is decrypted for Clinic B, **Then**
   decryption fails.
3. **Given** a new clinic, **When** it is set up, **Then** it gets its own key, stored only in
   wrapped form.
4. **Given** no master key is configured, **When** encryption is attempted, **Then** it fails
   with a clear error and nothing is stored unencrypted.

---

### User Story 6 - Reads and cross-clinic operations leave a tamper-evident trail (Priority: P2)

Each clinic has an audit trail of who read which record and how. Every operation that spans
clinics records who ran it and why. Nobody can edit or delete audit entries, and a daily seal
reveals any tampering.

**Why this priority**: Clinics are accountable for access to health data; the platform must show
who saw what, and prove the log is intact.

**Independent Test**: Record reads and a cross-clinic operation; confirm entries exist with the
right clinic; try to edit and delete them as every role (refused); alter an entry directly in
storage and run the daily seal check (tampering detected).

**Acceptance Scenarios**:

1. **Given** a clinical module records a read of a Clinic A record, **When** the trail is viewed by
   Clinic A, **Then** the entry shows user, record, action and time, and Clinic B can't see it.
2. **Given** code that must span clinics, **When** it runs, **Then** an entry records the user and
   the reason.
3. **Given** an audit entry, **When** any user tries to edit or delete it, **Then** it is refused.
4. **Given** sealed audit entries, **When** one is altered or removed in storage, **Then** the next
   integrity check reports the break.

---

### User Story 7 - Clinical modules plug in through one interface (Priority: P3)

A clinical module (mental health first) reaches the platform only through one published interface:
the current clinic, the same-clinic check, encryption, access logging, the list of registered
modules per clinic, and the logged cross-clinic context.

**Why this priority**: Keeps clinical modules independent of platform internals, so either can
change without breaking the other.

**Independent Test**: Register a module through configuration only; the interface lists it and
reports whether it is active for each clinic.

**Acceptance Scenarios**:

1. **Given** a module registers itself, **When** the platform lists modules for a clinic, **Then**
   the module appears with whether it is active there.
2. **Given** a record of another clinic, **When** the same-clinic check runs on it, **Then** it
   refuses.

---

### Edge Cases

- A request arrives with no clinic (platform address, background job, command line, install or
  migration): records are not filtered to a clinic for platform operations, but clinic users
  outside a request still work only within their own clinic.
- A staff user is granted to more than one clinic: they are refused, because each person has one
  account per clinic.
- A user with no clinic grant and no linked patient signs in on a clinic address: refused.
- A clinic address is registered in mixed case or with a port: matching ignores case and port.
- The clinic of a record is set to the same value again on save: not treated as a change.
- An upstream update adds its own clinic field to a data type that already has the platform's:
  the upstream-contract check fails until a migration reconciles them.
- Encrypting an empty value or an already encrypted value: returned unchanged.
- The audit trail grows large: sealing runs per day and per clinic and only covers new entries.
- A report that can't be restricted to one clinic: hidden from clinic users rather than shown
  unfiltered.

## Requirements *(mandatory)*

### Functional Requirements

**Clinic addresses and sign-in**

- **FR-001**: The system MUST map each request's address to at most one clinic using the clinic's
  verified addresses, ignoring case and port; unverified or unknown addresses map to no clinic.
- **FR-002**: The system MUST refuse sign-in on a clinic address to anyone who is neither staff
  granted to that clinic nor a client linked to a patient of that clinic.
- **FR-003**: The system MUST allow platform operators to sign in only on an address that maps to no
  clinic.
- **FR-004**: The system MUST refuse every authenticated request (session or API credentials) on a
  clinic address from a user who doesn't belong to that clinic.
- **FR-005**: Changes to clinic addresses MUST take effect on the next request.

**Classification**

- **FR-006**: Every installed data type MUST have exactly one classification: clinic-owned,
  belongs-to-parent, shared reference, platform-only or framework.
- **FR-007**: Classifications MUST be declarable by each installed module and combined
  automatically.
- **FR-008**: Unclassified data types MUST be readable only by platform operators.
- **FR-009**: An automated check MUST fail when any installed data type is unclassified or a
  clinic-owned type lacks a clinic field.

**Clinic ownership**

- **FR-010**: Clinic-owned data types that the upstream product doesn't assign to a clinic MUST gain
  a required clinic field.
- **FR-011**: New clinic-owned records MUST take the clinic of the current request or user when none
  is given, and MUST be refused when the given clinic differs from it.
- **FR-012**: A clinic-owned record's clinic MUST NOT change after creation.

**Isolation**

- **FR-013**: For clinic users, lists, direct reads, link searches, global search, reports, prints,
  exports, file downloads and API reads of clinic-owned data MUST return only the user's clinic.
- **FR-014**: Staff MUST be restricted to their own clinic even outside web requests (background
  jobs, scheduled tasks run on their behalf).
- **FR-015**: Platform-only data MUST be accessible only to platform operators.
- **FR-016**: Code MUST NOT bypass isolation except inside a logged cross-clinic context, enforced by
  an automated check.

**Encryption**

- **FR-017**: Each clinic MUST have its own data key, stored only wrapped by a master key held
  outside the database.
- **FR-018**: Encrypted values MUST be bound to their clinic so that decrypting with another
  clinic's key fails.
- **FR-019**: Encryption MUST leave empty and already-encrypted values unchanged.

**Audit**

- **FR-020**: The system MUST record read-audit entries (user, clinic, record, patient where known,
  action, reason, time) on request of a clinical module, without slowing the user's request.
- **FR-021**: Every cross-clinic operation MUST record user, reason, calling function and time.
- **FR-022**: No role MUST be able to edit or delete audit or cross-clinic entries.
- **FR-023**: A daily seal MUST chain each clinic's audit entries so that any later change,
  insertion or removal is detected by an integrity check.

**Public interface**

- **FR-024**: Clinical modules MUST be able to get the current clinic, check a record belongs to it,
  encrypt and decrypt, record access, list registered modules per clinic, and run logged
  cross-clinic code, through a single published interface.
- **FR-025**: The platform MUST keep working with no clinical module installed, and the upstream
  healthcare product's own behaviour MUST be unchanged for a single clinic.

### Key Entities

- **Clinic**: an independent practice; represented by the accounting company it uses. Owns its
  records, users, addresses and key.
- **Clinic Account**: the platform's record of a clinic: name, clinic, status, billing customer,
  primary contact, wrapped data key, created date. Platform-only.
- **Clinic Address (Clinic Domain)**: a web address, its clinic, whether it is primary, whether it
  is verified, its certificate status. Platform-only.
- **Classification (scope registry)**: for each data type, one of clinic-owned, belongs-to-parent,
  shared reference, platform-only or framework.
- **Audit Entry (Clinic Audit Log)**: clinic, user, address, data type, record, patient, action
  (read, print, export, API read, cross-clinic), reason, time, plus its seal. Clinic-owned,
  append-only.
- **Cross-Clinic Entry (Cross Clinic Access Log)**: user, reason, calling function, time.
  Platform-only, append-only.
- **Registered Module**: a clinical module's name, label and how to tell whether a clinic uses it.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In the two-clinic test, 0 of Clinic B's records are reachable by a Clinic A user
  across every access path (list, open, link search, report, print, export, file, API), for every
  clinic-owned data type.
- **SC-002**: 100% of installed data types are classified on a fresh installation.
- **SC-003**: 100% of sign-in attempts by users on another clinic's address, and by platform
  operators on clinic addresses, are refused.
- **SC-004**: 100% of attempts to change a record's clinic are refused.
- **SC-005**: 100% of values encrypted for one clinic fail to decrypt for another.
- **SC-006**: 100% of single-entry alterations or deletions of sealed audit entries are detected by
  the next integrity check.
- **SC-007**: The upstream healthcare product's own automated tests pass with the platform installed
  (single clinic, no clinical module).
- **SC-008**: Recording an access adds no noticeable delay to the user's request (the entry is
  written after the response).

## Assumptions

- A clinic is an accounting Company with a Clinic Account, one per clinic, in one shared
  installation (source spec ADR-001). Companies without a Clinic Account (the platform's own, or
  any Company on a site that hosts no clinics) aren't clinics, and upstream behaviour is unchanged
  for them.
- Staff belong to exactly one clinic: a provider working at two clinics has two accounts (source
  spec 3.2). Staff membership is a clinic grant on the user.
- A client's portal account is linked through the upstream patient record's existing user link;
  no second, competing link is added in this wave (source spec 5.1 lists `portal_user`; the
  upstream product already has one, so it is reused).
- Platform operators are the platform roles plus the framework's administrator roles.
- Outside web requests (jobs, command line, tests, install, migration) there is no address; the
  clinic is the acting user's own clinic, and system processes with no clinic act as the platform.
- The master key is supplied by the environment or site configuration; a hardware or cloud key
  service can replace it later without changing stored data.
- Which data types are read-audited, and which fields are encrypted, is decided by clinical modules
  (mental health, later waves); this wave provides the mechanism.
- Reports that can't be restricted to one clinic are hidden from clinic users in this wave; per
  report overrides come later if clinics need them.
- Out of scope for this wave (later waves of the source spec): clinic account lifecycle and
  billing, provisioning and custom-domain setup, support access grants, data subject requests and
  other GDPR records, export and purge, session security settings (2FA, idle timeout).
