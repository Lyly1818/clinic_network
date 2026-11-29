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

## Files

- `clinic_network/support_access.py`: functions in the contract.
- `clinic_network/hooks_parts/support_access.py`: scope, doc_events (refuse delete, drop cache),
  `auth_hooks`, hourly expiry.
- `clinic_network/clinic_network/doctype/support_access_grant/`: DocType and controller guard.
- `clinic_network/tenancy.py`: `access()` and `_refusal()` (one guarded call each).
- `clinic_network/tests/test_support_access.py`.
- `specs/008-support-access/`.
