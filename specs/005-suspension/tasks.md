---

description: "Task list for Suspension and Banners (Wave 2, batch A3)"
---

# Tasks: Suspension and Banners

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/suspension.md](contracts/suspension.md)

**Tests**: Required (constitution V): this is permissions work. The harness and probes were written
first and failed before the hooks part existed.

## Phase 1: Contract

- [X] T001 Contract in `specs/005-suspension/contracts/suspension.md` (who is restricted, paths per capability, hooks for other apps, banners, known limits)
- [X] T002 [P] ADR-003 amendment: enforcement needs no `api` change; `clinic_can()` stays proposed for UI

## Phase 2: Tests first (must fail)

- [X] T003 Harness `clinic_network/tests/suspension_harness.py`: Clinic S, `put_in(company, status)` through real transitions, spec 3.6 matrix copied
- [X] T004 [US1] Reads (list/get/api get/link search/report view/print) per status; permission hooks deny when `read` is off
- [X] T005 [US1] Writes per status: insert, save, API set_value, delete and rename (also with `ignore_permissions`), submit, cancel, file upload, comment, Data Import, bulk edit
- [X] T006 [US1] `create_appointments`: Patient Appointment by staff, portal client and guest; `clinic_modules` appointment DocTypes
- [X] T007 [US1] `sign_started_notes` through a `clinic_write_capability` classifier; never for an insert; a classifier can't return a read capability
- [X] T008 [US2] Sign-in end to end per status: password, API key, OAuth bearer; an existing session refused once Archived
- [X] T009 [US2] Cancelled: only the export download, `/desk` redirects to `/clinic-export`, report export refused
- [X] T010 [US3] Banners per status for staff, neutral notice for patients and guests, nothing for other clinics and platform users; no company argument
- [X] T011 [US4] Administrator, other clinics and platform users unaffected; Wave 1 refusals still hold; hooks registered
- [X] T012 Structural: every whitelisted Marley function and document method that writes with `db.set_value` / `db_set` / `db.delete` is gated or reviewed; gated names still exist

## Phase 3: Implementation

- [X] T013 `clinic_network/suspension.py` and `clinic_network/hooks_parts/suspension.py`
- [X] T014 `/clinic-export` page, Desk banner and portal notice assets

## Phase 4: Checks

- [X] T015 Full app suite, ruff, import-linter, Semgrep (ours and Frappe's) locally
- [ ] T016 CI green on the PR, Marley regression included
