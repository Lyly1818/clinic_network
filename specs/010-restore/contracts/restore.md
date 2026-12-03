# Contract: restore of one clinic from a backup copy (`clinic_network.data.restore`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5 ("restore of
one Company from a backup copy"), 7 (deployment controls: "encrypted, off-site, tested backups;
quarterly restore drill, including restoring a single clinic from a backup copy"), 11 (upgrades:
"Back up production; confirm it restores on staging"), 12 Phase 2 (deployment controls: backups,
restore drill). Builds on [export and purge](../../006-export-purge/contracts/export-purge.md)
(what a clinic's data is, ZIP format 1) and on
[the lifecycle](../../002-clinic-account-lifecycle/contracts/lifecycle.md) (which states allow it).
Runbook: [docs/operations/backup-restore.md](../../../docs/operations/backup-restore.md).

## What it does

Puts back into the **live** site the records of one Company that the live site no longer has,
from a copy of that Company's data, without touching any other clinic and without overwriting
anything the live site still holds. It never rolls the site back: every other clinic keeps the
work done since the backup.

## Sources

A source is a ZIP in the restore inbox `sites/<site>/private/clinic_restores/`, named by its file
name only (`[A-Za-z0-9._-]+\.zip`, never a path). Both kinds use the B1 ZIP layout (format 1):
`manifest.json`, `records/<DocType>.json` (records with child rows nested under their table
field), `files/<File name>/<file name>`. CSV members are ignored.

| Kind (`manifest.kind`) | Made by | Values | Accepted when |
| --- | --- | --- | --- |
| `Clinic` | B1's clinic export (`export.run_export`) | decrypted | a Clinic Data Export of the target Company records this ZIP's SHA-256 (provenance: the platform made it; a ZIP edited after download is refused), **and** its manifest lists `decrypted_fields` (exports made before that key existed are refused: make a new export) |
| `Backup extract` | `restore.extract(company)`, run on a scratch site restored from a site backup (`bench backup`) | as stored (ciphertext stays ciphertext) | its `signature.json` verifies (below); checked before anything else of the source is read |

`Patient` exports and any other kind or format are refused (`UnknownSource`).

**Signed extracts** (review M4): `extract` adds `signature.json` = `{"members": {<member>: SHA-256},
"hmac": HMAC-SHA256(key, canonical JSON of members)}` over every other member (the manifest
included), keyed by `crypto.derived_key("restore-extract:v1")`, a key derived from the master key
and never stored. Only a site holding the same master key makes an extract the live site accepts;
the scratch site restored from the live site's own backup does. A changed, added or removed member,
or another master key, refuses (`BadSignature`).

**Size limits** (review L4), read from the ZIP's own directory before any member is read:
`MAX_MEMBERS` (1,000,000 members), `MAX_MEMBER_BYTES` (2 GiB uncompressed for one member: a records
file or a stored file), `MAX_TOTAL_BYTES` (200 GiB uncompressed in all); beyond any of them,
`TooLarge`. Python's `zipfile` stops reading a member at its declared size. Two members of one name
refuse (`Malformed`).

**From a site backup** (decision R1): the backup is restored on a scratch site (never on the live
site), `bench --site <scratch> execute clinic_network.data.restore.extract --kwargs
'{"company": "<Company>"}'` writes the extract into the scratch site's inbox, the operator copies
it into the live site's inbox and runs the dry run there. The runbook and
`scripts/restore_drill.sh` script it. The extract holds the clinic's records as stored, its
unstamped attached File rows (B1's export has their contents only), and the stored contents of
its files; not the Clinic Audit Log or Clinic Data Export rows (below). It is as sensitive as the
backup itself and is deleted once the restore is done.

## What is restored

For every DocType of the source that is a clinic DocType in the live site (`data.clinic_doctypes()`,
read at run time) except `restore.NOT_RESTORED`:

- a record whose name is **not** in the live site is inserted as it was (every column the live
  table still has, child rows included, `creation`/`modified`/`owner`/`docstatus` unchanged);
- a record whose name is in the live site **for the same Company** is skipped, with its child
  rows and attached files (decision R3): the live row is newer, and a restore never overwrites;
- a record whose name is in the live site for **another Company, or for none**, refuses the whole
  restore (`Collision`). So does a child row whose name exists anywhere in the live site.

Rows are inserted directly (`frappe.db.bulk_insert`, inside `api.cross_clinic`), not through
their controllers: submitted ledger documents can't be re-submitted one by one, and controllers
would re-stamp, re-name or re-validate what was valid when it was made. Consequently no
`doc_events` run, and what the controllers would have refreshed is not: Versions and other
framework rows (not in the source), global search rows (rebuilt on request, runbook), stored
passwords (`__Auth`, not in the source). Ledgers aren't reposted.

| Part | Rule |
| --- | --- |
| Clinic Audit Log | never restored (`NOT_RESTORED`): append-only, and never deleted, so nothing is missing; a restored row would be forged history |
| Clinic Data Export | never restored: its ZIP is not in the source |
| A DocType unknown to the live site, or no longer `direct` | not restored; counted in the report |
| Columns the live table no longer has | dropped; their names are in the report |
| Encrypted values, `Clinic` source | re-encrypted with the live clinic key (below) |
| Encrypted values, `Backup extract` | kept as stored; checked to decrypt with the live clinic key |
| `File` rows | `thumbnail_url` cleared (the thumbnail isn't in the source); a local file's content written from the source (below) |
| Naming series | each `Series` counter that a restored name continues (`<prefix><digits>`, an existing `Series` row named `<prefix>`) is raised to at least that number, never lowered; a name more than `MAX_SERIES_JUMP` (100,000) past the counter refuses (`SeriesJump`, review L6): a shared counter pushed far ahead would skip numbers for every clinic |

### Encryption

B1's export records, in its manifest, exactly which fields it decrypted:
`"decrypted_fields": {"<DocType>": ["<field>", ...]}`, child-table DocTypes included (decision R4 as
revised by review H2/M1; `export._Builder._plain`). A `Clinic` source's plain values in those fields,
and only those, are encrypted again with `api.encrypt(value, company)`. Nothing is guessed from the
live site, and no hook is read.

A value in a `Clinic` source that still starts with `enc:v1:` is kept as it is only if the
manifest lists it in `undecryptable` (doctype, name, field): the export tried and failed. Any other
is refused (`PlantedCiphertext`): it would be stored as ciphertext no key opens, or double-encrypted.
A `Backup extract`'s ciphertext is checked with `api.decrypt(value, company)`: if none of its
encrypted values decrypts with the live key, the restore is refused (`KeyMismatch`: another master
key, or another clinic key); some failing is counted, not refused (B1 does the same).

### Files

A `File` row to insert that is attached to a clinic (`direct`) DocType must be private:
`is_private` = 1 and a `/private/files/` (or remote) URL, the rule a save keeps
(`scope.ClinicFileMixin`, review M3); else refused (`PublicFile`).

A `File` row to insert whose `file_url` is local must name one file directly in the site's
`private/files` or `public/files` (`data.files.stored_path`) and have its content in the source,
else the row is not restored (counted: `unsafe_url`, `missing_content`). Then:

- the stored path exists with the same content (MD5) → the row uses it (Frappe stores identical
  content once);
- it exists with other content, or doesn't exist but a live File row of another Company (or an
  unstamped one not in the source) names it → refused (`FileCollision`): never write into or point
  at another clinic's file;
- its URL matches only without case, accents or trailing spaces (as the database and Frappe's
  `find_file_by_url` compare) the `file_url` or `thumbnail_url` of a File row of another Company
  (or an unstamped one not in the source), or its name matches so a stored file that no row of
  this clinic alone uses, or another path of the same source → refused (`FileCollision`,
  isolation review H3): the disk would hold both names and Frappe could serve the other file;
- otherwise the content is written there.

Remote URLs are restored as rows only. File contents in the source without a File row (B1's
unstamped attached files) are not restored and are counted (`without_record`).

Contents are staged under `private/clinic_restores/.staging/<log>/` before the commit, and linked
into place after it, exclusively (`os.link`): if the path was taken in between by other content,
the file is stored under a new unique name and its row points there. A job that dies after the
commit leaves the staging folder; `restore.daily` (and the next restore job) finish it, and remove
the staging folder of a restore that didn't commit.

## Refusals (dry run and restore)

The restore inserts nothing unless the report has no refusal. Each refusal is a reason code:

| Code | When |
| --- | --- |
| `NotAClinic` | the Company has no Clinic Account |
| `ClinicStatus` | the clinic is Archived (decision R5) |
| `UnknownSource` | not a ZIP of format 1 with a `manifest.json` of kind `Clinic` or `Backup extract` |
| `UnknownExport` | a `Clinic` ZIP whose SHA-256 is not recorded by a Clinic Data Export of the Company. The check stops there: nothing of the ZIP is compared with the site (isolation review L4) |
| `OtherCompany` | `manifest.company` isn't the target Company |
| `MixedCompany` | a record whose `company` isn't the target (an unstamped `File` is accepted only if attached to a record of a clinic DocType in the source, review L3); a child row whose `company` is set to another Company |
| `Malformed` | a record without a name, a name twice (also two names the database holds as one: case, accents, trailing spaces), a child row whose `parent`/`parenttype`/`parentfield` don't match its record, two ZIP members of one name |
| `Collision` | a record name in the live site for another Company or none; a child row name anywhere in the live site; either matched exactly or only as the database compares names (case, accents, trailing spaces) |
| `LooseName` | a restored row's link (Link, Dynamic Link in it or its child rows, `File.attached_to_name`) is found in the live site only as the database compares names, not exactly (review H1): after the restore, a join would reach that record |
| `ForeignLink` | a restored row links to a live record of another clinic |
| `MissingLink` | a restored row links to a clinic record that is neither in the source nor in the live site (review L1); never waived |
| `MissingGlobalLink` | a restored row links to a global or framework record that exists nowhere (report `missing_links`, per `DocType.field`), unless the dry run was requested with `allow_missing_links=True` (recorded on the log) |
| `PortalUser` | a restored Patient's `user_id` doesn't exist exactly, or fails `tenancy.validate_patient_portal_user` (Administrator, Guest, platform or superuser roles, clinic staff, a member of another clinic; review M2) |
| `PractitionerUser` | a restored Healthcare Practitioner's `user_id` doesn't exist exactly, or fails `provisioning._practitioner_user_allowed` (only staff of the practitioner's own clinic) |
| `ForeignUser` | any user a restored row names (a Link-to-User field of the record or a child row, or a Dynamic Link of type User) is a member of another clinic or holds a platform, superuser or support role (isolation review M8; the rule of `user_links.has_permission`, spec 012). Report `foreign_users` per `DocType.field`; a user of no clinic is counted in `users_without_clinic`, not refused; Administrator and Guest are neither |
| `PublicFile` | above |
| `FileCollision` | above |
| `KeyMismatch` | above |
| `BadSignature`, `TooLarge` | above |
| `ExportWithoutFields`, `PlantedCiphertext` | above |
| `SeriesJump` | above |

## Dry run first, then restore

```python
from clinic_network.data import restore

restore.request_dry_run(company: str, source: str, allow_missing_links: bool = False) -> str  # whitelisted POST
restore.request_restore(log: str) -> str                    # whitelisted POST; the log of a passed dry run
restore.run_dry_run(log: str)                               # job (queue "long")
restore.run_restore(log: str)                               # job (queue "long")

# command line (bench execute, Administrator), synchronous
restore.check_now(company, source, allow_missing_links=False) -> dict  # dry run: {"log", "status", "error", "report", "restored"}
restore.restore_now(log: str) -> dict                       # restore after check_now: the same keys
restore.extract(company: str, name: str | None = None) -> str   # scratch site: writes inbox/<name>, returns it
restore.fingerprint(company: str) -> dict                   # counts and hashes per DocType and of the files
restore.fingerprints() -> dict                              # fingerprint of every clinic, by Company
restore.key_check(company: str) -> dict                     # drill: {"unwraps": bool}: the master key opens the clinic key
restore.drill_wipe(company: str) -> dict                    # drill scratch site only (below)
restore.daily()                                             # scheduler: lost jobs, staging leftovers
```

- **Who**: Platform Admin or System Manager (Administrator passes) **acting as the platform**:
  `tenancy.access()` must be `platform` or `all`, as for support grant requests (review L2). A
  clinic member who holds such a role, and a support user under a clinic's grant, have the
  clinic's access class and are refused. A platform operation, not clinic self-service.
- `request_dry_run` checks the source name, creates a **Clinic Restore Log** (status `Checking`,
  the source's SHA-256) and enqueues `run_dry_run` after commit. The job builds the report and
  sets `Ready` (no refusal) or `Refused`.
- `request_restore(log)` needs a `Ready` log checked less than `restore.VALID_HOURS` (24) ago,
  and no other restore of the Company `Queued` or `Restoring`; it sets `Queued` and enqueues
  `run_restore` after commit.
- `run_restore` locks the Clinic Account row, needs `Queued`, commits `Restoring`, then checks
  again: the source's SHA-256 must be the dry run's, and the report built now must be the dry
  run's, exactly (else `Refused`, error `ChangedSinceDryRun`: run a new dry run). It then
  inserts, stages the files, raises the series and marks the log `Restored` with its counts **in
  one transaction** (all or nothing), commits, and links the staged files into place.
- A failure rolls back, removes the staging folder, marks the log `Failed` with the error class
  only (Error Log: class and stack, as B1), and inserts nothing.
- Lost jobs: a log `Checking`, `Queued` or `Restoring` for longer than `restore.STALE_HOURS`
  (job timeout + 1 hour) is marked `Failed` (`LostJob`) by `daily` and by the next request.

## Logging

- **Clinic Restore Log** (platform; Platform Admin and System Manager read; nobody creates it by
  hand or deletes it): company, status (`Checking`, `Ready`, `Refused`, `Queued`, `Restoring`,
  `Restored`, `Failed`), source file name, source kind, source SHA-256, allow missing links,
  requested by, checked on,
  restore requested by, restored on, report (JSON), restored (JSON: DocType → rows inserted,
  `files_written`), error. Counts and reason codes only: **never a record name or value**
  (a Patient may be named after the person).
- Each `run_dry_run` and `run_restore` runs in `api.cross_clinic(reason)`: a Cross Clinic Access
  Log row with the user and the reason.
- A restore that inserted rows writes one Clinic Audit Log row for the clinic (action
  `cross_clinic`, reason "Clinic data restored from a backup copy", reference the Clinic Restore
  Log): the clinic's own trail shows the platform restored data. (Clinic Audit Log has no
  `restore` action; see decision R8.)

## Drill helpers

- `fingerprint(company)`: per clinic DocType (except `NOT_RESTORED`), the row count and a SHA-256
  over its rows and child rows in name order (`File.thumbnail_url` left out), and the count and a
  SHA-256 of its files' stored contents. Equal fingerprints = the same records, byte for byte.
- `drill_wipe(company)`: deletes the clinic's records (except `NOT_RESTORED`), child rows, File
  rows and the stored files only they use, **only on a site whose own `site_config.json` has
  `restore_drill_site: 1` and whose name contains `drill`** (review M6: `frappe.conf` merges
  `common_site_config.json`, so `bench set-config -g` would arm every site; the file is read
  directly). Also Administrator only, which is not the guard. The drill script creates and names
  its scratch site so.
- `key_check(company)`: encrypts and decrypts a probe value with the clinic key, so the master key
  in this process is proven to unwrap the clinic's data key from the backup, whether or not the
  clinic holds encrypted values (review L7).

## Hooks part `hooks_parts/restore.py`

```python
clinic_scope = {"platform": ["Clinic Restore Log"]}
doc_events = {"Clinic Restore Log": {"on_trash": "clinic_network.audit.refuse_delete"}}
scheduler_events = {"daily": ["clinic_network.data.restore.daily"]}
```

No hook for other apps: the fields to encrypt again come from the export's manifest (review H2).
