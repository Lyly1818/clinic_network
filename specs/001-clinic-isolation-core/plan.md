# Implementation Plan: Clinic Isolation Core (Wave 1)

**Branch**: `001-clinic-isolation-core` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/001-clinic-isolation-core/spec.md`

## Summary

Make one shared Frappe/ERPNext/Marley site safe for many clinics. Each request's host resolves to a
clinic; every authenticated request and login is checked against the user's clinic membership; a
scope registry classifies every installed DocType; two wildcard permission hooks filter clinic data
by Company; insert/validate hooks stamp `company`, keep links and shares within one clinic and make
the stamp immutable; a Report mixin hides unverified SQL reports from clinic members; per-clinic
AES-GCM keys back `api.encrypt`/`decrypt`; an append-only audit log with a daily hash-chain seal
records reads and cross-clinic operations. Everything reaches other apps through
`clinic_network.api`. Approach and evidence: [research.md](research.md).

## Technical Context

**Language/Version**: Python 3.14 (Frappe v16 requirement)

**Primary Dependencies**: Frappe v16.61.0, ERPNext v16.61.0, Marley Health v16.9.0;
`cryptography` (already a Frappe dependency)

**Storage**: MariaDB 11.8 (one site database for all clinics); Redis for cache and job queue

**Testing**: `bench run-tests` (`frappe.tests.IntegrationTestCase`, plain `unittest` for pure code);
ruff, import-linter, Semgrep in CI

**Target Platform**: Linux server (bench or Docker), browsers for Desk

**Project Type**: Frappe app (web application plugin)

**Performance Goals**: permission conditions add one indexed `company = %s` predicate per query;
membership lookups cached per request; audit writes off the request path (SC-008)

**Constraints**: upstream untouched (constitution I); fail closed for unclassified data (II)

**Scale/Scope**: ~1,000 installed DocTypes to classify; tens to hundreds of clinics on one site

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | Hooks, Custom Fields and one class mixin only; no upstream file edited |
| II. Isolated by default | Pass | Registry with fail-closed unclassified handling; wildcard hooks; classification test |
| III. One public interface | Pass | `clinic_network.api` per [contracts/api.md](contracts/api.md); no mention of clinical apps |
| IV. Spanning clinics is explicit and logged | Pass | `api.cross_clinic` logs every use; Semgrep rule unchanged; each `nosemgrep` carries a reason |
| V. Test-first for isolation and security | Pass | Tasks put the isolation, tenancy, crypto and audit tests before implementation |
| VI. Least-invasive extension | Pass with notes | See Complexity Tracking |

Post-design re-check: still passes; the two notes below are the only deviations from the
preferred order.

## Project Structure

### Documentation (this feature)

```text
specs/001-clinic-isolation-core/
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   ├── api.md
│   └── hooks.md
├── checklists/requirements.md
└── tasks.md            # /speckit-tasks
```

### Source Code (repository root)

```text
clinic_network/                      # Python package
├── api.py                           # public interface (contracts/api.md)
├── scope.py                         # registry, stamping, link/share checks, permission hooks
├── classification.py                # explicit clinic_scope lists for ERPNext/Marley/Frappe carriers
├── tenancy.py                       # domain resolution, membership, login/request checks
├── crypto.py                        # per-clinic keys
├── audit.py                         # log queue, seal, integrity check
├── reports.py                       # Report mixin and safe-report check
├── search.py                        # clinic filter around upstream search queries
├── setup.py                         # custom fields, roles (after_install / after_migrate)
├── hooks_parts/
│   ├── tenancy.py  scope.py  audit.py  reports.py  setup.py
├── clinic_network/doctype/
│   ├── clinic_account/  clinic_domain/  clinic_audit_log/
│   ├── clinic_audit_seal/  cross_clinic_access_log/
└── tests/
    ├── fixtures.py                  # two-clinic fixture
    ├── harness.py                   # isolation assertions (every access path)
    ├── test_classification.py  test_isolation.py  test_tenancy.py
    ├── test_crypto.py  test_audit.py  test_api.py
    └── test_upstream_contract.py  test_hooks_parts.py
```

**Structure Decision**: single Frappe app; one module per concern, hooks declared per feature in
`hooks_parts/` so `hooks.py` stays metadata only (workflow.md section 2).

## Complexity Tracking

| Deviation | Why Needed | Simpler Alternative Rejected Because |
| --- | --- | --- |
| `extend_doctype_class` mixin on `Report` (overrides `is_permitted`, calls `super()`) | Every report entry point checks `Report.is_permitted()`; it is the only single choke point for raw-SQL reports | Overriding each whitelisted report endpoint misses prepared reports, auto-email reports and agent tools; `doc_events`/`has_permission` aren't consulted by `get_report_doc` |
| Custom Fields declared in code (`create_custom_fields`) instead of exported fixtures | The `company` field list is derived from the registry (one per `direct` DocType lacking it), which a static fixture can't express; same mechanism ERPNext uses | Exported fixtures would have to be regenerated by hand whenever classification changes and can't be reviewed against the registry |
