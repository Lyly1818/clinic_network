---

description: "Task list for the Directory (Wave 2, batch B2)"
---

# Tasks: Directory (optional public page)

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/directory.md](contracts/directory.md)

**Tests**: Required (constitution V): the page is a Guest read of clinic data. The leak and
lifecycle tests were written first and failed before `directory.py` existed.

## Phase 1: Contract

- [X] T001 Contract `specs/007-directory/contracts/directory.md`: DocTypes, allow-list, output keys, host rule, cache

## Phase 2: Tests first (must fail)

- [X] T002 [US3] Leak test: markers in every other Healthcare Practitioner and Company column, page rendered as Guest, none appears; exact output keys
- [X] T003 [US2] Lifecycle: Clinic S through all six statuses; listed exactly in Trial and Active; absent right after suspension
- [X] T004 [US1] Opt-in: unlisted clinic, unlisted provider, disabled practitioner absent; another clinic's practitioner refused; duplicate refused; non-https link refused
- [X] T005 [US1] Isolation: Clinic A's admin refused Clinic B's listing on every harness path; can edit their own
- [X] T006 [US3] Guest REST: list/get of the directory DocTypes, Healthcare Practitioner and Company return nothing; `<script>` escaped; no patient name
- [X] T007 [US4] Host: 200 on the platform host, 404 on a clinic's domain (real requests)

## Phase 3: Implementation

- [X] T008 DocTypes Clinic Directory Listing / Clinic Directory Provider (module Clinic Network) and controller validation
- [X] T009 `hooks_parts/directory.py`: `clinic_scope`, cache-drop `doc_events`
- [X] T010 `directory.py`: allow-listed build in `api.cross_clinic`, cache, live lifecycle filter, search filter
- [X] T011 `templates/pages/directory.py` + `.html`: platform host only, escaped output (moved from
  `www/` after review: the website search index copied `www/` pages)

## Phase 4: Polish

- [X] T013 Review fixes: `TestNotInSearchIndex` (failed with the page in `www/`), build's company
  guard, Clinic Admin cross-clinic practitioner, provider name in the Guest REST check; merged main
- [X] T012 Ruff, import-linter, Semgrep; classification test; full suite in CI

## Phase 5: Practitioner consent and review fixes (2026-11-29)

- [X] T014 [US5] Tests: no consent, not listed; consent, listed and recorded; withdrawal on a warm
  cache gone at once; withdrawal while Suspended; the admin can't consent; a platform System
  Manager and Administrator can't consent or turn `listed` on; nobody edits a consent; no linked
  user, a moved link, a user staff of two clinics; fresh consent after a name or specialty change;
  the consent page
- [X] T015 Clinic Directory Consent DocType, `give_consent` / `withdraw_consent` / `proposal_for`,
  consent page, build checks (FR-008 to FR-010)
- [X] T016 `listed` on: the clinic's own Clinic Admin only (FR-002)
- [X] T017 Cache: generation counter bumped after commit, rebuild lock, tests for the race (fails
  without the generation check), the lock and the Cross Clinic Access Log row of a Guest rebuild
- [X] T018 Page on the configured `platform_domain` only; specialty copied from the department
  into the row; optional provider public name; FR-007 matches the code
- [X] T019 Review of #18: consent notice (admin account, or linked in the last 30 days) to the
  practitioner's own address and the other admins, recorded on the consent (FR-011); fresh snapshot
  before a rebuild (test with a second connection, fails without it); Clinic Admin reads the
  clinic's consents (test)
- [X] T020 Re-check of #18: the notice also goes to the previously linked account's own address;
  no rollback while commit callbacks are queued (tests)
- [X] T021 Merge of main with support access (#13): a support account under a grant can't give or
  withdraw a consent, even when a practitioner record is linked to it (real requests; tests)
- [X] T022 `withdraw_consent` opens its logged cross_clinic block only for a caller with a Given consent (test)
