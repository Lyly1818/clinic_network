# Feature Specification: Per-clinic Export and Purge (90 days)

**Feature Branch**: `006-export-purge`

**Created**: 2026-11-29

**Status**: Draft

**Input**: Wave 2 task card B1 (`wave2/task-cards.md`): "Export of one Company ... `export_patient`
... Purge notices ... Purge job: only when `lifecycle.purge_allowed()` ... Early purge at the
clinic's written request: designed, not built."

Source spec sections: 3.5 (Per-clinic data tools: "Export (full record set of one Company) ...
purge 90 days after cancellation"), 3.6 (Cancelled: "Download a full export of its data";
Archived: "records held encrypted for 90 days, then purged; the clinic is notified at cancellation
and 30 and 7 days before purge"), 7 (field encryption; read audit "print and export write Clinic
Audit Log rows"; Access requests: "exports one client's record ... as PDF and machine-readable
JSON ... and logs the disclosure"), 11 (isolation row: "per-clinic export and purge touch only
their clinic"; Platform row: "purge runs 90 days after cancellation and not before"), 12 Phase 2
("Per-clinic export contains all of that clinic's records and none of another's").

Builds on [the lifecycle contract](../002-clinic-account-lifecycle/contracts/lifecycle.md)
(`purge_allowed`, `mark_purged`, Purge notice events) and on
[the suspension contract](../005-suspension/contracts/suspension.md) (`clinic_export_methods`,
`/clinic-export`). Contract: [contracts/export-purge.md](contracts/export-purge.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic admin downloads the clinic's complete data (Priority: P1)

The clinic is the data controller. At any time (and in particular during the 90 days after
cancellation) its admin can get every record and file the clinic holds, readable without the
platform: JSON and CSV per DocType plus the files, in one ZIP, with encrypted fields decrypted.

**Why this priority**: the contract makes the export the clinic's responsibility before the
platform deletes the data (spec 3.6); without it the purge destroys the controller's records.

**Independent Test**: two clinics with records, files and an encrypted value; export Clinic A;
the ZIP holds every `direct` record of A (and their child rows and files) and nothing of B.

**Acceptance Scenarios**:

1. **Given** Clinic A and Clinic B with records, **When** A's admin requests an export, **Then** a
   background job writes a ZIP holding, for every `direct` DocType in the scope registry, every
   record of A as JSON (child rows nested) and CSV (one per DocType and per child table), A's
   files, and a manifest; no record name, value or file of B appears in it.
2. **Given** an A record holding a value encrypted with A's key, **When** A is exported, **Then**
   the export holds the plain value.
3. **Given** a DocType a clinical app declares `direct` later, **When** A is exported, **Then** its
   records are included with no change to the export code.
4. **Given** a ready export, **When** A's admin downloads it on A's address, **Then** it streams
   and a Clinic Audit Log row (`export`) records the download; **When** A's non-admin staff, a
   patient, B's admin or a platform user asks, **Then** it is refused.
5. **Given** a clinic is cancelled, **When** the cancellation commits, **Then** a full export is
   prepared automatically and stays available on `/clinic-export` until purge (a Cancelled
   clinic can't reach Desk).

---

### User Story 2 - One patient's records for an access or portability request (Priority: P2)

A patient asks the clinic for their data (GDPR access / portability). The clinic runs a job that
exports that one patient's records as JSON plus a PDF summary, and the disclosure is logged.

**Why this priority**: needed by the later Data Subject Request card (C1); the function and its
format are fixed here so C1 only calls it.

**Acceptance Scenarios**:

1. **Given** patient P of Clinic A, **When** `export_patient(A, P)` runs, **Then** the ZIP holds P's
   Patient record, every A record linking to P, the Files, Comments, Contacts and other carriers
   referencing those records, a manifest and `summary.pdf`; no other patient's records.
2. **Given** a patient of Clinic B, **When** `export_patient(A, that patient)` is called, **Then**
   it is refused.
3. **Given** a clinical app lists a DocType in `clinic_patient_export_exclude` (patient exports)
   or `clinic_export_exclude` (every export), **When** such an export runs, **Then** that
   DocType's records, and the Files, Comments and other records pointing at them, are withheld
   and the manifest says so.

---

### User Story 3 - The clinic is told before its data is deleted (Priority: P1)

At cancellation and 30 and 7 days before the purge, the clinic's admins and the account's
primary contact get an email and an in-app notification with the purge date and the export link.

**Acceptance Scenarios**:

1. **Given** a Purge notice event (90, 30 or 7 days), **When** its transition commits, **Then** one
   email (and one in-app alert per user) goes to each enabled Clinic Admin of that clinic and the
   primary contact (if a member of that clinic only), naming the purge date and `/clinic-export`
   on the clinic's verified platform subdomain (never its own domain; without one, no link).
2. **Given** the same notice job runs twice, **Then** nothing is sent twice.
3. **Given** the transition rolls back, **Then** nothing is sent.
4. The message carries no clinical content.

---

### User Story 4 - Purge deletes one clinic, and only that clinic (Priority: P1)

After the export window and the last notice, the platform (processor) deletes everything the
clinic held: every record and file of its Company, its users, and finally its data key, then
records the purge through the lifecycle.

**Why this priority**: an over-broad delete destroys another controller's records; an incomplete
one keeps data the platform must not keep.

**Independent Test**: two clinics with records, child rows, files (one with the same content in
both clinics), users, versions and audit rows; purge A; every B row and file is byte-for-byte
unchanged and nothing of A remains.

**Acceptance Scenarios**:

1. **Given** a clinic for which `lifecycle.purge_allowed()` is False (any status but Archived, or
   Archived before the window and notice period are over), **When** the purge runs, **Then** it
   deletes nothing and records nothing as purged.
2. **Given** an Archived clinic A with `purge_allowed(A)`, **When** the purge runs, **Then** every
   `direct` record of A and its child rows, A's files on disk (unless another clinic's File row
   uses the same stored file), framework rows pointing at A's records (versions, shares, user
   permissions, ...), A's global search and stored password rows, A's Deleted Document copies,
   A's export files, and A's users are gone; then A's wrapped data key; then
   `lifecycle.mark_purged(A)` records the Purged event. A's Clinic Audit Log rows and seals stay,
   and A's chain still verifies (D5).
3. **Given** Clinic B, **When** A is purged, **Then** every B record, child row, file, user and
   setting is unchanged byte for byte.
4. **Given** the purge stops half-way (crash, deploy), **When** it runs again, **Then** it carries on
   and finishes; nothing is deleted twice or missed.
5. **Given** a purge run, **Then** a Clinic Purge Log (platform scope, not purged) records when it
   ran, its counts per DocType (no record names) and any failure.
6. **Given** an Archived clinic A with a platform subdomain and domains of its own (one created by
   hand, which has no claim and is never re-checked), **When** A is purged, **Then** none of those
   hosts resolves to A, A has no domain claim left, and every other clinic's domains, claims and
   mail holds are unchanged (D10).
7. **Given** the Clinic Signup that made clinic A, **When** A is purged, **Then** the row is kept
   with its address and the signer's name, email and postal address, its `request_ip` is empty,
   and every other clinic's signup is unchanged (D11).

### Edge Cases

- A patient export for a patient with no records beyond the Patient: Patient plus summary only.
- An encrypted value that can't be decrypted with the clinic's key: exported as stored and listed
  in the manifest (`undecryptable`); the export doesn't fail.
- A File whose stored content is shared with another clinic (Frappe stores identical content once):
  the purge deletes A's File row but keeps the stored file while another row uses it.
- A file stored at an external URL: not fetched; listed in the manifest.
- An export requested while one is queued or running for the same clinic: the running one is
  returned.
- Reactivation after cancellation: the cancellation export is no longer kept until purge; it
  expires like any other.
- The primary contact's user is kept (disabled, no clinic membership): the Clinic Account links to
  it (decision D3).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The clinic export MUST include every record of every DocType that the scope registry
  resolves to `direct` (with a `company` field), filtered by that Company, with its `via_parent`
  child rows, read from the registry at run time.
- **FR-002**: Values with the encryption prefix MUST be decrypted with the clinic's key.
- **FR-003**: The export MUST be built by a background job and stored outside the public and
  private file folders; only the clinic's admins (Clinic Admin role or the account's primary
  contact, members of that clinic, on its address) can download it.
