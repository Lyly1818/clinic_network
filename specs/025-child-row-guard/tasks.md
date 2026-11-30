---

description: "Task list for the child-row ownership guard (mental_health PR 9 review, High 2)"
---

# Tasks: child rows stay with their record

**Input**: [spec.md](spec.md), [plan.md](plan.md)

**Tests**: Required (constitution V): isolation and integrity. Written first and seen failing.

## Phase 1: Tests first (must fail without the guard)

- [X] T001 [US1] `tests/test_child_rows.py`: Clinic A staff saves own draft Nursing Care Plan with a goal row named after Clinic B's row → refused; B's row unchanged
- [X] T002 [US1] Same clinic: A's draft Patient Encounter with a diagnosis row of A's submitted encounter → refused; submitted row unchanged
- [X] T003 [US1] Row moved between two table fields of one document → refused
- [X] T004 [US2] Row stored nowhere (invented, or deleted underneath as Marley's `manage_fee_validity` does) saves as before
- [X] T005 [US1] Through `frappe.client.save` and `frappe.client.insert` (child row with a `name`) → refused
- [X] T006 [US2] Normal save (edit, add, delete rows), submit, update after submit, cancel, amend
- [X] T007 [US2] Duplicate (`frappe.copy_doc` + insert); `in_import` save of the record's own rows
- [X] T008 [US2] Query count: one per table field with existing rows; none on insert
- [X] T009 Run with the guard absent: all 7 refusal tests and the query-count test fail (local bench; the tests-only commit is first on the branch)

## Phase 2: Implementation

- [X] T010 `clinic_network/child_rows.py`: `check_rows`
- [X] T011 `hooks_parts/child_rows.py`: the four `"*"` doc events

## Phase 3: Checks

- [ ] T012 Full app suite on the local bench (`-p lumen-cn-child-row-guard`), ruff, import-linter, Semgrep
- [ ] T013 CI green (app suite and Marley regression)
- [ ] T014 Hand-over note for mental_health (shared notes folder)

## Phase 4: CI finding (Marley regression on 393ca0b)

- [X] T015 The first rule ("must be a stored row of this document") refused Marley's Fee Validity save after its own `frappe.db.delete` of a row (4 Marley tests). Narrowed to "not stored under another parent, parenttype or parentfield"; test for the delete-underneath pattern added
