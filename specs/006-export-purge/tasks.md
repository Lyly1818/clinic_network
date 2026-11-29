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
