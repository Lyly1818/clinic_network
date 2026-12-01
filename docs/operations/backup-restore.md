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
| `bench --site <site> backup --with-files` (database, public and private files, site config) | nightly, 02:00 server time, by cron or the platform's backup job | 35 days (proposed, decision R15) | the server's backup volume (encrypted disk), then copied off-site |
| Off-site copy | right after each backup | same retention | object storage in another region: server-side encryption, versioning, write-once retention lock, no delete right for the server's credentials |
| Before every upgrade (spec 11 step 2) | before `bench update` / a new image | until the next monthly upgrade succeeded | as above |
| Restore drill (section 5) | quarterly, and before each major upgrade | its result in the operations log | a scratch site, dropped after |

Retention matters for purge: the purge of a cancelled clinic (specs/006) deletes the live data,
but backups keep the clinic's ciphertext and wrapped key until they age out. The purge is complete
only when the last backup taken before it is gone, so retention must stay short and fixed, and
the clinic contract should name it.

## 2. Encryption of backups, and where the keys live

Backups are encrypted twice: on disk (encrypted volume, encrypted bucket) and by Frappe itself.
Turn on **System Settings → Encrypt Backups** (`encrypt_backup`): each file is encrypted with
`gpg` under the passphrase `backup_encryption_key`, and gets `-enc` in its name. Frappe generates
the passphrase in the site config on the first encrypted backup.

| Secret | Lives in | Never in | Lost means |
| --- | --- | --- | --- |
| **Clinic master key** (`CLINIC_MASTER_KEY`, 32 bytes, base64): wraps every clinic's data key | the KMS / secret manager; given to the processes as an environment variable; an escrow copy offline with two named people | `site_config.json` (bench backup copies the site config into every backup set), the backups, the repository, tickets | every encrypted field of every clinic unreadable, in the site and in every backup |
| Backup passphrase (`backup_encryption_key`) | the site config on the server (Frappe reads it there) **and** the secret manager | the off-site bucket, the repository | the encrypted backups can't be opened |
| Clinic data keys | `Clinic Account.wrapped_data_key`, so in the database and its backups | — | useless without the master key (wrapped, bound to the clinic's Company) |
| MariaDB root password | secret manager | backups, repository | a new one is set from the host |

Why the master key never goes into the site config: `bench backup` writes
`<date>-<site>-site_config_backup.json` next to the database dump, so a key there would sit with
the data it protects. The restore drill fails if a backed-up site config holds
`clinic_master_key` (a development bench, whose site config holds a test key, runs it with
`--allow-key-in-config`).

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

On a bench that is **not** the live site (staging, or the live server with a scratch site):

```bash
# a scratch site holding the backup
bench new-site restore-scratch.localhost --db-root-password "$DB_ROOT_PASSWORD" --admin-password "<random>"
# before the data arrives: a copy of the site never runs jobs or sends mail
bench --site restore-scratch.localhost set-config pause_scheduler 1
bench --site restore-scratch.localhost set-config mute_emails 1
bench --site restore-scratch.localhost restore <…>-database-enc.sql.gz \
  --with-public-files <…>-files-enc.tar --with-private-files <…>-private-files-enc.tar \
  --encryption-key "$BACKUP_ENCRYPTION_KEY" --db-root-password "$DB_ROOT_PASSWORD" --force

# the clinic's records as stored (ciphertext stays ciphertext), its file rows and contents
bench --site restore-scratch.localhost execute clinic_network.data.restore.extract \
  --kwargs "{'company': '<Company>', 'name': 'clinic-<date>.zip'}"
```

The extract lands in `sites/restore-scratch.localhost/private/clinic_restores/clinic-<date>.zip`.
It holds everything of the clinic the backup holds (author-only content included: it never
leaves the platform). Treat it like the backup: encrypted disk only, never by mail, deleted at
the end.

A **clinic export** (B1 ZIP, specs/006) can be used instead when the platform made it (its
SHA-256 is recorded on a Clinic Data Export of the clinic): its values are decrypted, and the
restore encrypts them again. Prefer the backup extract: it is complete and keeps the stored
ciphertext.

### 4.2 Dry run on the live site

Copy the source into the live site's inbox `sites/<site>/private/clinic_restores/` (mode 600,
owner frappe), then:

