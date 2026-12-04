# Fix: dashboard chart sources count only the caller's clinic (review H1, M7)

Spec sections: 3.4 (every access path stays inside the clinic), 11 (isolation: one clinic never
sees another's data). Findings H1 and M7 of the Wave 2 automated isolation review
(`reviews/wave2-isolation-review.md`, 2026-12-01, `main` at `ad370ce`). Follows
specs/024-heatmap-isolation, whose "custom chart sources were not audited" follow-up this closes.
No change to `clinic_network.api`.

## The bugs (Frappe/ERPNext v16.61.0, Marley v16.9.0)

A Dashboard Chart of type Custom names a Dashboard Chart Source, and the desk calls that source's
own whitelisted `get` (`frappe.dashboards.chart_sources[...].method`), not
`dashboard_chart.get`. specs/024 replaced only the latter.

- **H1. `department_wise_patient_appointments.get`** (Marley) counts Patient Appointments with
  `frappe.db.count`, which applies no permission: a clinic member with no appointments got every
  clinic's counts per Medical Department, and a `patient_name` filter confirmed that a named
  patient exists at another clinic and in which department (`refresh=1` gives a fresh count).
- **H1. `insurance_claim_status.get` and `service_unit_type_wise_admission_status.get`** (Marley)
  run `frappe.qb` queries filtered only by a caller-supplied `company`.
- **M7. `tenancy.check_arguments`** compared a Company named in a request with Python string
  equality. MariaDB's collation ignores case, accents and trailing spaces, so `clinic b (test)`,
  `CLINIC B (TEST)` or `Clinic B (Test) ` passed the guard from Clinic A and matched Clinic B in
  the database: the only isolation for the two raw-query sources above.
- Every upstream source is wrapped in `cache_source`, which reads a site-wide
  `chart-data:<chart name>` key (nothing writes it in v16.61.0; specs/024).

The other upstream sources read through `frappe.get_list` or behind a permission check:
ERPNext's `warehouse_wise_stock_value`, `stock_value_by_item_group` (Bin values for warehouses
from `get_list`, items from a permission-applying query) and `account_balance_timeline`
(`has_permission` on the Account), and Marley's `ed_arrivals_by_triage_level`.

## The fix

- `clinic_network/dashboards.py`, hooks part `dashboards`: `override_whitelisted_methods`
  replaces **every** whitelisted chart source of frappe, erpnext and healthcare.
  - Marley's three are counted again through `frappe.get_list` (roles, user permissions and every
    app's `permission_query_conditions`, clinic scope among them). Same output shape as upstream
    (labels, datasets, `type: bar`). A caller without read on the DocType gets upstream's
    `PermissionError` from `get_list` instead of counts.
  - The other four run upstream's function unwrapped (`inspect.unwrap`), so the site-wide key is
    never read.
  - For a clinic member, `company` in the filters is always their clinic (dict or list filters).
  - A chart named by `chart_name` needs read on the Dashboard Chart record.
- `tenancy.check_arguments` (M7): a Company named in a request is refused when the Company the
  database finds for that name is another clinic, or when it equals another clinic's name ignoring
  case and surrounding spaces.
- Upstream-contract test `test_every_upstream_chart_source_is_wrapped`: scans every module of
  frappe, erpnext and healthcare for `dashboard_chart_source/<name>/<name>.py` and fails on a
  whitelisted function there that isn't overridden by a clinic_network method. A new upstream
  source fails CI until it is wrapped.

## Behaviour changes

- `department_wise_patient_appointments`: a caller's `department` and `status` filters are
  dropped (upstream overwrote them per department and status, and left `status` set for the first
  department's total, a bug). Totals count every status, as upstream.
- `insurance_claim_status` and `service_unit_type_wise_admission_status` sort by payor / unit
  type (upstream: database order).
- No source writes `last_synced_on` or reads `chart-data:` keys.

## Tests

- `tests/test_chart_sources.py` (two-clinic fixture, as clinic staff):
  - department counts: Clinic A sees zero in a department where Clinic B has an appointment;
    Clinic B sees it;
  - the review's probe: B's patient name, or B's company, as a filter from A gives all zeros;
  - insurance claims and inpatient records of B are never counted from A, whatever case or
    spacing the `company` filter uses; Administrator still sees them;
  - every overridden source is whitelisted, differs from upstream, and never returns a planted
    `chart-data:` value;
  - M7: `check_arguments` refuses B's company in five case/spacing variants, at top level and in
    `filters`; A's own company passes in any case.
- `tests/test_upstream_contract.py`: `test_every_upstream_chart_source_is_wrapped`.

## Marley v16.10.0: `admissions_vs_discharges` (added 2026-12-04)

Marley v16.10.0's dashboard rebuild (`5e895c21`) adds a seventh whitelisted source,
`healthcare.healthcare.dashboard_chart_source.admissions_vs_discharges`: Inpatient Records by
`admitted_datetime` and `discharge_datetime`, counted through `get_chart_config`
(`frappe.get_list`), with `cache_source` and only an optional `company` filter. The nightly
upstream-heads run failed `test_every_upstream_chart_source_is_wrapped` on it (red since
2026-12-04). The pin is still v16.9.0, which has no such module.

- `clinic_network.dashboards.admissions_vs_discharges` runs it as the other pass-through sources
  do: unwrapped (never the shared `chart-data:` key), with `company` set to a clinic member's
  clinic, and read on the Dashboard Chart record a `chart_name` names. Listed in the hooks part's
  `_SOURCES`; on an older Marley the override is never called.
- `tests/test_chart_sources.py`, `TestAdmissionsVsDischarges`: on a Marley without the source,
  v16.10.0's code is put in place for the test. It covers the override (whitelisted, in
  clinic_network), Clinic A's counts with B's company in any case or spacing, and a planted
  `chart-data:` value, which is never returned.

## Not covered (follow-ups)

- Number Card methods of type Custom (`number_card.method`) were not audited here.
- Dashboard Chart and Number Card records themselves are `framework` and shared by every clinic
  (review M3): a classification decision for a person.
- A clinical app's own chart sources: the contract test scans only frappe, erpnext and
  healthcare (architecture rule 2: clinic_network can't name other apps). Such an app must apply
  permissions in its source itself.
