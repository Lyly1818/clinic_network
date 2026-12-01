---
description: "Task list for Per-clinic Export and Purge (Wave 2, batch B1)"
---

# Tasks: Per-clinic Export and Purge

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/export-purge.md](contracts/export-purge.md)

**Tests**: Required (constitution V): isolation and deletion. Written first; they failed before
`clinic_network/data/` existed.

## Phase 1: Contract

- [X] T001 Contract `contracts/export-purge.md` (what a clinic's data is, export, notices, purge, early purge design)

## Phase 2: Tests first (must fail)

- [X] T002 [US1] Two-clinic export: every `direct` record of A (by DocType and name) and its files are in the ZIP; nothing of B; encrypted value decrypted; JSON and CSV per DocType; registry-driven
- [X] T003 [US1] Download: A's admin and primary contact on A's address; refused for A's staff, A's patient, B's admin, platform user, another address; audit rows for request and download; `/clinic-export` links to `download`
- [X] T004 [US1] Cancellation queues a clinic export kept until purge; expiry of old exports
- [X] T005 [US2] `export_patient`: only that patient's records and carriers, summary PDF, excluded DocTypes, another clinic's patient refused
- [X] T006 [US3] Purge notices: recipients, once per event, after commit only, no clinical content
- [X] T007 [US4] Purge refused unless `purge_allowed` (Cancelled; Archived too early)
- [X] T008 [US4] Purge A: nothing of A remains (records, child rows, files, versions, users, key); B byte-for-byte; shared stored file kept; Purged event; Clinic Purge Log
- [X] T009 [US4] Resume: a purge stopped after its first batch finishes on the next run

## Phase 3: Implementation

- [X] T010 DocTypes Clinic Data Export and Clinic Purge Log; hooks part `data`
- [X] T011 `data/__init__.py` registry walk, listener, daily
- [X] T012 `data/export.py` (+ `pdf.py`)
- [X] T013 `data/notices.py`
- [X] T014 `data/purge.py`

## Phase 4: Polish

- [X] T015 Ruff, import-linter, Semgrep (architecture and Frappe rules)
- [X] T016 Full app suite in CI; PR with spec sections and "Decisions for you"

## Phase 6: Addresses at purge (review N4-S3 of PR 19; decision D10)

- [X] T028 Test first (fails before T029): an Archived clinic with a platform subdomain, a claimed domain that still verifies, one that lapsed, a pending claim, an earlier mail hold and a domain created by hand (no claim); after the purge none of its hosts resolves, its claims are gone, the holds are kept or made, every other clinic's domains, claims and holds are unchanged; a purge killed while committing the step finishes on the next run
- [X] T029 `data/purge.py` `_addresses` (contract, Purge step 7): claims through their controller, own domains deleted, platform names kept unverified, holds kept, host map dropped
- [X] T030 Contract (table, "Never touched", Purge order), spec US4 scenario 6 and decision D10; the provisioning contract points here
- [X] T031 D10 decided 2026-12-01 as proposed. Test first, then `domains.verify_claim`: a Pending claim of an Archived clinic never verifies (no lookup; it expires)
- [X] T032 Test first, then `domains.validate_clinic_domain`: no Clinic Domain of an Archived clinic is created verified or becomes verified, for a Platform Admin either; an unverified one is accepted (the kept platform address, a move of the platform domain)
- [X] T033 Test first, then `domains.hold_unless_verifying(domain, company)`; `hold_on_removal` and the purge's address step use it
- [X] T034 Decision D11 (confirmed by a person on 2026-12-01, when PR 41 was merged): test first, then the purge clears the `request_ip` of the clinic's Clinic Signup and keeps the rest of the row; contract table and Purge step 8, spec US4 scenario 7
- [X] T035 Review of PR 41: test first, then `domains.validate_clinic_domain` refuses any new Clinic Domain of an Archived clinic that is not under the platform domain, unverified ones included (after the purge the row would keep its domain from every other clinic); the provisioning contract names the writes that get past the check

## Phase 5: Review fixes (PR 15, two independent reviews)

- [X] T017 Tests first: planted `..` and `//` paths (purge and export), File update check, global search and `__Auth` rows, reused record name, users' own rows, crash inside a record batch with a real rollback, lost export jobs, carriers of withheld records, unstamped attached files exported, CSV formulas, export delete removes its ZIP, audit log kept (D5)
- [X] T018 `data/files.py`: one file directly in the files folder, compared by resolved path; File validate hook
- [X] T019 Purge: `__global_search`/`__Auth`, creation window on references, Webhook Request Log, users' own rows, Custom Sidebar and Dock, audit log and seals kept, error class only in Error Log
- [X] T020 Export: lock and commit Running, lost jobs failed and requeued, platform alert, exclusion before carriers, unstamped attached files, temp files beside the export, CSV formula guard, `on_trash`
- [X] T027 Follow-ups of PR 24 and PR 25: the purge test also checks that the primary contact's session is gone (PR 28 moved the step to `sessions.end_sessions`); the sweep skips a ZIP or folder removed during its scan; the File guard refuses a hash change made with a private/public move and doesn't treat a symlink in the files folder as the row's own
- [X] T026 Re-review (89ab4c1), after PR 15 merged: the sweep's age check in epoch seconds (S1); a file removed during the sweep's scan is skipped (S2). U1 and S3 are in the File guard (specs/013, its own PR), which also replaces this card's File hook
- [X] T025 Re-review (9c42892): the sweep is its own daily step, touches only entries older than the stale limit, re-reads each ZIP's row locked, and skips non-clinic folder names (T1); a client's thumbnail_url is dropped on insert and refused on update, remote too, and a file_url can't change from or to a local URL (T2)
- [X] T024 Re-review (ddd5150): file usage keeps only exact (binary) URL matches, so case or accent variants are other files (Q1); every client change to a local file_url refused, a new row's local thumbnail dropped (Q2, S1); daily sweep of orphaned export ZIPs and purged clinics' folders (S2); the purge's pending-export step covered by the purge test (S3)
- [X] T023 Re-check (346d422, parent session): no `thumbnail_url` through a save and a changed `file_url` keeps its name (upstream deletes both by name when a File goes), checked in `before_validate`; control characters never local; a P user's attached Files go through the purge's file check; Custom Sidebar and Dock copies found by name
- [X] T022 Re-review (346d422): one exact-URL lookup per batch of files instead of a scan per file (N1); exports only while the clinic may export, checked again when the ZIP is done, pending exports failed when the purge starts (N2); child-table links to withheld records (S1); thumbnail_url checked on insert, refused value cleared before upstream's rollback deletes it (S2); notice wording (S3); retries capped at 3 with one alert (S4); leftovers of killed jobs removed (S5); a name matched only by collation kept (S6); daily steps in `transaction.atomic` (S7)
- [X] T021 Third review (b1b0c0c): users committed every 100 (R4), `clinic_export_exclude` for both exports (R6), notice link on the platform subdomain only (R7), primary contact must belong to the clinic (S12), expiry per row (S7)
