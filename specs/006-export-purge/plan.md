# Implementation Plan: Per-clinic Export and Purge

**Branch**: `006-export-purge` | **Date**: 2026-11-29 | **Spec**: [spec.md](spec.md)

## Summary

A new internal package `clinic_network/data/` (export, patient export, purge notices, purge) and
its hooks part `hooks_parts/data.py`. Two new DocTypes in their own folders: **Clinic Data
Export** (`direct`) and **Clinic Purge Log** (`platform`). Everything a clinic holds is found
through the scope registry (`scope.scope_of`), so new DocTypes are covered automatically. The
lifecycle decides when (`purge_allowed`, `mark_purged`, Purge notice events); this package only
reacts. Contract: [contracts/export-purge.md](contracts/export-purge.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: two DocTypes; export ZIPs under `sites/<site>/private/clinic_exports/`

**Testing**: `tests/test_export.py` (two-clinic export, encrypted value, patient export, download
permissions, notices) and `tests/test_purge.py` (two throwaway clinics with records, child rows,
files incl. shared content, users, versions, audit rows; purge A, B byte-for-byte; refusal before
`purge_allowed`; resume after a crash). Jobs are called directly; commits are patched out.

**Constraints**: `lifecycle.py`, `suspension.py`, `scope.py`, `classification.py`, `api.py`
unchanged. No raw SQL; bulk deletes and permissionless reads only inside `api.cross_clinic`.

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | `frappe.db.delete` and hooks only; no upstream override |
| II. Isolated by default | Pass | Every selection filters on `company = <clinic>` or on names of that clinic's records; the two-clinic tests prove it |
| III. One public interface | Pass | `api.py` unchanged; clinical apps use the `clinic_export_exclude` / `clinic_patient_export_exclude` hooks naming their own DocTypes |
| IV. Spanning clinics is explicit | Pass | The export job and the purge run inside one `api.cross_clinic(reason)` each; logged |
| V. Test-first | Pass | The export and "purge A, B intact" tests were written before `data/` existed and failed on import |
| VI. Least-invasive extension | Pass | New DocTypes; `doc_events` on Clinic Lifecycle Event |

## Design decisions

- **Registry-driven**: `clinic_doctypes()` = installed, non-virtual, non-child DocTypes whose
  `scope_of` is `direct` and that have a `company` field. Child tables via table fields.
- **Reads as system**: Cancelled clinics' members get `1=0` from the permission hooks, so the job
  reads with the query builder (`data.rows`, no field masking or user permissions) inside
  `cross_clinic`.
- **Deletes without controllers**: ERPNext refuses deleting submitted documents and the audit rows
  refuse `on_trash`; the purge is the processor deleting a whole controller's dataset, so it
  deletes rows directly (as ERPNext's Transaction Deletion Record does), in batches, with the
  children, files and framework references of each batch first.
- **Shared stored files**: Frappe stores identical content once and points several File rows at
  it; the stored file is removed only when no other File row names it by its canonical URL
  (Frappe writes only canonical URLs; one exact-match lookup per batch, not a scan per file). A path
  counts only when it is one file directly in `private/files` or `public/files` (`data/files.py`),
  and a changed `file_url`/`thumbnail_url` is checked on save.
- **D5, decided: kept.** The purge leaves the clinic's Clinic Audit Log and Clinic Audit Seals in
  place (`purge.KEPT`); the chain still verifies; the Clinic Purge Log counts the kept rows.
- **Reused names**: a framework row is deleted with a record only if made during that record's
  life (from its `creation`, until its Deleted Document's `creation`), since Frappe can hand a
  deleted record's name to another clinic's next record.
- **Lost jobs**: `run_export` commits Running with `started_on`; a Queued or Running export older
  than the job timeout plus an hour is Failed and queued again (`check_exports`, daily, and on the
  next request), at most 3 times and only while the clinic may export; Platform Admins are
  alerted when a Cancelled clinic's export fails. No export runs, or survives, for an Archived
  clinic: the job checks before it starts and when it ends, and the purge fails pending ones.
- **Download is GET, request is POST**: `/clinic-export` (suspension) links to the first
  `clinic_export_methods` entry with a GET; the request method writes and is POST.
- **Cancellation export**: queued by the lifecycle listener so a Cancelled clinic (no Desk) finds
  it ready on `/clinic-export`.
- **PDF**: tiny built-in writer (decision D7).

## Files

- `clinic_network/data/__init__.py` — registry walk, listener, daily
- `clinic_network/data/export.py` — export, patient export, download, expiry
- `clinic_network/data/notices.py` — purge notice emails and alerts
- `clinic_network/data/purge.py` — purge job
- `clinic_network/data/pdf.py` — text PDF writer
- `clinic_network/hooks_parts/data.py`
- `clinic_network/clinic_network/doctype/clinic_data_export/`, `.../clinic_purge_log/`
- `clinic_network/tests/test_export.py`, `clinic_network/tests/test_purge.py`
