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
