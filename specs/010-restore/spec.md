# Feature Specification: Per-clinic Restore and Backup Drill

**Feature Branch**: `010-restore`

**Created**: 2026-12-01

**Status**: Draft

**Input**: Wave 2 task card C2 (`wave2/task-cards.md`): "Restore one Company's records from a site
backup (or a B1 export) into the live site without touching other clinics: dry-run report first,
then restore; refuses if ids collide with another clinic's records. Backup runbook
(`docs/operations/backup-restore.md`): schedule, encryption of backups, where the master key lives
(not with the backups), and a scripted restore drill that CI or a person can run against a scratch
site."

Source spec sections: 3.5 (Per-clinic data tools: "restore of one Company from a backup copy"), 7
(deployment controls: "Encrypted disks and encrypted, off-site, tested backups; quarterly restore
drill, including restoring a single clinic from a backup copy"), 11 (upgrade procedure: "Back up
production; confirm it restores on staging"; "Rollback: restore the backup"), 12 Phase 2
("deployment controls (backups, restore drill)"); risks table in 14 ("Backups span all clinics:
one clinic's restore or deletion is hard"; "Master or clinic key loss").

Builds on [export and purge](../006-export-purge/contracts/export-purge.md) (what a clinic's data
is, ZIP format 1) and [the lifecycle](../002-clinic-account-lifecycle/contracts/lifecycle.md).
Contract: [contracts/restore.md](contracts/restore.md). Runbook:
[docs/operations/backup-restore.md](../../docs/operations/backup-restore.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Put back one clinic's lost records without rolling back the others (Priority: P1)

A clinic deleted records by mistake (or an import or a bug destroyed them). All clinics share one
site, so restoring the site backup would throw away every other clinic's work since the backup.
A platform admin restores only that clinic's missing records from the backup.

**Why this priority**: spec 3.5 lists it as a platform data tool, and 14 names "one clinic's
restore" as the cost of one shared site; without it, the only recovery is a full rollback.

**Independent Test**: two clinics (R restored, S bystander) plus the shared A and B; extract R from
a copy, wipe R, dry run, restore; every clinic's fingerprint (rows and child rows per DocType,
stored file contents) equals the one before.

**Acceptance Scenarios**:

1. **Given** a backup extract of clinic R and a live site where R lost records, **When** a platform
   admin runs the dry run, **Then** the report gives, per DocType, the rows that would be inserted
   and skipped, the files written or reused, and no refusal; nothing is written but the log.
2. **Given** that dry run, **When** the restore runs, **Then** exactly the missing records (with
   child rows and files) are inserted as they were, R's encrypted values decrypt with R's key, and
   every other clinic's records and files are unchanged byte for byte.
3. **Given** an R record the live site still has (changed since the backup), **When** R is
   restored, **Then** the live record is kept as it is (never overwritten).
4. **Given** a restored record named by a naming series whose counter went back, **When** R is
   restored, **Then** the counter is raised past the restored name.
5. **Given** a failure during the restore, **Then** nothing is inserted, no file is placed, and the
   log is Failed with the error class only.

---

### User Story 2 - Refuse anything that would touch another clinic (Priority: P1)

**Acceptance Scenarios** (each: Refused, nothing inserted, the restore can't be queued):

1. A source of another Company, or one whose records belong to several Companies.
2. A record name the live site holds for another clinic (or for none); a child row name the live
   site holds anywhere.
3. A restored record linking to another clinic's record; a restored Patient whose portal user is a
   member of another clinic.
4. A file path that holds other content, or that another clinic's File row names.
5. A clinic export (B1 ZIP) the platform didn't make, or changed after it was made; an unknown
   format; a Company that isn't a clinic; an Archived clinic.
6. Ciphertext none of which decrypts with the live clinic key.

---

### User Story 3 - Dry run first, by the platform only (Priority: P1)

**Acceptance Scenarios**:

1. Only Platform Admin and System Manager can request a dry run or a restore; clinic admins, staff
   and patients are refused.
2. A source is a file name in the site's restore inbox, never a path.
3. A restore needs a dry run that passed, less than 24 hours old; if the source or the site
   changed since (the report built again differs), it is refused and nothing is inserted.
4. The Clinic Restore Log holds counts and reason codes only, never a record name or value; the
   clinic's Clinic Audit Log records the restore; the log can't be deleted.

---

### User Story 4 - Backups the platform can trust, proven each quarter (Priority: P1)

The platform takes nightly encrypted backups, keeps them off-site, keeps the master key away from
them, and runs a scripted drill each quarter (and before upgrades) that restores the backup on a
scratch site and restores one clinic there.

**Acceptance Scenarios**:

1. The runbook states the schedule, retention, encryption of backups, where each key lives, the
   full-site restore, the one-clinic restore and how to read the report.
2. `scripts/restore_drill.sh --site <site> --company <clinic>` backs up (or takes a given backup),
   fails if the backed-up site config holds the master key, restores it on a scratch site, extracts,
   wipes and restores the clinic there, compares every clinic's fingerprint with the backup's, and
   drops the scratch site; it exits 0 only if all of that passed.
3. The wipe the drill uses is refused on any site not marked as a drill site.

### Edge Cases

- A file in the source without a File row (B1 exports carry contents of unstamped attached files
  only): not restored, counted.
- A local File row without its content in the source, or with an unsafe URL: the row is not
  restored (it would point at whatever the path holds), counted.
- A DocType the site no longer has, or a column it no longer has: not restored / dropped, listed.
- The path of a staged file taken by other content between the commit and the move: the file goes
  under a new name and its row points there.
- A worker killed after the commit: the next restore job or the daily job puts the staged files in
  place; killed before: the staging folder is removed.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The restore MUST read the clinic's DocTypes from the scope registry at run time
  (`data.clinic_doctypes()`), like the export and purge.
- **FR-002**: It MUST insert only records whose name is not in the live site, and never update or
  delete a live row of any clinic.
- **FR-003**: It MUST refuse, before writing anything, any source with a record or child row whose
  name, link, portal user or file path belongs to another clinic, or whose records are not all the
  target Company's.
- **FR-004**: A restore MUST follow a dry run that passed, of the same source (SHA-256), within 24
  hours, and MUST refuse if the report built again differs.
- **FR-005**: Only Platform Admin and System Manager MUST be able to run it; it runs as a background
  job (or synchronously from `bench execute`), inside `api.cross_clinic(reason)`.
- **FR-006**: The insert MUST be one transaction: all of the restore or none of it.
- **FR-007**: Values a clinic export decrypted MUST be encrypted again with the clinic key (exactly
  the fields its manifest lists); stored ciphertext MUST be checked to decrypt with the live key; a
  backup extract MUST carry a valid signature made with a key derived from the master key.
- **FR-008**: Every dry run and restore MUST be logged in a platform record holding counts and
  reason codes only; a restore MUST also write a Clinic Audit Log row for the clinic.
- **FR-009**: A scripted drill MUST restore a backup on a scratch site and restore one clinic there,
  verifying every clinic byte for byte, runnable by a person or CI.
- **FR-010**: The runbook MUST state the backup schedule, backup encryption and where the master key
  lives (not with the backups).

### Key Entities

- **Clinic Restore Log** (`platform`): one dry run and, if it passed and was requested, its restore:
  company, status (Checking, Ready, Refused, Queued, Restoring, Restored, Failed), source file name,
  kind and SHA-256, who asked (dry run, restore), checked on, restored on, report (JSON), restored
  (JSON: DocType → rows), error class.
- **Restore source**: a ZIP in `sites/<site>/private/clinic_restores/`: a B1 clinic export or a
  backup extract (`restore.extract`, same layout, values as stored).

## Success Criteria *(mandatory)*

- **SC-001**: After extract → wipe → restore of clinic R, R's fingerprint equals the one before, and
  S's, A's and B's are unchanged.
- **SC-002**: Each refusal in the contract has a test, and in each the four clinics' fingerprints
  are unchanged.
- **SC-003**: A restore after a site change since its dry run inserts nothing.
- **SC-004**: The drill script passes on the dev bench against a two-clinic site.

## Decisions for you (spec gaps filled; for a person)

- **R1 Site backup as a source**: a site backup is never loaded into the live database, and the app
  doesn't parse SQL dumps. It is restored on a **scratch site** (any bench but the live site's
  database), `restore.extract(company)` writes the clinic's records **as stored** (ciphertext stays
  ciphertext) in B1's ZIP layout with kind `Backup extract`, and that file is restored into the live
  site. Scripted by `scripts/restore_drill.sh` and the runbook. Alternative: a restore that reads a
  second database connection directly (needs database credentials in the app, and a parser for
  Frappe's schema across versions).
- **R2 Which B1 exports are accepted**: only those the platform made, recognised by the SHA-256 a
  Clinic Data Export of the Company records. A ZIP edited after download (a clinic could add rows
  or change `owner`, `docstatus`, links) is refused (`UnknownExport`). Alternative: accept any
  ZIP of the right company (a clinic-supplied ZIP would then be an import path with no controller
  checks).
- **R3 A record the live site still has for the same clinic**: skipped, never overwritten (with its
  child rows and attached files). The live row is newer. A restore therefore brings back what is
  missing; it can't undo edits. Alternatives: refuse the whole restore (no partial recovery
  possible), or overwrite (loses work done since the backup).
- **R4 Which fields to encrypt again (B1 sources)** (*superseded by review H2/M1 below: the export's
  manifest lists the fields it decrypted; the hook and the live-row guess are gone*): B1 decrypts every `enc:v1:` value without
  recording the field. The restore encrypts (a) fields a clinical app declares in a new hook
  `clinic_encrypted_fields = {"<DocType>": ["<field>"]}` (its own DocTypes) and (b) any Data/Text
  field that holds an `enc:v1:` value in some live row of that DocType. The hook is a new extension
  point for clinical apps (constitution III): a person should confirm it. Better long-term, and
  **not done here** (B1's module): the export's manifest lists the encrypted fields of each record
  (`export.py`), so a restore needs no guess. Backup extracts don't have this problem.
- **R5 Lifecycle**: restore allowed in Trial, Active, Past due, Suspended and Cancelled; **refused for
  Archived** clinics, purged or not. Archived is terminal and nobody can reach its data; restoring
  a purged clinic would bring back data the processor deleted at the controller's contract end
  (spec 3.6), with no key, users or address, and the purge (which runs once) would never delete it
  again. Bringing a purged clinic back is a legal and contractual decision; not built. The restore
  changes no lifecycle state.
- **R6 Not restored**: Clinic Audit Log (append-only and never deleted; restored rows would be forged
  history) and Clinic Data Export (its ZIP isn't in the source); framework rows not in any source
  (Versions, global search, stored passwords), users. Ledgers aren't reposted. Inserting bypasses
  the controllers (as the purge's deletes do): no `doc_events`, no validation.
- **R7 One transaction**: all or nothing. The source is read one DocType at a time, inserts are
  batched (500 rows per statement); Frappe's write cap counts statements (200,000), far above a
  clinic's. A clinic far larger than today's would need batch commits with resume (the skip rule
  makes a rerun safe), at the cost of a partly restored clinic after a failure.
- **R8 Audit action**: the clinic's Clinic Audit Log row uses action `cross_clinic` (reason "Clinic
  data restored from a backup copy"), because `audit.ACTIONS` and the DocType's options have no
  `restore`. **Change elsewhere, not made**: add a `restore` action to `audit.py` and the Clinic
  Audit Log DocType.
- **R9 Interface**: two whitelisted POST methods (`request_dry_run`, `request_restore`) for Platform
  Admin / System Manager, plus `bench execute` entry points (`check_now`, `restore_now`). No Desk
  button. Alternative: buttons on the Clinic Restore Log or Clinic Account form.
- **R10 What the log records**: counts and reason codes only. On this site a Patient's name is the
  person's name (`Patient RX` in the tests), so record names are personal data and stay out of
  platform logs, as in the Clinic Purge Log. To see which records collide, a person queries the
  site.
- **R11 File paths**: a path holding other content, or named by another clinic's File row, refuses
  the restore. Between the commit and the move, a path taken meanwhile gets the file under a new
  unique name (the row follows; Attach fields still naming the old URL show a missing file rather
  than another clinic's). `thumbnail_url` is cleared (thumbnails aren't in sources).
- **R12 Dry run validity**: 24 hours, and the report built at restore time must equal the dry run's
  exactly. Alternative: a longer window, or a restore that proceeds when only the skip counts grew.
- **R13 Missing links** (*superseded by review L1 below: refused*): links to records that exist nowhere are counted, not refused (a restored
  record of a deleted practitioner keeps its link, as Frappe does after a forced delete).
- **R14 The extract includes withheld DocTypes**: `clinic_export_exclude` (author-only content,
  D6 of specs/006) doesn't apply to backup extracts: they never leave the platform, and a restore
  that dropped them would lose the clinic's notes.
- **R15 Backup schedule and retention** (runbook section 1): nightly with files, 35 days, off-site
  copy in another region with a retention lock, a backup before every upgrade, the drill quarterly
  and before major upgrades. 35 days is a proposal: it bounds how long a purged clinic's ciphertext
  survives in backups and should be in the clinic contract.
- **R16 The master key is never in `site_config.json`** in production (bench backup copies the site
  config into each backup set): it comes from the KMS through `CLINIC_MASTER_KEY`. The drill fails
  when a backed-up site config holds it (`--allow-key-in-config` for development benches, whose
  site config holds a test key).
- **R17 The drill's wipe** (`drill_wipe`) is app code, guarded by the site config flag
  `restore_drill_site` (the script sets it on its scratch site only) and Administrator (*tightened
  by review M6 below: the site's own config file, and "drill" in the site's name*). Alternative:
  keep it in the script as raw SQL.
- **R18 CI**: the round trip runs in the app's test suite on every push; `scripts/restore_drill.sh`
  is **not added to the CI workflow** (`.github/` is outside this card). The runbook gives the
  command to add after the test step.

## Independent review (2026-12-01) and fixes

An independent security review of this branch found the issues below. Each got a failing test
first (`tests/test_restore.py`, commit c0dee43; the reviewer's probes reproduced), then the fix.
Contract and runbook updated to match.

| Id | Finding | Fix |
| --- | --- | --- |
| H1 | `_links` looked names up with `IN` (MariaDB: no case, accents or trailing spaces) but checked them case-sensitively, so a link `"pATIENT ry"` or `"Patient RY "` to another clinic's record passed as "missing"; after the restore a join reached it | Any live row the database returns that isn't exactly the name asked for refuses (`LooseName`), for Links, Dynamic Links (parents and child rows) and `File.attached_to_name`. Record and child names: already refused as `Collision` on any match, now tested with variants. Two source names the database holds as one (`_name_key`: case-folded, accents and trailing spaces dropped) are `Malformed`. Users: exact names only (M2) |
| H2 | B1 exports were encrypted again only for hook-declared fields or fields seen encrypted in live rows: with no live ciphertext in a field, plaintext was stored | `export._Builder._plain` records the fields it decrypted (child DocTypes too); the manifest carries `decrypted_fields` (additive key, format stays 1). The restore encrypts exactly those; an export without the key is refused (`ExportWithoutFields`: make a new export); a value still `enc:v1:` that the manifest doesn't list as undecryptable is refused (`PlantedCiphertext`) |
| M1 | Any clinic member typing `enc:v1:…` into an ordinary field made that field "encrypted" for every restore | The live-row guess and the proposed `clinic_encrypted_fields` hook are removed (H2) |
| M2 | A restored `Patient.user_id` was checked only for other clinics' membership | `tenancy.validate_patient_portal_user` on an in-memory Patient (refuses Administrator, Guest, platform and superuser roles, clinic staff, other clinics' members), and the user must exist with exactly that name (`PortalUser`). `Healthcare Practitioner.user_id`: `provisioning._practitioner_user_allowed` (staff of the practitioner's own clinic only) and exact existence (`PractitionerUser`). Both called, not edited |
| M3 | A File of a clinic record could be restored public (`is_private` 0, `/files/…`) | Refused unless `is_private` = 1 and the URL is `/private/files/` or remote, the rule `scope.ClinicFileMixin._keep_private` keeps on save (`PublicFile`) |
| M4 | Backup extracts were trusted on `kind: "Backup extract"` alone | `extract` adds `signature.json`: HMAC-SHA256 over every member's SHA-256 (manifest included), keyed by `crypto.derived_key("restore-extract:v1")` (the existing public derivation; `crypto.py` unchanged). Verified first, before anything else of the source (`BadSignature`). The drill extracts on a scratch site restored from the same site's backup, so the key matches: drill passed |
| M5 | Runbook: the site config copy isn't encrypted by Frappe's backup encryption and holds `backup_encryption_key`; and it ran a drill with production data on staging | Runbook: the site config copy never goes off-site (deleted after each backup, or kept on the server's encrypted volume only); one-clinic extracts and production-data drills run on the live server's scratch site or an isolated scratch host with production-grade controls; staging drills use staging backups. The drill script reads the config copy directly (it is never gpg-encrypted, though named `-enc`) |
| M6 | `drill_wipe` read `frappe.conf`, which merges `common_site_config.json`: `bench set-config -g` armed every site | The flag is read from the site's own `site_config.json` only, and the site's name must contain `drill`; Administrator is still required but isn't the guard. Tests: flag only in the merged config, and flag in the site's config on a non-drill name, both refused |
| L1 | Links to targets that exist nowhere were accepted | A clinic (direct) target neither in the source nor live refuses (`MissingLink`, never waived). A global/framework target that exists nowhere is reported per `DocType.field` (`missing_links`) and refuses (`MissingGlobalLink`) unless the dry run is requested with `allow_missing_links=True`, stored on the log (`allow_missing_links`) and used again by the restore |
| L2 | `_only_platform` checked roles only | Also `tenancy.access()` must be `platform` or `all` (as `support_access.request_grant`): a clinic member holding Platform Admin, and a support user under a clinic's grant, are refused. Roles are checked first, then the access class |
| L3 | An unstamped File attached to a non-clinic DocType was accepted with no company | Accepted unstamped only when attached to a record of a clinic DocType in the source; else `MixedCompany` |
| L4 | No limits on ZIP members | From the ZIP's directory, before reading: `MAX_MEMBERS` 1,000,000, `MAX_MEMBER_BYTES` 2 GiB, `MAX_TOTAL_BYTES` 200 GiB (`TooLarge`); duplicate member names `Malformed`. Records files are still read twice in the check (names, then rows) and once more in the restore: kept, to hold one DocType in memory at a time |
| L5 | Drill script put secrets on command lines | gpg reads the passphrase from a 0600 file in the work folder (`--passphrase-file`); the scratch site's own 0600 config holds the root and admin passwords, which bench reads from there for `new-site --force`, `restore` and `drop-site` (checked on the bench); stripped from a kept scratch site's config, and from one left behind by a failed drop |
| L6 | A restored name could push a shared series counter arbitrarily high | Refused when a name's number is more than `MAX_SERIES_JUMP` (100,000) past the live counter (`SeriesJump`) |
| L7 | Drill: a `--backup` without its site config skipped the key check; a clinic without ciphertext proved nothing about the master key | Fails without the config copy. New `restore.key_check(company)` encrypts and decrypts a probe with the clinic key from the restored backup: the master key must unwrap it, whatever the clinic holds; the script fails otherwise, and prints a loud note when the clinic has no stored ciphertext for the dry run to decrypt |

Decided differently from the review's wording, for a person to confirm:

- **H2, undecryptable values**: the review asked to refuse any value in a listed field that already
  starts with the ciphertext prefix. A value the export *tried* and failed to decrypt is listed in
  its manifest's `undecryptable` (doctype, name, field); such a value is kept as it is (it opens
  with no key, as in the live site), and only an unlisted one is refused. Refusing those too would
  make any export holding one damaged value unrestorable. Provenance (the export's SHA-256 on a
  Clinic Data Export) already rules out a ZIP edited after it was made.
- **M2, the restored rows only**: the user checks run on rows the restore inserts; a skipped row is
  the live one, already checked when it was saved.
- **L1, links to records of the source that are skipped**: a link to a name the source holds for
  the same DocType counts as satisfied (the record is inserted, or the clinic's live record is kept).

### Wave 2 isolation review (2026-12-01), restore findings

From `reviews/wave2-isolation-review.md` (items "before #45 merges"). Failing tests first
(`TestIsolationReviewFindings`, commit 6cf9d15), then the fixes.

| Id | Finding | Fix |
| --- | --- | --- |
| M8 | Only `Patient.user_id` and `Healthcare Practitioner.user_id` got user rules; a ToDo allocated to another clinic's staff and a Contact linked to another clinic's client were restored, which `user_links.has_permission` (spec 012) refuses on a save | Every user a restored row names (Link-to-User fields of the record and its child rows, from `user_links.user_link_fields`, and Dynamic Links of type User, as `user_links._values` reads them) is checked: a member of another clinic, or a holder of a platform, superuser or support role, refuses (`ForeignUser`, counted per `DocType.field`); a user who belongs to no clinic now is a former member and is only counted (`users_without_clinic`). Such links would also let a purge of this clinic delete that user's rows site-wide (review L5). The two stricter rules of review M2 still apply |
| L4 | A ZIP refused as `UnknownExport` still ran the whole check, and its counts told which names exist in other clinics | The check stops at `UnknownExport`, as at `BadSignature`: the report holds that refusal only |
| H3 (restore half) | Frappe finds a File row by URL without case, accents or trailing spaces, the disk doesn't: a restored `Scan.pdf` beside another clinic's `scan.pdf` could make Frappe serve that clinic's file | A File row to insert whose URL matches, only in that loose way, a File row of another clinic (or an unstamped one not in the source), `file_url` or `thumbnail_url`; or whose stored name matches so a file on disk that no row of this clinic alone uses; or another path of the same source: `FileCollision`. Exact matches keep their rules. `data/files.py` is unchanged (export and purge keep exact matching); the request-path guard on `/private/files/` is another session's fix on main |

Decided here, for a person to confirm: **Administrator and Guest** in a user field are neither
refused nor counted. The framework writes them into rows itself (a system assignment, a guest
communication), they gain nothing from a link, and refusing them would refuse ordinary restores.

