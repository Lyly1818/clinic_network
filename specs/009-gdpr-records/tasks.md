---
description: "Tasks for GDPR records per clinic (009-gdpr-records)"
---

# Tasks: GDPR Records per Clinic

## Phase 1: Contract

- [x] T001 Contract `contracts/gdpr.md`; spec with decisions D1–D11

## Phase 2: Tests first (must fail)

- [x] T002 `tests/test_gdpr.py`: classification and isolation probes (harness) for the four
      `direct` DocTypes and the platform ones
- [x] T003 Data Subject Request: due date, closing rules, handler, export and disclosure audit,
      reminders
- [x] T004 Erasure: rule kept / over / missing, last-record anchor, withheld DocTypes, admin's own
      permissions, other clinic untouched
- [x] T005 Breach: platform incident across two clinics, idempotence, clinic names refused, platform
      only, locked platform fields, clinic's own 72 hours
- [x] T006 Processing Record at signup from the template, one per clinic, daily repair
- [x] T007 Retention Rule validation; purge notice reminder

## Phase 3: Implementation

- [x] T008 DocTypes (six plus one child table), controllers delegating to `gdpr.py`
- [x] T009 `gdpr.py`: request rules, `request_export`, erasure plan/review/erase
- [x] T010 `gdpr.py`: breach validation, incident validation, `notify_breach`
- [x] T011 `gdpr.py`: template, `ensure_processing_record`, lifecycle listener, daily reminders
- [x] T012 `hooks_parts/gdpr.py`; patch `v2_0.gdpr_processing_records`

## Phase 4: Polish

- [x] T013 Form buttons and deadline headlines (Data Subject Request, Breach Record, Clinic Breach
      Incident)
- [x] T014 Full suite, ruff, import-linter, Semgrep (clinic and Frappe rules)