- **FR-004**: Requests and downloads MUST write Clinic Audit Log rows (`export`).
- **FR-005**: A clinic whose status allows `export` (Trial to Cancelled) MUST be able to request
  and download; the methods are `clinic_export_methods` so Suspended and Cancelled clinics reach
  them.
- **FR-006**: `export_patient(company, patient)` MUST export one patient's records and carriers as
  JSON plus a PDF summary, and refuse a patient of another clinic.
- **FR-007**: Purge notices MUST be sent from the after-commit queue of the Purge notice event,
  once per event.
- **FR-008**: The purge MUST run only when `lifecycle.purge_allowed(company)`, delete only that
  Company's data, delete the wrapped data key last, then call `lifecycle.mark_purged`.
- **FR-009**: The purge MUST be resumable and commit in batches.
- **FR-010**: Each purge run MUST be logged in a platform record that the purge doesn't delete,
  with counts and no record names or values.
- **FR-011**: Exports expire after 7 days and their files are deleted; the export made at
  cancellation is kept until the purge (or a reactivation).

### Key Entities

- **Clinic Data Export** (`direct`): one export request: kind (Clinic / Patient), patient (name,
  not a Link, so it never blocks the patient's erasure), source, status, requested by, finished on,
  expires on, size, SHA-256, record count. The ZIP lives in
  `sites/<site>/private/clinic_exports/<hash of company>/`.
- **Clinic Purge Log** (`platform`): one purge of one clinic: status, attempts, started and
  finished on, counts per DocType, files, users, last error.

## Success Criteria *(mandatory)*

- **SC-001**: In a two-clinic test, Clinic A's export holds 100% of A's `direct` records (by
  DocType and name) and 0 of B's.
- **SC-002**: After purging A, a snapshot of B (every `direct` row and child row, files' bytes,
  users and user permissions, versions, Clinic Account) is identical to the one before.
- **SC-003**: After purging A, no `direct` row of A, no file only A used, no user only A had, and
  no wrapped key of A remain.
- **SC-004**: A purge interrupted after its first batch completes on the next run.

## Decisions on spec gaps (proposed; for a person)

- **D1 Export format**: ZIP with `manifest.json`, `records/<DocType>.json` (records with child
  rows nested), `records/<DocType>.csv`, `records/<DocType>.<table field>.csv`,
  `files/<File name>/<file name>`; patient exports add `summary.pdf`. Format version 1.
- **D2 Export storage and expiry**: ZIPs are stored unencrypted on the (encrypted) disk outside
  `/files`, for 7 days, then deleted; the cancellation export is kept until purge. Alternative:
  encrypt each ZIP with the clinic key, so purging the key also shreds forgotten copies.
  **Decided 2026-11-29**: keep ZIPs unencrypted (the alternative was declined).
- **D3 Users at purge**: users who belong only to the purged clinic are deleted (no Deleted
  Document copy). The primary contact is kept, disabled and without clinic membership, because
  the Clinic Account (kept as the platform's record) links to it. **Decided 2026-11-29**: keep
  the primary contact disabled (the alternative, clearing `primary_contact` and deleting that
  user, was declined).
- **D4 Company row kept**: Company is `global` in the registry and the Clinic Account (and the
  platform's billing records) link to it, so the purge keeps the Company row (name and settings)
  and deletes everything company-scoped under it (accounts, cost centers, warehouses included).
- **D5 Audit trail of the clinic**: **Decided 2026-11-29: kept.** The purge deletes neither the
  clinic's Clinic Audit Log rows nor its Clinic Audit Seals (constitution: audit rows are
  append-only, no role edits or deletes them), so `verify_chain` still passes for a purged clinic.
  The Company row is kept (D4), so the rows' `company` link holds; after the purge the clinic has
  no members, so only platform roles with read on Clinic Audit Log (System Manager) see them. The
  Clinic Purge Log records how many rows were kept. The platform also keeps the Clinic Lifecycle
  Events, Clinic Purge Log and Cross Clinic Access Log.
- **D6 Psychotherapy notes in exports** (open, for a person): until decided, the spec's rule
  holds: author-only content is "excluded from exports" (spec 7). A clinical app lists such
  DocTypes in `clinic_export_exclude`; both the full and the patient export withhold them and
  whatever points at them (Files, Comments, ...). `clinic_patient_export_exclude` withholds from
  patient exports only. The open question: should the controller's full export before purge
  include them (the clinic loses them otherwise)?
- **D7 PDF summary**: generated by a small built-in PDF writer (Latin-1 text), not Frappe's
  `get_pdf`, which needs wkhtmltopdf or a browser not present on every bench. Characters outside
  Latin-1 show as "?" in the PDF; the JSON is exact.
- **D8 Early purge at the clinic's written request**: designed, not built (contract §"Early
  purge"). **Decided 2026-11-29**: not built for now; the 90-day window stands for every clinic
  and the lifecycle contract is unchanged.
- **D10 Addresses at purge** (review N4-S3 of PR 19): the purge removes the clinic's addresses, as
  its last step before the key (contract, Purge step 7). **Decided 2026-12-01: as proposed**, all
  five points (each alternative was declined):
  - *Clinic Domain Claim*: all deleted, through the controller, so a domain that no longer
    verifies when its claim goes keeps its mail on hold (`domains.hold_on_removal`), as for any
    other removal. It costs one TXT lookup per verified claim. Alternative: delete the rows
    directly, with no lookup; that would lift the hold of a failing domain.
  - *Clinic Reset Hold*: kept, the clinic's earlier ones too. A hold protects users of every
    clinic whose mailbox is on the domain, and only a Platform Admin lifts one. Alternative:
    delete the purged clinic's holds once no enabled user has an address on the domain.
  - *Clinic Domain*: the clinic's own domains are deleted; a name under the platform domain is
    kept, unverified, so it resolves to nothing and stays taken. A clinic that ever existed keeps
    its address and name, as `provisioning.release` already says; a signup-made clinic's label
    is held by its Clinic Signup anyway, this covers the clinics set up by hand. Alternative:
    delete it too, which frees a hand-set clinic's label for a new signup.
  - *Where in the purge*: last before the key. After the records, so a DNS lookup or a hold that
    fails can't keep patient data past its date; before the key and the Purged event, so a clinic
    recorded as purged has no address. Alternative: first, so the hosts stop resolving before any
    record goes; a failing lookup would then stop the purge before it deleted anything.
  - *Notice*: the Platform Admins get one in-app notice naming the own domains that were removed,
    as at a withdrawal: each has an nginx entry and a certificate to remove by hand. Alternative:
    no notice.

  Nothing gives an Archived clinic a host again afterwards: `domains.verify_claim` verifies no
  claim of an Archived clinic, and a Clinic Domain of an Archived clinic is neither created
  verified nor becomes verified, for a Platform Admin either (`domains.validate_clinic_domain`).
  Nor does it get a new domain of its own, unverified either: once the clinic is purged nothing
  would remove that row, and a domain that has a Clinic Domain verifies for no other clinic, so
  its real owner would be locked out. An unverified address under the platform domain is
  accepted (it resolves to nothing and no clinic can claim it): that is how the platform address
  is kept, and how it moves if the platform domain moves (specs/003 contract).
- **D11 Clinic Signup at purge** (decided 2026-12-01 as recommended; **confirmed by a person on
  2026-12-01**, when PR 41 was merged. Spec 7 says to confirm the specifics, retention among
  them, with a data protection advisor): the signup that made the clinic is the platform's record. The purge keeps
  the row and its `claimed_slug`, which holds the clinic's address (D10), and keeps the signer's
  name, email and postal address, consistent with D3, which keeps the primary contact. It clears
  only `request_ip`: the IP served the signup abuse checks and has no use after the purge. No
  Version of the row holds the old value. Alternatives: keep the IP too; or also clear the
  signer's name, email and address (the Clinic Account and the kept primary contact would still
  name the person).
- **D9 Patient export scope**: records the Patient only points to (its billing Customer, its
  practitioner) are not included. **Decided 2026-11-29**: leave the Customer out.
