# Fix: four more tests require clinic_network's override to be the last one

**Branch**: `052-override-chain-rest` · **Created**: 2026-12-07 · **Status**: Implemented

Spec sections: 3.4 (clinic isolation), 11 (checks). Tests only: no change to clinic_network's code or
`clinic_network.api`. Follows specs/051-override-chain-tests, whose "Not covered" listed these four.

## The problem

Frappe runs the **last** entry of `override_whitelisted_methods` for a method
(`frappe.override_whitelisted_method`). An app installed after clinic_network that overrides the same
method, and calls the override listed before it, keeps clinic_network's guard running. These four
tests asserted instead that clinic_network's override is the last one, so they would fail on such a
site although nothing is wrong:

| Test | Methods | Old check |
|---|---|---|
| `test_upstream_contract.TestWave1UpstreamBehaviour.test_every_upstream_chart_source_is_wrapped` | every whitelisted Dashboard Chart Source of frappe, erpnext and healthcare | the last override starts with `clinic_network.` |
| `test_chart_sources.TestAdmissionsVsDischarges.test_the_source_is_wrapped` | Marley's `admissions_vs_discharges` source | the same |
| `test_suspension.TestAgentInterfaces.test_search_wrappers_replace_unsafe_queries_on_every_route` | `frappe.desk.search.search_link`, `search_widget` | the last override is `clinic_network.search.<name>`; then it called `search.search_widget` directly |
| `test_whatsapp.TestClosedRoutes.test_guest_endpoints_are_overridden_and_refuse` | frappe_whatsapp's two Guest endpoints | the last override is `clinic_network.messaging.whatsapp.closed` |

They pass today on a site with the clinical app, because it overrides none of these methods.

## The change

Each test checks that clinic_network's override is in the chain, then that the endpoint a request
runs (`frappe.get_attr(frappe.override_whitelisted_method(method))`) calls clinic_network's function:

1. **Every upstream chart source**: exactly one clinic_network override per source; with it replaced
   by a mock, calling the endpoint calls the mock once. The call has no arguments on purpose (the
   mock needs none); an app that skips ours runs upstream's source, which then errors.
2. **Admissions vs discharges**: with `clinic_network.dashboards.admissions_vs_discharges` spied, a
   clinic's totals through the endpoint (the module's `source` helper) call it once. It is still whitelisted.
3. **Search wrappers**: for both `search_link` and `search_widget`, the endpoint is resolved inside
   the spy and called with an injection payload as a platform user: clinic_network's wrapper runs
   once and no rows come back. The old test exercised only `search_widget`, and directly.
4. **WhatsApp Guest endpoints**: the request guard still refuses them; the endpoint, called as Guest,
   raises PermissionError and calls `closed` once. `test_guest_endpoints_refuse_over_http` already
   checked the 403 over HTTP without assuming the order.

An app listed after clinic_network that does **not** call through now fails these tests.

## Checks

Bench `lumen-052` (Frappe/ERPNext v16.61.0, Marley v16.9.0, frappe_whatsapp at the pin), site
`cn.localhost` (clinic_network only).

No clinical app overrides these methods, so a temporary module (not committed) stood in for an app
installed after clinic_network: it patched `frappe.get_hooks` to add one more override to each of
these methods. "Calls through" runs the override listed before it; "skips" runs upstream directly.
The old tests are copies of the four modules from `main` at `5f2e1b2`.

| Test | Old, no later app | Old, later app calls through | New, no later app | New, later app calls through | New, later app skips ours |
|---|---|---|---|---|---|
| every upstream chart source (7 sources) | pass | fail (7) | pass | pass | error (7: upstream's source run with no arguments) |
| admissions vs discharges | pass | fail | pass | pass | fail (ours not called) |
| search wrappers (2) | pass | fail (2) | pass | pass | fail (2: ours not called) |
| WhatsApp Guest endpoints (2) | pass | fail (2) | pass | pass | fail (no PermissionError; upstream error) |

The whole modules with the change, no later app: `test_upstream_contract` 11, `test_chart_sources` 9,
`test_suspension` 73, `test_whatsapp` 41: all pass.

## Not covered

- clinic_network's CI runs without an app overriding these methods after it, so it checks the new
  tests only with clinic_network last. The later-app cases were checked on the bench (above).
- The spies show that clinic_network's function runs, not that the request returns its result: a
  later app could call ours and return something else. Other tests check results through the
  endpoint a request runs: admissions vs discharges' isolation tests, `test_chart_sources`'
  `test_no_source_serves_the_shared_cache` (every source), and the search payload test above.
- Other overrides (`desk_load`, `user_links`, `list_updates`, `passwords.update_password`, and
  `scope`'s `get_practitioner_list` and `get_leave_from`) have no test that names the last override,
  so none needed changing; they also have no test that a later app calls through to them.
