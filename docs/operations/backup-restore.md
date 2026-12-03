# Runbook: backups, restore and the restore drill

Source spec: 7 (deployment controls: "Encrypted disks and encrypted, off-site, tested backups;
quarterly restore drill, including restoring a single clinic from a backup copy"), 11 (upgrades:
"Back up production; confirm it restores on staging"; "Rollback: restore the backup and the
previous image tag"), 3.5 ("restore of one Company from a backup copy"), 12 Phase 2. Design and
rules: [specs/010-restore](../../specs/010-restore/spec.md),
[contract](../../specs/010-restore/contracts/restore.md).

All clinics share one site (ADR-001, option B), so a site backup holds every clinic. Two kinds of
restore follow from that:

| Situation | Do | Effect on other clinics |
| --- | --- | --- |
| The site is lost or broken (disk, upgrade gone wrong) | **Full restore** of the site backup | Every clinic goes back to the backup's time |
| One clinic lost records (deleted by mistake, bad import, a bug) | **Restore one clinic** into the live site | None: only the clinic's missing records come back |

Never full-restore the live site to repair one clinic: every other clinic would lose its work
since the backup.

## 1. Schedule

| What | When | Kept | Where |
| --- | --- | --- | --- |
| `bench --site <site> backup --with-files` (database, public and private files, and a copy of the site config) | nightly, 02:00 server time, by cron or the platform's backup job | 35 days (proposed, decision R15) | the server's backup volume (encrypted disk), then the database and files copied off-site |
| Off-site copy: **the database and the two files tarballs only** (`*-database-enc.sql.gz`, `*-files-enc.tar`, `*-private-files-enc.tar`) | right after each backup | same retention | object storage in another region: server-side encryption, versioning, write-once retention lock, no delete right for the server's credentials |
| The site config copy (`*-site_config_backup*.json`) | written by every backup | deleted by the backup job right after the backup (or kept on the server's encrypted volume only, mode 600) | **never off-site, never with the backups** (below) |
| Before every upgrade (spec 11 step 2) | before `bench update` / a new image | until the next monthly upgrade succeeded | as above |
| Restore drill (section 5) | quarterly, and before each major upgrade | its result in the operations log | a scratch site, dropped after |

Retention matters for purge: the purge of a cancelled clinic (specs/006) deletes the live data,
but backups keep the clinic's ciphertext and wrapped key until they age out. The purge is complete
only when the last backup taken before it is gone, so retention must stay short and fixed, and
the clinic contract should name it.

## 2. Encryption of backups, and where the keys live

Backups are encrypted twice: on disk (encrypted volume, encrypted bucket) and by Frappe itself.
Turn on **System Settings → Encrypt Backups** (`encrypt_backup`): the database dump and the two
files tarballs are encrypted with `gpg` under the passphrase `backup_encryption_key`, and get
`-enc` in their names. Frappe generates the passphrase in the site config on the first encrypted
backup.

**The site config copy is not encrypted** (review M5), although its name gets `-enc` too: Frappe's
`backup_encryption` encrypts the database and files only. That file holds `backup_encryption_key`
itself, the database password and, if anyone put it there, the master key. So it never goes
off-site or next to the backups: the backup job deletes it, or keeps it only on the server's
encrypted volume. After a disaster, the site config is rebuilt from the secret manager (database
credentials, `backup_encryption_key`, `encryption_key`), never from a backup set.

Frappe's own `gpg` call puts the passphrase on its command line for the seconds it runs (upstream
behaviour): the backup server runs no other users' processes.

| Secret | Lives in | Never in | Lost means |
| --- | --- | --- | --- |
| **Clinic master key** (`CLINIC_MASTER_KEY`, 32 bytes, base64): wraps every clinic's data key | the KMS / secret manager; given to the processes as an environment variable; an escrow copy offline with two named people | `site_config.json` (bench backup copies the site config into every backup set), the backups, the repository, tickets | every encrypted field of every clinic unreadable, in the site and in every backup |
| Backup passphrase (`backup_encryption_key`) | the site config on the server (Frappe reads it there) **and** the secret manager | the off-site bucket, the site config copy that a backup writes (deleted, above), the repository | the encrypted backups can't be opened |
| Clinic data keys | `Clinic Account.wrapped_data_key`, so in the database and its backups | — | useless without the master key (wrapped, bound to the clinic's Company) |
| MariaDB root password | secret manager | backups, repository | a new one is set from the host |

Why the master key never goes into the site config: `bench backup` writes
`<date>-<site>-site_config_backup.json`, unencrypted, next to the database dump, so a key there
would sit with the data it protects. The restore drill fails if a backed-up site config holds
`clinic_master_key` (a development bench, whose site config holds a test key, runs it with
`--allow-key-in-config`), and fails if a given backup has no site config copy to check.

The crypto code reads `CLINIC_MASTER_KEY` from the environment first, then from the site config
(`clinic_network/crypto.py`). Rotating the master key is not built yet (spec 14 risk: "rotation
tested on staging").

## 3. Full restore of the site (disaster, upgrade rollback)

1. Stop the web and worker processes (maintenance page), so nothing writes meanwhile.
2. Fetch the backup set (database, files, private files) from off-site if the server's copy is
   gone; decrypt with the passphrase if the restore command isn't given it.
3. ```bash
   bench --site <site> restore <date>-<site>-database-enc.sql.gz \
     --with-public-files <…>-files-enc.tar --with-private-files <…>-private-files-enc.tar \
     --encryption-key "$BACKUP_ENCRYPTION_KEY" --db-root-password "$DB_ROOT_PASSWORD"
   bench --site <site> migrate      # when the code is newer than the backup
   ```
4. Make sure `CLINIC_MASTER_KEY` is the production key (a clinic record with an encrypted field
   opens), then start the processes. Smoke test on two clinic domains and the platform domain
   (spec 11 step 5).
5. Tell the clinics the time their data went back to (spec 7 breaches: without undue delay, if
   data was lost).

## 4. Restore one clinic into the live site

Platform Admin or System Manager only (a platform operation; clinics don't do this themselves).
The tool puts back the clinic's records the live site no longer has, never overwrites a record
the site still has, and refuses anything that would touch another clinic. Details and every
refusal: [the contract](../../specs/010-restore/contracts/restore.md).

### 4.1 Get the clinic's data from the backup (a backup extract)

On a scratch site holding the production backup: on the live server, or on an isolated scratch
host with production-grade controls (encrypted disk, no other users, production access rules).
**Never on staging**: staging holds synthetic data only (spec 11). The host must hold the
production master key (`CLINIC_MASTER_KEY`): the extract is signed with a key derived from it, and
the live site accepts only extracts signed so (review M4). No password goes on a command line:
bench reads them from the scratch site's own config (mode 600), and gpg from a file.

```bash
# a scratch site holding the backup; its own config (0600) gives bench its passwords
mkdir -p sites/restore-scratch.localhost
(umask 077; python3 -c 'import json,os,secrets; json.dump({"db_name": "_scratch" + secrets.token_hex(8),
  "db_password": secrets.token_urlsafe(24), "root_password": os.environ["DB_ROOT_PASSWORD"],
  "admin_password": secrets.token_urlsafe(24)}, open("sites/restore-scratch.localhost/site_config.json", "w"))')
bench new-site restore-scratch.localhost --force
# before the data arrives: a copy of the site never runs jobs or sends mail
bench --site restore-scratch.localhost set-config pause_scheduler 1
bench --site restore-scratch.localhost set-config mute_emails 1
# decrypt the backup files with a passphrase file (umask 077), then restore the plain copies
gpg --batch --pinentry-mode loopback --passphrase-file <0600 file> -o db.sql.gz -d <…>-database-enc.sql.gz   # and both tarballs
bench --site restore-scratch.localhost restore db.sql.gz \
  --with-public-files files.tar --with-private-files private-files.tar --force

# the clinic's records as stored (ciphertext stays ciphertext), its file rows and contents
bench --site restore-scratch.localhost execute clinic_network.data.restore.extract \
  --kwargs "{'company': '<Company>', 'name': 'clinic-<date>.zip'}"
```

The extract lands in `sites/restore-scratch.localhost/private/clinic_restores/clinic-<date>.zip`.
It holds everything of the clinic the backup holds (author-only content included: it never
leaves the platform). Treat it like the backup: encrypted disk only, never by mail, deleted at
the end.

A **clinic export** (B1 ZIP, specs/006) can be used instead when the platform made it (its
SHA-256 is recorded on a Clinic Data Export of the clinic) and its manifest lists the fields it
decrypted (`decrypted_fields`; older exports are refused: make a new one). Its values in those
fields are encrypted again with the clinic key. Prefer the backup extract: it is complete and
keeps the stored ciphertext.

### 4.2 Dry run on the live site

Copy the source into the live site's inbox `sites/<site>/private/clinic_restores/` (mode 600,
owner frappe), then:

```bash
bench --site <site> execute clinic_network.data.restore.check_now \
  --kwargs "{'company': '<Company>', 'source': 'clinic-<date>.zip'}"
```

(or `POST /api/method/clinic_network.data.restore.request_dry_run` with `company` and `source`,
which queues the same check as a job; the result is on the **Clinic Restore Log**). Only a
Platform Admin or System Manager acting as the platform (not a clinic member, not a support user
under a clinic's grant) may. Read the report:

| Report key | Meaning |
| --- | --- |
| `records.<DocType>` | `source` rows, `insert` (missing in the site), `skip` (the site still has them for this clinic: kept as they are), `children` |
| `files` | `write`, `reuse` (same content already stored), `remote`, `missing_content`, `unsafe_url` (rows not restored), `without_record`, `collisions` |
| `files.public` | files of clinic records that the source makes public (refused) |
| `encrypt` | clinic export only: values that will be encrypted again, per field (the fields the export decrypted) |
| `ciphertext` | `decrypts` / `undecryptable` with the live clinic key; `kept` (listed undecryptable by the export); `planted_ciphertext` (not listed: refused) |
| `not_restored`, `unknown`, `dropped_columns` | audit and export rows (never restored), DocTypes the site no longer has, columns it no longer has |
| `missing_links` | links to global records that exist nowhere, per `DocType.field` |
| `missing_clinic_links`, `loose_names`, `foreign_links` | links to clinic records that exist nowhere, that match only without case or trailing spaces, or that are another clinic's |
| `portal_users`, `practitioner_users`, `series_jumps` | refused users and naming series jumps |
| `refusals` | empty, or the reason codes below |

| Refusal | What to do |
| --- | --- |
| `NotAClinic`, `ClinicStatus` | wrong Company, or the clinic is Archived (decision R5: not restorable) |
| `UnknownSource`, `UnknownExport` | not a backup extract or a platform-made clinic export (or the ZIP was changed) |
| `BadSignature` | the extract was changed, or made on a host with another master key: make it again on a host with the production key |
| `ExportWithoutFields`, `PlantedCiphertext` | a clinic export made before exports listed their decrypted fields, or holding ciphertext the export didn't list: make a new export, or use a backup extract |
| `OtherCompany`, `MixedCompany` | the source isn't (only) this clinic's: wrong extract |
| `Collision`, `LooseName`, `ForeignLink`, `PortalUser`, `PractitionerUser`, `FileCollision` | the live site gave a name, a path or a user of the source to another clinic since the backup, or the source names one only as the database compares names. Nothing is restored automatically: a person decides record by record |
| `MissingLink` | a restored record links to a clinic record that exists nowhere: restore that record too (a fuller extract), never waived |
| `MissingGlobalLink` | a restored record links to a global record (an Item, a User, ...) that exists nowhere. Restore it first, or run the dry run again with `allow_missing_links=True` once a person accepted the dangling links (the log records it) |
| `PublicFile` | a file of a clinic record would be public: the source is wrong |
| `SeriesJump` | a restored name is more than 100,000 past its naming series counter: the source is wrong |
| `KeyMismatch` | no stored ciphertext decrypts with the live key: wrong master key in this process, or a backup of another site |
| `Malformed`, `TooLarge` | the ZIP is damaged or beyond the limits (contract: 1,000,000 members, 2 GiB a member, 200 GiB in all): make the extract again |

### 4.3 Restore

Within 24 hours of a dry run that passed:

```bash
bench --site <site> execute clinic_network.data.restore.restore_now --kwargs "{'log': '<Clinic Restore Log>'}"
```

(or `POST …/clinic_network.data.restore.request_restore` with `log`, which queues it). The job
checks again: if the source or the site changed since the dry run, it refuses
(`ChangedSinceDryRun`): run a new dry run. Otherwise it inserts everything in one transaction,
raises the naming series past the restored names, commits, then puts the files in place. The
Clinic Restore Log shows `Restored` and the rows per DocType; the clinic's Clinic Audit Log gets
a row (action `cross_clinic`, "Clinic data restored from a backup copy"), and the Cross Clinic
Access Log the platform user and reason.

### 4.4 After the restore

- Search: restored records aren't in the global search until it is rebuilt:
  `bench --site <site> execute frappe.utils.global_search.rebuild_for_doctype --args "['<DocType>']"`
  for each restored DocType that is searchable.
- Ledgers aren't reposted, and no document controller ran: for restored accounting documents,
  have the clinic check its reports.
- Users are not restored. A restored Patient whose portal user was deleted has no login; the
  clinic invites the person again.
- Delete the source from the inbox and the scratch site (`bench drop-site … --no-backup`, then
  remove the archived folder it leaves).
- Tell the clinic what was restored (counts from the log), and when the backup was taken.

## 5. The restore drill (quarterly)

`scripts/restore_drill.sh` (in this repository) does the whole drill against a scratch site and
exits 0 only if it passed. From the bench directory:

```bash
export DB_ROOT_PASSWORD=…                 # MariaDB root
export CLINIC_MASTER_KEY=…                # from the KMS
export BACKUP_ENCRYPTION_KEY=…            # if the backups are encrypted
apps/clinic_network/scripts/restore_drill.sh --site <site> --company "<a clinic>"
# or with last night's backup instead of a new one:
apps/clinic_network/scripts/restore_drill.sh --site <site> --company "<a clinic>" \
  --backup sites/<site>/private/backups/<date>-<site_slug>
```

It:

1. takes a backup with files (or uses `--backup`), and fails if the backed-up site config holds
   the master key, or if a given backup has no site config copy to check;
2. decrypts it into a private work folder (gpg reads the passphrase from a 0600 file), creates the
   scratch site (`restore-drill.localhost`; its name must contain `drill`, and it must not exist;
   the root and admin passwords are in its own 0600 config, never on a command line), pauses its
   scheduler and mutes its mail, marks it a drill site (`restore_drill_site` in its own config),
   and restores the backup and its files there;
3. fingerprints every clinic (row counts and SHA-256 per DocType, and of the stored files), and
   checks that the master key unwraps the drill clinic's data key (`key_check`);
4. extracts the drill clinic (signed), **wipes** it on the scratch site (`drill_wipe`, refused on
   any site whose own config lacks `restore_drill_site` or whose name lacks `drill`), dry-runs and
   restores it;
5. fingerprints every clinic again: each must equal what the backup held, byte for byte; the
   restored one included;
6. drops the scratch site and deletes the work folder (`--keep` keeps them for a person to look
   at).

The drill proves, each quarter: the backup opens (passphrase), the files are in it, the master key
in the KMS unwraps the clinic's data key (`key_check`) and decrypts its stored values (the dry run
counts them; a clinic with no encrypted values gets a loud note that only the unwrap was proven:
pick a clinic with encrypted fields), and one clinic can be restored without touching the others. Record the date, the backup used, the clinic,
the output's last lines and who ran it in the operations log.

**Before an upgrade** (spec 11 step 2, "confirm it restores on staging"): staging holds synthetic
data only, so production data never goes there (review M5). Two drills:

- on staging, with a staging backup: proves the new code restores and migrates a backup;
- with the production backup just taken, on the live server's scratch site or an isolated scratch
  host with production-grade controls (encrypted disk, no other users, the production master key
  from the KMS, the work folder and scratch site removed after): proves production's backup opens
  and restores.

**CI**: the app's test suite runs the same round trip on every push (`test_restore`: extract,
wipe, dry run, restore, fingerprints of four clinics compared). The shell script itself is not in
the CI workflow yet (it needs a second site and the database root password in the job); to add it,
run after the test step on the CI bench:
`DB_ROOT_PASSWORD=root apps/clinic_network/scripts/restore_drill.sh --site <ci site> --company "<a test clinic>" --allow-key-in-config`.
