# Implementation Plan: Support Access Grants

**Branch**: `008-support-access` | **Spec**: [spec.md](spec.md) | **Contract**:
[contracts/support-access.md](contracts/support-access.md)

## Summary

A platform-scoped DocType, a module that is its only writer, and two guarded calls in
`tenancy.py` that turn a valid grant into access class `clinic` for the support user's own
requests on that clinic's address. Every other rule (isolation, argument guard, suspension) then
applies unchanged. Requests under a grant are logged in Clinic Audit Log by this feature's own
`auth_hooks`.

## Technical context

Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0, Python 3.14, MariaDB 11.8 (pins:
`.github/upstream-pins.env`). Tests: `IntegrationTestCase` and Wave 1's end-to-end client
(`FrappeAPITestCase`, `Host` headers, no cookies kept).

## Constitution check

- **I Upstream untouched**: no upstream edit.
- **II Isolated by default**: the grant gives access class `clinic`, so the support user is held
  by the same filters as staff. New DocType classified `platform`.
- **III One public interface**: `clinic_network.api` unchanged.
- **IV Spanning clinics explicit**: a grant covers one clinic; two live grants give nothing. The
  module's own writes use `ignore_permissions` on a platform DocType with a reviewed `nosemgrep`.
- **V Test-first**: `tests/test_support_access.py` written before the module.
- **VI Least invasive**: new DocType + hooks part; `tenancy.py` changed in two lines' worth of
  guarded calls (the card allows it; flagged for a person's security review).

## Design decisions

1. **Grant → access class, not → membership.** `user_clinics()` stays membership only, so a grant
   never satisfies "is clinic staff" checks elsewhere (sharing, clinic-admin endpoints, invites).
2. **Only the support user's own requests.** `access(user)` applies the grant only when `user` is
   the session user and a request is on the clinic's host. Jobs and other users' checks don't.
3. **No cross-request cache.** The grant is re-read on every request (one indexed `get_all`),
   cached on `frappe.local` only, and that cache is dropped on any grant change.
4. **Signed approval.** HMAC with a key derived from the master key (`crypto.derived_key`), over
   name, company, platform user, approver, approval time and end time. A database edit can't
   produce a valid approval.
5. **Live checks on people.** Approver and support user eligibility are checked on each request,
   so removing the approver's Clinic Admin role, disabling either account, or giving the support
   user System Manager ends the grant at once.
6. **Audit through `audit.write_entries`**, queued immediately (not after commit), so refused and
   rolled-back requests keep their row.
7. **Platform subdomain only** (review R1). A grant applies only when the request's host is the
   clinic's `<slug>.<platform domain>` (`passwords.platform_subdomain`, the rule main already uses
   for reset links). Checked inside `granted_clinic`, so `tenancy.py` needs no further change and
   sign-in, requests and reset keys follow the same rule. Decided by the user (2026-11-29).
8. **Dedicated support accounts** (review R2). The grantee holds `Platform Support` and no
   platform, superuser or Clinic Admin role, so no platform method (`frappe.only_for`) and no
   clinic-admin method (billing portal, domains, grants) is reachable under a grant, and outside a
   grant the account has no access at all. Decided by the user (2026-11-29), over Platform Admins
   acting as support users behind a block-list of platform methods.
9. **No realtime under a grant** (review R3): `frappe.realtime.*` refused in `log_request`.
10. **The clinic reads the log** (review R4): `grant_activity(grant)` for the clinic's admin; each
    step of a grant is also a row.
11. **Rows name records** (review R5): `tenancy.named_records` plus the document route; another
    clinic's record without its name; `patient` where derivable.
12. **Revocation sticks** (review suggestion): `ended_on` must be empty and no end row may exist
    in the clinic's sealed audit log.
13. **Read-only grants** (decided by the user, 2026-11-29). Three layers, each with a test that
    fails without it:
    - **The database**: after the request's audit row, `log_request` enters Frappe's read-only
      transaction (`frappe.db.read_only()`, the one maintenance mode uses, with
      `frappe.flags.read_only`), and an `after_request` hook leaves it. The database refuses every
      write, including writes that skip permission checks and explicit commits. Signing in and out
      and the support user's own `revoke` are the only requests that may write.
    - **The permission check**: a `has_permission["*"]` hook refuses every permission type but
      read, select and report, so most writes get a 403 before reaching the database, and email
      (a permission type, not only a write) is refused.
    - **Print and export by route**: Frappe lets whoever may read a record print it, and exports
      check only the role table, so the print pages and methods whose name says print, pdf, export
      or download are refused in `log_request` (after the row is queued).
    The desk reads by POST, so a blanket refusal of unsafe HTTP methods was not used.
14. **Approved roles** (second review): eligibility is an allow-list (`SUPPORT_CLINIC_ROLES`), not
    a deny-list. The account's roles are recorded on the grant, listed in `clinic_grants()`,
    included in the signature, compared at approval and checked as a subset on every request.
15. **Sign-ins end with the grant** (second review): ending an Approved grant clears the account's
    sessions and removes its API key, unless a later grant is live. `approve` clears the sessions,
    and the API key too when a grant ran out unmarked; it never marks another clinic's grant (the
    hourly job does, as the system), so no admin writes to another clinic's log (third review).
17. **No test endpoints** (third review): a test module is importable in production, so test
    stand-ins are whitelisted only while their test runs; Semgrep rule
    `clinic-whitelist-in-tests`, run on the test files by name in CI (Semgrep skips `tests/` by
    default).
16. **List calls name what they read** (second review): the DocType and the argument names, not
    their values.

## Files

- `clinic_network/support_access.py`: functions in the contract.
- `clinic_network/hooks_parts/support_access.py`: scope, doc_events (drop cache), `auth_hooks`,
  hourly expiry, the support role on install and migrate.
- `clinic_network/clinic_network/doctype/support_access_grant/`: DocType and controller guard.
- `clinic_network/tenancy.py`: `access()` and `_refusal()` (one guarded call each).
- `clinic_network/tests/test_support_access.py`.
- `specs/008-support-access/`.
