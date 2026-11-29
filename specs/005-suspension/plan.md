# Implementation Plan: Suspension and Banners

**Branch**: `005-suspension` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

## Summary

One internal module, `clinic_network/suspension.py`, enforces `lifecycle.can()` for clinic
members on every path, and its hooks part (`hooks_parts/suspension.py`) registers it next to
Wave 1's hooks, never instead of them: an `on_login` check, an `auth_hooks` request gate, wildcard
`has_permission` / `permission_query_conditions` (which Frappe ANDs with Wave 1's), and wildcard
`doc_events` on every write event. Banners come from a guest-allowed `banner()` that Desk and the
portal fetch on load, taking the clinic from `api.current_clinic()`. A small `/clinic-export`
page is all a Cancelled clinic reaches. Contract: [contracts/suspension.md](contracts/suspension.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: none new (reads Clinic Account through `lifecycle`)

**Testing**: `bench run-tests --app clinic_network`; the new harness `tests/suspension_harness.py`
drives a third test clinic (Clinic S) through every status with real lifecycle transitions;
`tests/test_suspension.py` probes each capability in-process and end to end (Host headers,
password, API key, OAuth bearer, session cookie, private file, REST, `/printview`, `/desk`)

**Constraints**: `lifecycle.py`, `scope.py`, `classification.py` and `clinic_network.api`
unchanged; `tenancy.py` changed narrowly (MCP and Flow refusal); no clinical app named

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | Hooks only; Marley methods that write without hooks are gated at the request, by name |
| II. Isolated by default | Pass | Permission hooks can only deny and are ANDed with Wave 1's; a test shows Wave 1 refusals still hold |
| III. One public interface | Pass | `api.py` unchanged; clinical apps use hooks naming their own functions (`clinic_write_capability`, `clinic_modules[].appointment_doctypes`); ADR-003 amendment proposed |
| IV. Spanning clinics is explicit | Pass | No SQL, no `ignore_permissions` in the module (one reviewed in a test fixture) |
| V. Test-first | Pass | The harness and probes were written first and failed (27 failures, 31 errors) before the hooks part existed |
| VI. Least-invasive extension | Pass | Standard hooks; no override of upstream classes or methods |

## Design decisions

- **Own hooks, not edits to `tenancy.py`**: Frappe runs every `auth_hooks` / `on_login` entry and
  ANDs every permission hook, so enforcement adds a check without touching Wave 1's code.
- **One narrow `tenancy.py` change: agent interfaces.** Frappe's `/api/v2/mcp` (on by default)
  and Frappe Flow run their tools after `auth_hooks`, past both this gate and Wave 1's argument
  guard. `tenancy.check_request` refuses them to everyone but access class `all`, which closes
  both (independent reviews of PR #3; Flow by the user's decision). Flow also runs tools through a
  Guest callback and from triggers, which no request check sees, so `tenancy` also refuses Flow
  records, the callback and the Flow User role to anyone else, and a patch closes existing data. Frappe's route table and `frappe.app` dispatch are pinned by `TestDispatchRoutes`.
- **Writes are refused in `has_permission` and in document hooks.** `has_permission` denying
  write ptypes is the root check: Marley's and ERPNext's whitelisted writers (including those that
  then write with `db.set_value`) check permission first, so they are refused whatever route or
  dispatcher reached them (independent review of PR #3). Document hooks also run when callers pass
  `ignore_permissions=True` (Marley's portal booking, Data Import rows, bulk edit) and raise
  `ClinicLifecycleError` with the reason; `has_permission`'s refusal is Frappe's generic one.
- **Only `direct` records are clinic data for writes**: the member's own User profile, settings
  and password (framework DocTypes) stay writable; Wave 1 already refuses members any write to
  `global` / `platform` records.
- **Backstop on `on_update` / `on_cancel` / `on_update_after_submit`**: `flags.ignore_validate`
  skips the before-hooks; the backstop refuses after the fact and the request rolls back.
- **Request gate by name for writes Frappe can't see**: whitelisted Frappe, ERPNext and Marley
  methods that write without document hooks (and their whitelisted document methods) are listed
  and need `write`. A structural test scans the three apps' source, so a new one fails CI until
  reviewed. It is a heuristic and fails open (contract, known limits).
- **Cancelled = redirect to `/clinic-export`**: Desk loads dozens of endpoints that would each
  fail; one page with the notice and the download is clearer and smaller.
- **Clinic S, not A or B**: the harness changes the status of a third clinic so Wave 1 and
  lifecycle tests keep their Active fixtures; status changes go through real transitions with
  time frozen, never by editing the account.

## Project Structure

```text
clinic_network/
├── suspension.py                 # new: enforcement and banners (contracts/suspension.md)
├── hooks_parts/suspension.py     # new: on_login, auth_hooks, permission hooks, doc_events, assets
├── www/clinic-export.html, clinic_export.py   # new: what a Cancelled clinic reaches
├── public/js/clinic_banner.js    # new: Desk banner (fetched on load)
├── public/js/clinic_notice.js    # new: portal notice
├── public/css/clinic_banner.css  # new
└── tests/
    ├── suspension_harness.py     # new: Clinic S, put_in(status), refusal probes
    └── test_suspension.py        # new
docs/adr/0003-lifecycle-in-the-public-api.md   # amendment (proposed)
specs/005-suspension/             # this spec, plan, tasks, contract
```
