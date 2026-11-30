# Fix: Dashboard Chart data stays inside each clinic

Spec sections: 3.4 (every access path stays inside the clinic), 11 (isolation: one clinic never
sees another's data). Found while reviewing mental_health PR 4 (psychotherapy note,
`reviews/mh-pr4-psychotherapy-note-review.md`, Critical 1). That PR adds its own refusal for its
DocType and needs this platform-wide fix merged first.

## The bug (Frappe v16.61.0, `frappe/desk/doctype/dashboard_chart/dashboard_chart.py`)

`get` is whitelisted. It takes the chart either by name (`chart_name`) or as caller-supplied JSON
(`chart`), and checks no permission itself.

**Heatmap: an unchecked query over any DocType.** The Heatmap branch
   (`get_heatmap_chart_config`) counts rows with `frappe.qb.get_query`, that is
   `Engine().get_query`, whose `ignore_permissions` defaults to `True`
   (`frappe/database/query.py`). With `no_cache=1`, `cache_source`
   (`frappe/utils/dashboard.py`) passes the JSON straight through. Any signed-in user gets
   per-day counts for any filter on any field of any DocType, across every clinic: enough to test
   values (`first_name like 'X%'`), recover them by binary search with `>` filters, and enumerate
   names.

The Count, Sum, Average and Group By branches use `frappe.get_list`, which applies permissions
and every app's `permission_query_conditions`.

**Not a bug in v16.61.0 (checked after a first draft said otherwise):** `cache_source` reads a
site-wide `chart-data:<chart name>` key, which would share one caller's result with every clinic,
but `generate_and_cache_results` never writes it (despite its name) and nothing else in Frappe,
ERPNext or Marley sets that key; they only delete it. The decorator does write `last_synced_on`
to the chart on every view.

## The fix (`clinic_network/dashboards.py`, hooks part `dashboards`)

`override_whitelisted_methods` replaces `get` with `clinic_network.dashboards.get`:

- A chart named by `chart_name` needs read on the Dashboard Chart record.
- Every chart needs `frappe.has_permission(document_type, "read")`, and read on the
  `parent_document_type` it names for a child table (a missing or unknown DocType is refused).
- The heatmap runs the same query with `ignore_permissions=False`, so roles, user permissions,
  shares, field permlevels (the date field is a filter, so it is checked) and every app's
  `permission_query_conditions`, clinic scope among them, apply.
- Other charts go to upstream's function without `cache_source` (`inspect.unwrap(get)`;
  `get.__wrapped__` alone would still be `cache_source`, as `whitelist` adds its own wrapper), so
  a `chart-data:` key is never read, whatever a later Frappe or another app puts there.
  `no_cache` and `refresh` are accepted and ignored. Side effect: this endpoint no longer writes
  `last_synced_on`, so a chart view is a pure read.

`dispatch.ENDPOINTS` is unchanged: it classifies API routes, and this override adds none; the
route `/api/method/<method>` resolves the override through `called_function` as before.

## Number Card (`frappe/desk/doctype/number_card/number_card.py`)

Checked, no change: `get_result` and `get_percentage_difference` count with `frappe.get_list`;
`get_cards_for_user` runs `frappe.qb.get_query` on Number Card itself (not a caller-chosen
DocType), limited to the caller's own or public cards.

## Other whitelisted `frappe.qb.get_query` calls in the pinned Frappe

None other runs on a caller-chosen DocType without permissions: `desk/listview.py`,
`desk/form/utils.py`, `utils/goal.py` and `api/v2.py` pass `ignore_permissions=False`;
`desk/treeview.py` `get_children` passes `ignore_permissions=False` (the default of
`_get_children`); `desk/reportview.py` only builds match conditions; `contacts/.../contact.py`
locks rows by fixed names inside a save.

## Tests

- `tests/test_dashboard_chart.py` (acting as clinic staff, two-clinic fixture): the heatmap
  counts nothing of the other clinic, by name or by a `like` probe; it counts the caller's own
  record; it refuses a DocType, or a child table's parent, the caller can't read; a Group By
  chart counts only own rows; a saved chart counts for each caller, and a planted
  `chart-data:<name>` value is never returned (by name, or as JSON naming the chart); requests run
  the override.
- Before the fix (tests-only commit on CI): 68 failures and 3 errors. Clinic A staff got Clinic B's
  per-day counts, and so did a Cancelled clinic's members, Guest and every clinic member on platform
  billing records (`test_reads_follow_the_matrix`, `test_guest_reads_no_directory_or_clinic_doctype`,
  `test_no_clinic_member_reaches_any_platform_billing_record`). The 3 errors were two Group By
  charts in these tests missing `group_by_type` (fixed) and upstream crashing on chart JSON sent
  without `no_cache`.
- `tests/harness.py`: a `dashboard heatmap` path in `PATHS`, so every isolation test that walks
  every access path (other clinic, platform operator, two-clinic member, files) now covers it.

## Found, not fixed here (follow-ups)

- **Custom chart sources were not audited.** Marley's `dashboard_chart_source` modules
  (`insurance_claim_status`, `service_unit_type_wise_admission_status`,
  `department_wise_patient_appointments`, `ed_arrivals_by_triage_level`) and ERPNext's
  (`account_balance_timeline`, `stock_value_by_item_group`, `warehouse_wise_stock_value`) are their
  own whitelisted `get` functions; their bodies may use raw SQL or `get_all`.
- **Dashboard Chart and Number Card records are shared by every clinic.** Anyone who reads a
  chart's DocType reads the chart, and its `filters_json` can name another clinic's records
  (a patient, a practitioner). Their classification is a separate decision.
- **`frappe.get_all` on a caller-chosen DocType** is the same class of bug (it skips permissions);
  this PR audited only `frappe.qb.get_query`.
- **ERPNext** has about 18 whitelisted modules that call `frappe.qb.get_query`; not audited.

## Decisions for a person

- Skipping `cache_source` changes nothing a user sees today (it caches nothing) except that
  `last_synced_on` stops updating. Keeping the decorator would mean trusting a site-wide key.
- Whether to report the heatmap bug upstream to Frappe (not done by this PR).
- A clinical app that overrides the same method must call through to this one: Frappe calls only
  the last app's override. Its override can find this one as the entry listed before its own in
  `override_whitelisted_methods[method]` (clinic_network installs first, as a required app). A
  clinic_network hook for DocType-level chart refusals would remove that dependency on order (an
  `api` change, so an ADR).
