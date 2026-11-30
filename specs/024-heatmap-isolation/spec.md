# Fix: Dashboard Chart data stays inside each clinic

Spec sections: 3.4 (every access path stays inside the clinic), 11 (isolation: one clinic never
sees another's data). Found while reviewing mental_health PR 4 (psychotherapy note,
`reviews/mh-pr4-psychotherapy-note-review.md`, Critical 1). That PR adds its own refusal for its
DocType and needs this platform-wide fix merged first.

## The bugs (Frappe v16.61.0, `frappe/desk/doctype/dashboard_chart/dashboard_chart.py`)

`get` is whitelisted. It takes the chart either by name (`chart_name`) or as caller-supplied JSON
(`chart`), and checks no permission itself.

1. **Heatmap: an unchecked query over any DocType.** The Heatmap branch
   (`get_heatmap_chart_config`) counts rows with `frappe.qb.get_query`, that is
   `Engine().get_query`, whose `ignore_permissions` defaults to `True`
   (`frappe/database/query.py`). With `no_cache=1`, `cache_source`
   (`frappe/utils/dashboard.py`) passes the JSON straight through. Any signed-in user gets
   per-day counts for any filter on any field of any DocType, across every clinic: enough to test
   values (`first_name like 'X%'`), recover them by binary search with `>` filters, and enumerate
   names.
2. **The result cache is shared by every user.** Without `no_cache`, `cache_source` caches a
   chart's result under `chart-data:<chart name>` for the whole site. The desk always asks by
   `chart_name` without `no_cache`, so the first user to open a chart fixes what everyone sees
   until the cache is refreshed: a Clinic B member opening a dashboard sees counts computed for a
   Clinic A member. A caller can also read any cached result by sending JSON that names the chart.

The Count, Sum, Average and Group By branches use `frappe.get_list`, which applies permissions
and every app's `permission_query_conditions`; they are safe once the cache is out of the way.

## The fix (`clinic_network/dashboards.py`, hooks part `dashboards`)

`override_whitelisted_methods` replaces `get` with `clinic_network.dashboards.get`:

- A chart named by `chart_name` needs read on the Dashboard Chart record.
- Every chart needs `frappe.has_permission(document_type, "read")`, and read on the
  `parent_document_type` it names for a child table (a missing or unknown DocType is refused).
- The heatmap runs the same query with `ignore_permissions=False`, so roles, user permissions,
  shares, field permlevels (the date field is a filter, so it is checked) and every app's
  `permission_query_conditions`, clinic scope among them, apply.
- The cache is never read or written: every call computes the chart for its caller
  (`inspect.unwrap(get)`: the function under both `whitelist`'s type check and `cache_source`;
  `get.__wrapped__` alone would still be the caching layer). `no_cache` and `refresh` are accepted
  and ignored. `last_synced_on` is no longer updated by this endpoint.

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
  chart counts only own rows; a saved chart's result is not served to the other clinic, by name
  or as JSON naming it; requests run the override.
- `tests/harness.py`: a `dashboard heatmap` path in `PATHS`, so every isolation test that walks
  every access path (other clinic, platform operator, two-clinic member, files) now covers it.

## Found, not fixed here (follow-ups)

- **Custom chart sources share the same cache.** Marley's `dashboard_chart_source` modules
  (`insurance_claim_status`, `service_unit_type_wise_admission_status`,
  `department_wise_patient_appointments`, `ed_arrivals_by_triage_level`) and ERPNext's
  (`account_balance_timeline`, `stock_value_by_item_group`, `warehouse_wise_stock_value`) are their
  own whitelisted `get` functions under `@cache_source`, so their results are shared site-wide in
  the same way, and their bodies were not audited for raw SQL or `get_all`.
- **Dashboard Chart and Number Card records are shared by every clinic.** Anyone who reads a
  chart's DocType reads the chart, and its `filters_json` can name another clinic's records
  (a patient, a practitioner). Their classification is a separate decision.
- **`frappe.get_all` on a caller-chosen DocType** is the same class of bug (it skips permissions);
  this PR audited only `frappe.qb.get_query`.
- **ERPNext** has about 18 whitelisted modules that call `frappe.qb.get_query`; not audited.

## Decisions for a person

- Charts lose their cache (each view runs its query). The alternative, a cache keyed by clinic
  and user, would need its own invalidation (upstream only deletes `chart-data:<name>`).
- Whether to report both bugs upstream to Frappe (not done by this PR).
- A clinical app must not override the same method: Frappe calls only the last app's override, so
  it would silently replace this one. With this fix its `permission_query_conditions` already
  apply to the heatmap; if it still needs a DocType-level refusal, clinic_network needs a hook for
  it (an `api` change, so an ADR).
