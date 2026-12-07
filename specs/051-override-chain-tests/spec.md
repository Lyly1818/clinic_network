# Fix: two override tests fail when another app overrides the same method after clinic_network

**Branch**: `051-override-chain-tests` · **Created**: 2026-12-07 · **Status**: Implemented

Spec sections: 3.4 (clinic isolation), 11 (checks). Tests only: no change to clinic_network's code or
`clinic_network.api`. Found by the Wave 4 gate (task-queue task 19): the full clinic_network suite on
a site with mental_health installed, bench `lumen-w4gate`, 1,538 tests, 2 failures.

## The failures

Frappe runs the **last** entry of `override_whitelisted_methods` for a method
(`frappe.override_whitelisted_method`). mental_health overrides two methods that clinic_network
also overrides, and is installed after it, so its overrides are the ones a request runs. Each of
them refuses its own case first and then calls the override listed before it (clinic_network's), as
contract-tested in mental_health (`test_portal_login_guard.test_mental_health_runs_last_and_calls_through`,
`test_psychotherapy_note_review.test_calls_through_to_an_earlier_override`). clinic_network's guards
still run. Two clinic_network tests asserted the hook layout instead of that behaviour:

1. `test_domains.TestRecheck.test_no_sign_in_link_by_email_for_a_suspect_domain`: the
   `override_whitelisted_methods` lists for `frappe.www.login.send_login_link` and `login_via_key`
   must equal `["clinic_network.passwords.…"]`. With mental_health: two entries. The rest of the
   test called `passwords.send_login_link` / `login_via_key` directly, so it never checked what a
   request runs.
2. `test_dashboard_chart.TestDashboardChartIsolation.test_requests_run_the_clinic_safe_chart`: the
   override a request runs for the Dashboard Chart `get` must be `clinic_network.dashboards.get`.
   With mental_health: `mental_health.psychotherapy_note.dashboard_chart_get`.

clinic_network's CI installs it without mental_health, so the failures appear only on a site with
both apps, which is the production stack.

## The change

The tests check what a request runs, whatever app comes last:

1. **Sign-in links** (`tests/test_domains.py`): clinic_network's overrides are in the chain for both
   methods; then the endpoints a request runs (`frappe.override_whitelisted_method`) send no link
   for an address on a held domain and refuse (403) and spend a key sent to it earlier, while an
   address elsewhere still gets Frappe's link.
2. **Dashboard Chart** (`tests/test_dashboard_chart.py`): clinic_network's override is in the chain,
   and the endpoint a request runs calls `clinic_network.dashboards.get` (a chart request for the
   user's own clinic). The other tests in the module already call that endpoint
   (`harness.chart_endpoint`) and check the isolation itself.

An app listed after clinic_network that does **not** call through now fails these tests: the
guard's behaviour is what they check.

## Checks

Bench `lumen-051` (Frappe/ERPNext v16.61.0, Marley v16.9.0, frappe_whatsapp at the pin; mental_health
at `main` `3eb33c6`). Two sites: `cn.localhost` (clinic_network only) and `both.localhost`
(clinic_network and mental_health).

| Module | Before, clinic_network only | Before, both apps | After, clinic_network only | After, both apps |
|---|---|---|---|---|
| test_domains (82) | pass | 1 failure (the sign-in test) | pass | pass |
| test_dashboard_chart (11) | pass | 1 failure (the chart test) | pass | pass |

The "before" runs used copies of the two modules from `main`. The test_domains copy also failed
`test_issuer_hook_is_used` on both sites: it names a helper by the real module's path, so only a
copy fails it; the module itself passes.

Mutation: with mental_health's two overrides changed to call Frappe's own method instead of the one
listed before them (clinic_network's), both changed tests fail on `both.localhost`, and so do the
module's other chart isolation tests (they already call the endpoint a request runs).

## Not covered

- clinic_network's CI still runs without mental_health, so it checks these tests only with
  clinic_network last. The two-app case is checked on a bench and by mental_health's own
  call-through tests.
- Other clinic_network tests that call its overrides directly rather than through the endpoint were
  not reviewed here; only these two failed on the two-app site.
