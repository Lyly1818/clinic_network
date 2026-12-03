---
description: "Task list for review M1 (clinic members and platform roles)"
---

# Tasks: Clinic members hold no platform role; platform actions need platform access

**Input**: [spec.md](spec.md), [plan.md](plan.md)

**Tests**: Required (constitution V): tenancy and permissions. Written first and seen failing.

## Phase 1: Tests first (must fail)

- [X] T001 [US1] `tests/test_platform_roles.py`: Platform Admin / Billing / Support refused to A's staff and portal client
- [X] T002 [US1] A platform-role holder can't get a clinic User Permission, nor be a Patient's portal login
- [X] T003 [US2] A's staff holding Platform Admin (Has Role written directly) still has access class `clinic`; `change_status` for B refused, B unchanged
- [X] T004 [US2] The same member refused `retry`, `release_held`, `resend_activation`, `release`, `set_tls_status`; platform user and Administrator pass

## Phase 2: Implementation

- [X] T005 [US1] `tenancy.PLATFORM_STAFF_ROLES` in `validate_user_roles`, `validate_user_permission`, `validate_patient_portal_user`
- [X] T006 [US2] `tenancy.only_platform`; the six `only_for` calls moved to it

## Phase 3: Checks

- [X] T007 Full clinic_network suite; ruff, import-linter, both Semgrep configs
