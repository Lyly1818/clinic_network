# Implementation Plan: Clinic Account Lifecycle

**Branch**: `002-clinic-account-lifecycle` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

## Summary

One internal module, `clinic_network/lifecycle.py`, owns the Clinic Account status: the
transition table, the dates each state needs, the capability matrix of spec 3.6, the daily job,
and an append-only Clinic Lifecycle Event per change that other features hook with `doc_events`.
The Clinic Account controller refuses any other change to lifecycle fields. Settings live in a
single, Clinic Lifecycle Settings, of its own (not a shared "Clinic Network Settings", which six
parallel tasks would all edit). Contract: [contracts/lifecycle.md](contracts/lifecycle.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: MariaDB 11.8; two new DocTypes, twelve fields on Clinic Account

**Testing**: `bench run-tests --app clinic_network` (`IntegrationTestCase`), ruff, import-linter,
Semgrep; CI is the source of truth

**Constraints**: `clinic_network.api` unchanged; no edits to other features' hooks parts; no
mention of clinical apps

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | New DocTypes and hooks only |
| II. Isolated by default | Pass | Both new DocTypes declared `platform` (in `hooks_parts/lifecycle.py`); no clinic data in them |
| III. One public interface | Pass | `api.py` unchanged; ADR-003 proposes the addition for a person to decide |
| IV. Spanning clinics is explicit | Pass | No raw SQL; `ignore_permissions` only on platform-owned rows the lifecycle itself writes (Clinic Account, Clinic Lifecycle Event), each with a reviewed `nosemgrep` and reason |
| V. Test-first | Pass | Transition, guard, permission, capability and scheduler tests written first |
| VI. Least-invasive extension | Pass | `doc_events` on our own DocType as the extension point; no custom hook mechanism |

## Design decisions

- **Extension point = `doc_events` on Clinic Lifecycle Event** rather than a new
  `clinic_lifecycle_hooks` hook: Frappe already merges `doc_events` across apps and hooks parts,
  listeners get the event row (which is also the audit record), and nothing new needs testing.
- **Listeners run in the transition's transaction.** A failing listener rolls the transition
  back; the daily job wraps each account in a savepoint and logs failures. Slow work goes in
  `enqueue_after_commit`.
- **Row lock** (`get_doc(..., for_update=True)`) on every transition, so a payment webhook and the
  daily job can't both act on a stale status.
- **Classification in our own hooks part** (`clinic_scope = {"platform": [...]}` in
  `hooks_parts/lifecycle.py`) rather than in `classification.py`, which every Wave 2 task would
  otherwise edit.
- **Guard in the Clinic Account controller** (`validate` → `lifecycle.guard`): it runs for every
  save path (form, REST, import, code). The lifecycle sets `doc.flags.lifecycle_change` before its
  own save.
- **Status form**: `status` becomes read-only; a "Change Status" button (Platform Admin) calls the
  whitelisted `change_status` with the allowed next statuses and a reason.

## Project Structure

```text
clinic_network/
├── lifecycle.py                                   # new: the module of contracts/lifecycle.md
├── hooks_parts/lifecycle.py                       # new: scope, doc_events, scheduler
├── clinic_network/doctype/
│   ├── clinic_account/                            # fields + guard + form button
│   ├── clinic_lifecycle_event/                    # new
│   └── clinic_lifecycle_settings/                 # new
├── patches/v2_0/clinic_account_lifecycle_dates.py # new
├── patches.txt                                    # one line
└── tests/test_lifecycle.py                        # new
docs/adr/0003-lifecycle-in-the-public-api.md       # proposed, for a person
specs/002-clinic-account-lifecycle/                # this folder
```

## Complexity Tracking

None.
