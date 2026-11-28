---

description: "Task list for Clinic Isolation Core (Wave 1)"
---

# Tasks: Clinic Isolation Core (Wave 1)

**Input**: Design documents from `specs/001-clinic-isolation-core/`

**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/, quickstart.md

**Tests**: Required. Constitution principle V makes tests-first mandatory for isolation, tenancy,
encryption and audit work: each story's tests are written first and must fail before the
implementation tasks.

**Organization**: Grouped by user story. Paths are relative to the repo root; the Python package
is `clinic_network/`.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: can run in parallel (different files, no dependencies)
- **[Story]**: user story from spec.md (US1–US7)

---

## Phase 1: Setup

**Purpose**: CI and test environment for a multi-clinic suite

- [X] T001 Set a throwaway `clinic_master_key` on the CI test site in `.github/scripts/bench.sh` (research R9)
- [X] T002 [P] Add a CI job that runs Marley's own suite with clinic_network installed (`bench run-tests --app healthcare`) in `.github/workflows/ci.yml` (SC-007, research R11)

---

## Phase 2: Foundational (workflow.md Wave 1 sequential step)

**Purpose**: contracts and shared fixtures every story depends on

**⚠️ CRITICAL**: no user story work starts before this phase is complete

- [X] T003 Write `clinic_network/api.py` with every function of contracts/api.md (bodies may delegate to modules not yet written)
- [X] T004 [P] Create DocType Clinic Account in `clinic_network/clinic_network/doctype/clinic_account/` (data-model.md Clinic Account.company unique and read-only after insert, Clinic Account.status default Trial, Clinic Account.wrapped_data_key hidden/read-only)
- [X] T005 [P] Create DocType Clinic Domain in `clinic_network/clinic_network/doctype/clinic_domain/` (data-model.md Clinic Domain.domain unique, normalised lowercase without scheme or port; Clinic Domain.is_primary at most one per company; Clinic Domain.dns_verified)
- [X] T006 [P] Create DocType Cross Clinic Access Log in `clinic_network/clinic_network/doctype/cross_clinic_access_log/` (data-model.md Cross Clinic Access Log.reason required; append-only)
- [X] T007 [P] Create DocTypes Clinic Audit Log and Clinic Audit Seal in `clinic_network/clinic_network/doctype/clinic_audit_log/` and `clinic_audit_seal/` (data-model.md Clinic Audit Log.action options, Clinic Audit Log.chain_hash read-only; append-only)
- [X] T008 Implement the scope registry (merge `clinic_scope` hooks, resolution order of research R6, conflict detection) in `clinic_network/scope.py`
- [X] T009 Classify ERPNext and Marley DocTypes without `company`, and the Frappe reference carriers, in `clinic_network/classification.py`; declare them through `clinic_network/hooks_parts/scope.py`
- [X] T010 Create the `company` Custom Field for every `direct` DocType lacking one, and the Platform roles, from `after_install`/`after_migrate` in `clinic_network/setup.py` and `clinic_network/hooks_parts/setup.py` (data-model.md Custom Fields; research R8)
- [X] T011 Build the two-clinic fixture (two Companies, Clinic Account and verified Clinic Domain each, staff users with a Company User Permission, practitioner, service unit, patients, a portal client) in `clinic_network/tests/fixtures.py`
- [X] T012 Build the isolation harness (assert a user can/can't reach a record through list, get, link search, report view, print, export, global search, file download, API) in `clinic_network/tests/harness.py`

**Checkpoint**: registry, DocTypes, fixture and harness ready

---

## Phase 3: User Story 1 - Staff only see their own clinic (P1) 🎯 MVP

**Goal**: every access path returns only the user's clinic (FR-013, FR-015, FR-016)

**Independent Test**: `run-tests --module clinic_network.tests.test_isolation`

### Tests for User Story 1 ⚠️ write first, must fail

- [X] T013 [US1] Isolation tests over the fixture: list, get, link search, report view, print, export, global search, file download, child-table queries and the REST API, for each fixture DocType, as Clinic A and Clinic B users, in `clinic_network/tests/test_isolation.py`
- [X] T014 [US1] Structural test: for every `direct` and `via_parent` DocType, a clinic member's permission conditions restrict to their clinic, in `clinic_network/tests/test_isolation.py`
- [X] T015 [US1] Tests that sharing a record with another clinic's user is refused and that unverified Query/Script reports are refused to clinic members, in `clinic_network/tests/test_isolation.py`

### Implementation for User Story 1

- [X] T016 [US1] Implement user clinic membership and access classes (research R2, R3) in `clinic_network/tenancy.py`
- [X] T017 [US1] Implement wildcard `permission_query_conditions` and `has_permission` (direct, via_parent, platform, unclassified) in `clinic_network/scope.py`; register in `clinic_network/hooks_parts/scope.py`
- [X] T018 [US1] Validate DocShare (same clinic only) and force files attached to `direct` records private in `clinic_network/scope.py`
- [X] T019 [US1] Implement the Report mixin and `clinic_safe_reports` check in `clinic_network/reports.py`; register through `clinic_network/hooks_parts/reports.py`

**Checkpoint**: US1 tests green

---

## Phase 4: User Story 2 - Clinic addresses and sign-in (P1)

**Goal**: host → clinic; only members sign in or call the API on a clinic address (FR-001–FR-005)

**Independent Test**: `run-tests --module clinic_network.tests.test_tenancy`

### Tests for User Story 2 ⚠️ write first, must fail

- [X] T020 [US2] Tests for domain resolution (case, port, unverified, unknown, cache refresh), login refusal (other clinic, platform operator on clinic address, non-member) and per-request refusal (session and API key) in `clinic_network/tests/test_tenancy.py`

### Implementation for User Story 2

- [X] T021 [US2] Implement `resolve_clinic` (before_request), `check_login` (on_login), `check_request` (auth_hooks) and the domain cache in `clinic_network/tenancy.py`; register in `clinic_network/hooks_parts/tenancy.py`
- [X] T022 [US2] Clinic Domain controller: normalise `domain`, enforce one primary per company, clear cache on change (data-model.md Clinic Domain.domain, Clinic Domain.is_primary) in `clinic_network/clinic_network/doctype/clinic_domain/clinic_domain.py`

**Checkpoint**: US1 and US2 green

---

## Phase 5: User Story 3 - Records belong to one clinic for life (P1)

**Goal**: stamping, inference, same-clinic links, immutability (FR-010–FR-012)

**Independent Test**: `run-tests --module clinic_network.tests.test_stamping`

### Tests for User Story 3 ⚠️ write first, must fail

- [X] T023 [US3] Tests: company from request/user, inference from linked records, refusal of another clinic's company, refusal of cross-clinic links, refusal of company change, Patient and Healthcare Practitioner require company, in `clinic_network/tests/test_stamping.py`

### Implementation for User Story 3

- [X] T024 [US3] Implement `stamp_company`, link-consistency check and `block_company_change` as wildcard `doc_events` in `clinic_network/scope.py`; register in `clinic_network/hooks_parts/scope.py` (research R7)

**Checkpoint**: all P1 stories green

---

## Phase 6: User Story 4 - Nothing shared by accident (P2)

**Goal**: every installed DocType classified; unclassified blocked (FR-006–FR-009)

**Independent Test**: `run-tests --module clinic_network.tests.test_classification`

- [X] T025 [US4] Classification test (every DocType has one scope; every `direct` has `company`; conflicting declarations fail) and runtime test that an unclassified DocType is unreadable by clinic members, in `clinic_network/tests/test_classification.py`
- [X] T026 [US4] Fix every classification the test reports in `clinic_network/classification.py`

---

## Phase 7: User Story 5 - Per-clinic encryption (P2)

**Goal**: per-clinic data keys, bound ciphertext (FR-017–FR-019)

**Independent Test**: `run-tests --module clinic_network.tests.test_crypto`

- [X] T027 [US5] Tests: round trip, cross-clinic decryption fails, tamper fails, empty/already-encrypted unchanged, missing master key errors, key generated wrapped on Clinic Account insert, in `clinic_network/tests/test_crypto.py`
- [X] T028 [US5] Implement `clinic_network/crypto.py` and generate the data key in the Clinic Account controller (data-model.md Clinic Account.wrapped_data_key)

---

## Phase 8: User Story 6 - Tamper-evident audit (P2)

**Goal**: queued read audit, cross-clinic log, append-only, daily seal (FR-020–FR-023)

**Independent Test**: `run-tests --module clinic_network.tests.test_audit`

- [X] T029 [US6] Tests: log_access writes a row with the record's clinic, Clinic B can't see Clinic A rows, cross_clinic logs reason and function, no role can edit/delete, seal + verify detect an edited, inserted and deleted row, in `clinic_network/tests/test_audit.py`
- [X] T030 [US6] Implement `clinic_network/audit.py` (enqueue, seal_day, verify_chain), append-only controllers, and the daily scheduler entry in `clinic_network/hooks_parts/audit.py` (data-model.md Clinic Audit Log.chain_hash, Clinic Audit Seal.head_hash, Clinic Audit Seal.row_count)

---

## Phase 9: User Story 7 - One interface for clinical modules (P3)

**Goal**: `registered_modules`, `assert_same_clinic`, `cross_clinic` per contracts/api.md (FR-024, FR-025)

**Independent Test**: `run-tests --module clinic_network.tests.test_api`

- [X] T031 [US7] Tests for every function in contracts/api.md not covered above, in `clinic_network/tests/test_api.py`
- [X] T032 [US7] Complete `clinic_network/api.py`

---

## Phase 10: Polish & Cross-Cutting

- [X] T033 Update the upstream-contract test with the facts Wave 1 now relies on (`Report.is_permitted`, `extend_doctype_class`, `auth_hooks` order) in `clinic_network/tests/test_upstream_contract.py`
- [X] T034 [P] ADR-002 for `clinic_network.api` v1 and the access classes in `docs/adr/0002-clinic-network-api-v1.md`
- [X] T035 [P] Update `CLAUDE.md` (new modules, devbench, hooks parts) and `README.md`
- [X] T036 Run quickstart.md validation locally and in CI, including the Marley regression job

---

## Phase 11: Found during implementation

- [X] T037 [US1] Wrap upstream `standard_queries` on clinic DocTypes (Marley's practitioner search used `get_all`) in `clinic_network/search.py` (research R5)
- [X] T038 [US1] Refuse API requests whose arguments name another clinic's record, in the auth hook in `clinic_network/tenancy.py` (research R5)
- [X] T039 [US1] Make files on clinic records private through a `File` mixin instead of a doc_event, in `clinic_network/scope.py`
- [X] T040 [US2] Guard membership: one clinic per user, no System Manager for clinic members, in `clinic_network/tenancy.py` (research R3)

## Phase 12: Independent review and regression findings

Source: `reviews/wave1-independent-review.md` (workflow.md step 7) and the local Marley regression
run (706 tests).

- [X] T041 [US1] Replace unsafe upstream queries wherever reachable: `override_whitelisted_methods` and rewriting a named `query` in the auth hook (`search.py`, finding 1); end-to-end tests call them by name
- [X] T042 [US1] Classify Tag Link, Note, Document Follow, Auto Repeat, Email Account, Letter Head, Print Format as carriers; unstamped carriers hidden from clinic members except platform-owned Print Formats, Letter Heads and unattached Files (shared, read-only; review follow-up 1); User records filtered by membership (finding 2)
- [X] T043 [US1] Check `company` and values inside `filters` in API arguments (finding 3)
- [X] T044 [US2] Validate `Patient.user_id` (finding 4)
- [X] T045 [US6] HMAC chain under a key derived from the master key, chained seals, anchor file written after commit (finding 5)
- [X] T046 [US6] Clinic Auditor role reads its own clinic's trail (finding 6)
- [X] T047 [US1] Files on clinic DocTypes stay private on every save, including uploads made before their record exists (finding 7, follow-up 2)
- [X] T048 [US5] Refuse renaming a clinic's Company and deleting a Clinic Account (finding 8, nit)
- [X] T049 [US3] Company immutable even inside `cross_clinic`; access log queued outside the caller's transaction (finding 9)
- [X] T050 [US1] Fail closed on clinic sites for non-members without superuser roles (finding 10)
- [X] T051 [US3] Backfill `company` on existing records on install and migrate (finding 11)
- [X] T052 [US1] Replace Marley's `get_leave_from` (SQL injection) with a parameterised, permission-checked version
- [X] T053 Scope isolation rules to clinic records and clinic sites: a clinic is a Company with a Clinic Account (regression run)
- [ ] T054 Probe export (`reportview.export_query`) and global search in the harness (finding 12, partly done: upstream endpoints and private file download are covered end to end)
- [ ] T055 Send the `get_leave_from` fix upstream to Marley (needs a person: outward-facing)

## Dependencies & Execution Order

- Phase 1 → Phase 2 → stories. US1 needs T016 (membership), which US2 also uses; US3 uses the
  registry (T008–T010). US4 refines T009. US5 and US6 depend only on Phase 2. US7 last.
- Within each story, tests first (they must fail), then implementation.

## Parallel Example

```text
T004, T005, T006, T007  # four DocTypes, separate folders
T027 with T029          # crypto and audit tests, separate files
```

## Implementation Strategy

MVP = Phases 1–5 (all P1 stories: isolation, addresses, stamping). Then US4–US7 and polish, each
validated by its own test module, all landing in one Wave 1 pull request.
