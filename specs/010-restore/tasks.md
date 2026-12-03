---
description: "Task list for Per-clinic Restore and Backup Drill (Wave 2, card C2)"
---

# Tasks: Per-clinic Restore and Backup Drill

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/restore.md](contracts/restore.md)

**Tests**: Required (constitution V): isolation and deletion paths. Written first; they failed
before `clinic_network/data/restore.py` existed (commit f9b663d).

## Phase 1: Contract

- [X] T001 Contract `contracts/restore.md`: sources, what is restored, refusals, dry run then restore, logging, drill helpers, hooks part

## Phase 2: Tests first (must fail)

- [X] T002 [US1] Backup extract round trip: extract RX, wipe it, dry run, restore; RX, RY, A and B fingerprints as before; encrypted value decrypts; files back
- [X] T003 [US1] Only missing records inserted; a record changed since the backup kept as it is
- [X] T004 [US1] Naming series counter raised past restored names
- [X] T005 [US1] A failure rolls back everything (rows, staged files)
- [X] T006 [US1] Files staged by a job that died after its commit put in place by `daily`
- [X] T007 [US1] B1 clinic export: lost records restored, values encrypted again (detected field, declared field); an export changed after it was made refused
- [X] T008 [US2] Refusals: another clinic's source, mixed company, record and child-row name collisions, foreign link, another clinic's portal user, file path collision, malformed, unknown source, Archived clinic, not a clinic, key mismatch; four clinics unchanged in each
- [X] T009 [US3] Who: clinic admin, staff, patient refused; Platform Admin allowed; source names never paths
- [X] T010 [US3] Restore needs a passed dry run under 24 h, not queued twice; site or source changed since the dry run refused
- [X] T011 [US3] Log holds no names or values; Clinic Audit Log row; log can't be deleted; drill wipe refused off a drill site

## Phase 3: Implementation

- [X] T012 DocType Clinic Restore Log (platform); hooks part `restore`
- [X] T013 `data/restore.py`: inbox, requests, jobs, check, plan and apply, staging, extract, fingerprint, drill wipe, daily

## Phase 4: Operations

- [X] T014 Runbook `docs/operations/backup-restore.md`: schedule, encryption, keys, full restore, one-clinic restore, report, drill, CI
- [X] T015 `scripts/restore_drill.sh`; run on the dev bench against a scratch site
- [ ] T016 Add the drill to the CI workflow (`.github/`, outside this card: decision R18)

## Phase 5: Polish

- [X] T017 Ruff, import-linter, Semgrep (architecture and Frappe rules), hooks-parts test
- [X] T018 Full app suite on the dev bench

## Phase 6: Wave 2 isolation review (reviews/wave2-isolation-review.md)

- [X] T019 H3, restore half: test first (`TestWave2IsolationReview` in `tests/test_restore.py`; failed before the fix): a source holding `/private/files/scan-<x>.txt` while another clinic stores `Scan-<x>.txt` or `scan-<x>.txt ` is refused (`FileCollision`) and writes nothing; without the variant the same source writes the file
- [X] T020 H3: `restore._Plan._files` asks the database which rows name the path under any spelling (`files.usage_alike`); `files.usage` stays exact (the purge and the drill wipe delete a stored file only when no row names it exactly). Contract updated (spec 3.4, 3.5, 11)
- [ ] T021 M8 and L4 of the same review (not in this change)

## Phase 7: PR #51 review (reviews/pr51-restore-file-case-review-5b94c8e.md)

- [X] T022 M1: an identical file already at the path is reused only when no other clinic's row names it under another spelling (`_Plan._foreign_alike`, `usage_alike` reports `spelled_otherwise`); test first, with a control that a plain identical file is still reused
- [X] T023 L1: a variant stored after the dry run is refused at restore (`ChangedSinceDryRun`), nothing written. L2: an accented variant (`scán`) is refused. L3: CI ran the case test (Linux disk); L4 and the nits: contract and `data/files.py` docstring
