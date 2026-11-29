---

description: "Task list for Clinic Account Lifecycle (Wave 2, sequential step)"
---

# Tasks: Clinic Account Lifecycle

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md),
[contracts/lifecycle.md](contracts/lifecycle.md)

**Tests**: Required (constitution V): the lifecycle decides what a clinic may do with its records,
so the guard, permission, transition, capability and scheduler tests are written first and must
fail before the implementation.

## Format: `[ID] [P?] [Story] Description`

---

## Phase 1: Contract

- [X] T001 Write the contract for the parallel tasks in `specs/002-clinic-account-lifecycle/contracts/lifecycle.md`
- [X] T002 [P] Propose ADR-003 (lifecycle in `clinic_network.api`) in `docs/adr/0003-lifecycle-in-the-public-api.md`; don't change `api.py`

## Phase 2: Tests first (must fail)

- [X] T003 [US1] Transition table: every (from, to) pair, allowed ones record one event, others raise and record none; same-status no-op; reason and source required, in `clinic_network/tests/test_lifecycle.py`
- [X] T004 [US1] Guard: direct edits of status and dates refused for Administrator, through `save()` and `frappe.client.set_value`; new accounts only in Trial or Active
- [X] T005 [US1] `change_status`: refused for clinic staff and Platform Billing, allowed for Platform Admin
- [X] T006 [US1] Dates per state set on entry, cleared on exit; settings drive trial and grace lengths
- [X] T007 [US2] Daily job: trial end, grace end, optional auto-cancel (off by default), notices 90/30/7 once each, late notice postpones purge, archive at purge due, idempotent, one failing account doesn't stop the others
- [X] T008 [US2] Phase 2 path: payment failed → Past due → grace ends → Suspended, export still allowed (SC-002)
- [X] T009 [US3] Capability matrix 6 × 6 against spec 3.6; non-clinic unrestricted; unknown capability raises
- [X] T010 [US3] Listener through `doc_events` sees the new status; a raising listener rolls the transition back
- [X] T011 [US3] `purge_allowed` / `mark_purged` only for Archived past purge due

## Phase 3: Implementation

- [X] T012 Add the lifecycle fields to Clinic Account; status read-only; guard in the controller `validate`; after-insert creation event
- [X] T013 [P] Create DocType Clinic Lifecycle Event (append-only, platform)
- [X] T014 [P] Create single Clinic Lifecycle Settings (platform) with validation
- [X] T015 Implement `clinic_network/lifecycle.py` per the contract
- [X] T016 Declare scope, append-only `doc_events` and the daily job in `clinic_network/hooks_parts/lifecycle.py`
- [X] T017 "Change Status" button on the Clinic Account form (`clinic_account.js`)
- [X] T018 Patch `clinic_network/patches/v2_0/clinic_account_lifecycle_dates.py` and its line in `patches.txt`

## Phase 4: Checks

- [X] T019 Full suite, ruff, ruff format, import-linter, Semgrep (local bench or CI)
- [X] T020 Self-check the diff against spec.md and the constitution; PR with "Decisions for you"

## Phase 5: Review fixes (independent review of PR #2)

- [X] T021 Daily job re-checks status and date under the row lock (`expected_from`); race tests
- [X] T022 `purge_allowed` requires the aged 7-day notice; Archived accounts get notices; tests
- [X] T023 Commit per account in the daily job; savepoint-rollback fallback; unique savepoint names; tests
- [X] T024 Semgrep rule `clinic-lifecycle-fields-outside-lifecycle` with rule tests
- [X] T025 `lifecycle.deadlines()`; event inserts only from the lifecycle, server-set timestamp; tests

## Phase 6: Re-review fixes

- [X] T026 `ClinicAccount.db_set` refuses lifecycle fields; Semgrep rule covers flags, non-literal and keyword fields, `bulk_update`; rule tests; known limits documented
- [X] T027 `expected_from` validated against `STATUSES`; no fresh notice cycle without `cancelled_on`
- [X] T028 Patch: Archived and not purged → Cancelled with a fresh export window (D10); tests
- [X] T029 Contract: `deadlines()` wrappers take the company from `api.current_clinic()`; `daily()` is scheduler-only

## Phase 7: Independent review fixes (after merge, branch `002-lifecycle-review-fixes`)

- [X] T030 Tests first: a rolled-back transition (and a failed daily-job account) drops its after-commit work and realtime messages; work queued before it is kept
- [X] T031 `clinic_network.transaction.atomic()`: savepoint that restores `before_commit`, `after_commit` and the realtime log on rollback; `_atomic` and `_isolated` use it
- [X] T032 Patch: `Backfill` events for unchanged statuses (D11); purged Archived accounts get only `status_since`; Suspended accounts get their Past due dates; tests
- [X] T033 Tests that couldn't fail: second-connection concurrency test, exact commits per account, Error Log filtered to the account and the run
- [X] T034 `change_status(..., expected_from)` raises `StaleStatus` for a stale form; the form sends its status; test
- [X] T035 Semgrep rule: `setattr` / `setdefault` / new `flags` dicts, Clinic Lifecycle Event inserts, `db_insert()`; rule tests; known limits updated
- [X] T036 ADR-003: proposed `clinic_can()` / `clinic_status()` take no `company`; spec Q3 (sealing events) for a person

## Phase 8: Review of PR #7

- [X] T037 Tests first: webhooks, before_commit, rollback watchers, nesting, `Exception` only, the lost-savepoint path (in and outside a doc event, failing full rollback, failing release) in `clinic_network/tests/test_transaction.py`; daily job and `TransactionLost`
- [X] T038 `transaction.atomic()` on Frappe's own discard logic (`truncate`/`cut`, webhook queue, rollback watchers); `TransactionLost` with manual queue resets when `rollback()` can't run; `_isolated` re-raises it unless rolled back
- [X] T039 Semgrep rule flags `db_update()`; rule test
- [X] T040 Patch `clinic_account_lifecycle_dates_corrections` for sites that ran the first patch; tests
- [X] T041 ADR-003: the background-work gap, with options (no decision)
