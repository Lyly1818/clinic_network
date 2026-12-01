# Implementation Plan: GDPR Records per Clinic

**Branch**: `009-gdpr-records` | **Date**: 2026-12-01 | **Spec**: [spec.md](spec.md)

## Summary

One internal module, `clinic_network/gdpr.py`, and its hooks part `hooks_parts/gdpr.py`. Four
`direct` DocTypes (Data Subject Request, Breach Record, Processing Record, Retention Rule) and two
`platform` ones (Clinic GDPR Settings, Clinic Breach Incident with its child table), each in its
own folder. The request's export reuses B1 (`export.export_patient`, `_clinic_for_admin`, the
patient selection); the lifecycle's Signup and Purge notice events drive the Processing Record and
the retention reminder. Contract: [contracts/gdpr.md](contracts/gdpr.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Testing**: `tests/test_gdpr.py`: classification; the Wave 1 harness (`harness.reachable_paths`)
on each DocType for A's staff, A's admin and a platform user against B's records; request rules,
export and disclosure, reminders (frozen time); erasure on a throwaway clinic (rules kept/over,
carriers, withheld DocTypes, permissions, another clinic untouched); breach notification across
two clinics; Processing Record at signup and daily repair; Retention Rule validation and the purge
notice reminder.

**Constraints**: `api.py`, `lifecycle.py`, `scope.py`, `classification.py`, `audit.py` and B1's
`data/` package unchanged (`data` is only called). No raw SQL; permissionless writes only inside
`api.cross_clinic` or on the caller's own clinic's records (system fields, via `db.set_value`).

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | New DocTypes, doc_events, `ignore_links_on_delete` |
| II. Isolated by default | Pass | Standard `company` fields, stamped from the address; harness probes on every path; every selection filters on the clinic |
| III. One public interface | Pass | `api.py` unchanged |
| IV. Spanning clinics is explicit | Pass | Breach notification and the Processing Record template run in `api.cross_clinic(reason)` |
| V. Test-first | Pass | `test_gdpr.py` written before `gdpr.py`; the first run failed on import |
| VI. Least-invasive extension | Pass | New DocTypes linked to Marley's Patient; hooks parts only |

## Design decisions

See D1–D11 in [spec.md](spec.md). Notable: erasure deletes through `frappe.delete_doc` with the
admin's own permissions (no `ignore_permissions`), so the clinic's role setup decides who may
erase clinical records.

## Files

```
clinic_network/gdpr.py
clinic_network/hooks_parts/gdpr.py
clinic_network/clinic_network/doctype/{data_subject_request,breach_record,processing_record,
  retention_rule,clinic_gdpr_settings,clinic_breach_incident,clinic_breach_incident_clinic}/
clinic_network/patches/v2_0/gdpr_processing_records.py   (+ one line in patches.txt)
clinic_network/tests/test_gdpr.py
specs/009-gdpr-records/
```
