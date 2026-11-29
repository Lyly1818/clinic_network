---

description: "Task list for Support Access Grants (Wave 2, batch B3)"
---

# Tasks: Support Access Grants

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/support-access.md](contracts/support-access.md)

**Tests**: Required (constitution V): tenancy and permissions. Written first and run failing.

## Phase 1: Contract

- [X] T001 Spec, plan and contract in `specs/008-support-access/`

## Phase 2: Tests first (must fail)

- [X] T002 `clinic_network/tests/test_support_access.py`: real requests with `Host` headers for no
  grant, pending, approved, expired, revoked, wrong clinic, forged approval (REST save, new insert,
  database edit, other clinic's admin, non-admin staff, approver demoted)
- [X] T003 Same file: System Manager and clinic members refused as grantees; no platform records on
  the clinic address; two live grants give nothing; audit rows per request (and for refused and
  rolled-back requests); Clinic B's auditor sees none of A's rows; lifecycle limits apply

## Phase 3: Implementation

- [X] T004 DocType `Support Access Grant` (platform scope, read-only to platform roles) and
  controller guard (`flags.from_support_access`)
- [X] T005 `support_access.py`: request, approve, deny, revoke, clinic_grants, granted_clinic,
  signature, expiry job, audit hooks
- [X] T006 `hooks_parts/support_access.py`
- [X] T007 `tenancy.py`: guarded calls in `access()` and `_refusal()`

## Phase 4: Checks

- [X] T008 Ruff, import-linter, Semgrep; the new test module and the tenancy, isolation and
  suspension modules on the dev bench; full suite in CI
- [X] T009 PR with spec sections, "Decisions for you", and the `tenancy.py` change flagged for a
  person's security review
