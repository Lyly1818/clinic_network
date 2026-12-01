# Implementation Plan: Per-clinic Restore and Backup Drill

**Branch**: `010-restore` | **Date**: 2026-12-01 | **Spec**: [spec.md](spec.md)

## Summary

A module `clinic_network/data/restore.py` beside B1's export and purge, its hooks part
`hooks_parts/restore.py`, one new DocType **Clinic Restore Log** (`platform`), a runbook
`docs/operations/backup-restore.md` and a drill script `scripts/restore_drill.sh`. Sources use
B1's ZIP format 1; a site backup becomes one on a scratch site (`restore.extract`). Contract:
[contracts/restore.md](contracts/restore.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: one DocType; sources in `sites/<site>/private/clinic_restores/` (staging in its
`.staging/<log>/`)

**Testing**: `tests/test_restore.py`: two throwaway clinics (RX restored, RY bystander) plus the
shared A and B; fingerprints of the four compared around every restore and every refusal. Jobs are
called directly; commits are savepoints, as in the purge tests; the stored files of the clinics are
put back after each test (disk isn't rolled back).

**Constraints**: `lifecycle.py`, `api.py`, `tenancy.py`, `scope.py`, B1's modules and other hooks
parts unchanged (called, not edited). No raw SQL; inserts with `frappe.db.bulk_insert` (query
builder) inside `api.cross_clinic`.

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | Frappe's own `bench backup` / `restore`; query builder inserts |
| II. Isolated by default | Pass | Every name, child name, link, portal user and file path is checked against the live site before anything is written; tests compare four clinics byte for byte |
| III. One public interface | Pass | `api.py` unchanged; new hook `clinic_encrypted_fields` names the app's own DocTypes (decision R4, for a person) |
| IV. Spanning clinics is explicit | Pass | Dry run, restore, extract, fingerprint and wipe each run in `api.cross_clinic(reason)` |
| V. Test-first | Pass | `test_restore.py` committed first, failing on import (f9b663d) |
| VI. Least-invasive extension | Pass | New DocType and module; no override |

## Design

- **Check, then apply, from the same code**: `_check(company, source, sha)` builds the report and a
  `_Plan` (names to insert per DocType, files to write, series to raise). The dry run stores the
  report; the restore builds it again and requires it to be identical, then `_Plan.apply` reads
  the source again one DocType at a time and inserts.
- **Names**: one `name in (...)` query per 500 names per DocType and per child DocType; a live
  match only through the collation (case, trailing spaces) counts as a collision.
- **Links**: Link, Dynamic Link and `File.attached_to_*` of parents and child rows, to clinic
  DocTypes outside the source: one query per target DocType per 500 names.
- **Encryption**: `api.encrypt` / `api.decrypt` only (`crypto` private functions untouched).
- **Files**: `data.files.stored_path` / `usage` / `content_hash` (B1's checks); staged before the
  commit, linked into place exclusively after it.
- **Jobs**: queue `long`, 6 h timeout, lost after 7 h (`daily`), one restore per clinic (Clinic
  Account row lock).
- **Drill**: `fingerprint` (SHA-256 per DocType of rows with children, and of stored contents),
  `drill_wipe` (scratch site only), and the shell script around `bench backup`, `new-site`,
  `restore`, `execute`, `drop-site`.

## Files

- `clinic_network/data/restore.py`
- `clinic_network/hooks_parts/restore.py`
- `clinic_network/clinic_network/doctype/clinic_restore_log/`
- `clinic_network/tests/test_restore.py`
- `docs/operations/backup-restore.md`
- `scripts/restore_drill.sh`
- `specs/010-restore/`