```bash
bench --site <site> execute clinic_network.data.restore.check_now \
  --kwargs "{'company': '<Company>', 'source': 'clinic-<date>.zip'}"
```

(or `POST /api/method/clinic_network.data.restore.request_dry_run` with `company` and `source`,
which queues the same check as a job; the result is on the **Clinic Restore Log**). Read the
report:

| Report key | Meaning |
| --- | --- |
| `records.<DocType>` | `source` rows, `insert` (missing in the site), `skip` (the site still has them for this clinic: kept as they are), `children` |
| `files` | `write`, `reuse` (same content already stored), `remote`, `missing_content`, `unsafe_url` (rows not restored), `without_record`, `collisions` |
| `encrypt` | clinic export only: values that will be encrypted again, per field |
| `ciphertext` | `decrypts` / `undecryptable` with the live clinic key; `kept` (still encrypted in an export) |
| `not_restored`, `unknown`, `dropped_columns` | audit and export rows (never restored), DocTypes the site no longer has, columns it no longer has |
| `missing_links` | links to records that exist nowhere (restored as they are) |
| `refusals` | empty, or the reason codes below |

| Refusal | What to do |
| --- | --- |
| `NotAClinic`, `ClinicStatus` | wrong Company, or the clinic is Archived (decision R5: not restorable) |
| `UnknownSource`, `UnknownExport` | not a backup extract or a platform-made clinic export (or the ZIP was changed) |
| `OtherCompany`, `MixedCompany` | the source isn't (only) this clinic's: wrong extract |
| `Collision`, `ForeignLink`, `OtherClinicUser`, `FileCollision` | the live site gave a name, a path or a portal user of the source to another clinic since the backup. Nothing is restored automatically: a person decides record by record |
| `KeyMismatch` | no stored ciphertext decrypts with the live key: wrong master key in this process, or a backup of another site |
| `Malformed` | the ZIP is damaged: make the extract again |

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
   the master key;
2. decrypts it into a private work folder, creates the scratch site (`restore-drill.localhost`;
   its name must contain `drill`, and it must not exist), pauses its scheduler and mutes its mail,
   marks it a drill site (`restore_drill_site`), and restores the backup and its files there;
3. fingerprints every clinic (row counts and SHA-256 per DocType, and of the stored files);
4. extracts the drill clinic, **wipes** it on the scratch site (`drill_wipe`, refused on any site
   without `restore_drill_site`), dry-runs and restores it;
5. fingerprints every clinic again: each must equal what the backup held, byte for byte; the
   restored one included;
6. drops the scratch site and deletes the work folder (`--keep` keeps them for a person to look
   at).

The drill proves, each quarter: the backup opens (passphrase), the files are in it, the master key
in the KMS decrypts the clinics' data (a wrong key fails the dry run with `KeyMismatch`), and one
clinic can be restored without touching the others. Record the date, the backup used, the clinic,
the output's last lines and who ran it in the operations log.

**Before an upgrade** (spec 11 step 2, "confirm it restores on staging"): run the drill on the
staging bench with `--backup` pointing at the production backup just taken (copied over the
encrypted channel), so staging proves the production backup restores before production is
touched. Delete the copy afterwards (staging holds synthetic data only).

**CI**: the app's test suite runs the same round trip on every push (`test_restore`: extract,
wipe, dry run, restore, fingerprints of four clinics compared). The shell script itself is not in
the CI workflow yet (it needs a second site and the database root password in the job); to add it,
run after the test step on the CI bench:
`DB_ROOT_PASSWORD=root apps/clinic_network/scripts/restore_drill.sh --site <ci site> --company "<a test clinic>" --allow-key-in-config`.
