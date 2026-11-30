---

description: "Task list for Support Access Grants (Wave 2, batch B3)"
---

# Tasks: Support Access Grants

**Input**: [spec.md](spec.md), [plan.md](plan.md), [contracts/support-access.md](contracts/support-access.md)

**Tests**: Required (constitution V): tenancy and permissions. Written first and run failing.

## Phase 1: Contract

- [X] T001 Spec, plan and contract in `specs/008-support-access/`

## Phase 2: Tests first (must fail)

- [X] T002 `clinic_network/tests/test_support_access.py`: real requests with `Host` headers for no
  grant, pending, approved, expired, revoked, wrong clinic, forged approval (REST save, new insert,
  database edit, other clinic's admin, non-admin staff, approver demoted)
- [X] T003 Same file: System Manager and clinic members refused as grantees; no platform records on
  the clinic address; two live grants give nothing; audit rows per request (and for refused and
  rolled-back requests); Clinic B's auditor sees none of A's rows; lifecycle limits apply

## Phase 3: Implementation

- [X] T004 DocType `Support Access Grant` (platform scope, read-only to platform roles) and
  controller guard (`flags.from_support_access`)
- [X] T005 `support_access.py`: request, approve, deny, revoke, clinic_grants, granted_clinic,
  signature, expiry job, audit hooks
- [X] T006 `hooks_parts/support_access.py`
- [X] T007 `tenancy.py`: guarded calls in `access()` and `_refusal()`

## Phase 4: Checks

- [X] T008 Ruff, import-linter, Semgrep; the new test module and the tenancy, isolation and
  suspension modules on the dev bench; full suite in CI
- [X] T009 PR with spec sections, "Decisions for you", and the `tenancy.py` change flagged for a
  person's security review

## Phase 5: Independent review (head ace73ff), Required R1-R6

- [X] T010 Merge main (e9721e1); tests first for each item, each shown to fail when its fix is
  reverted
- [X] T011 R1: grants only on the clinic's platform subdomain (sign-in, requests, reset keys)
- [X] T012 R2: dedicated support accounts (`Platform Support`; no Platform Admin, Platform Billing,
  Clinic Admin, System Manager); platform and clinic-admin methods refused under a grant
- [X] T013 R3: no realtime rooms under a grant; contract corrected
- [X] T014 R4: `grant_activity()` for the clinic's admin; grant steps logged
- [X] T015 R5: audit rows name the records and the patient
- [X] T016 R6: reset-key interaction with main's `passwords.update_password` covered
- [X] T017 Suggestions taken: signed JSON payload, `ended_on` and the audit log end row checked,
  `requested_by` listed, one pending request per clinic and person, `request_grant` rate limit,
  `domains.CLINIC_ADMIN` reused, approval refused when the clinic can't sign in, lifecycle test
  shows the write succeeding on an Active clinic

## Phase 6: Read-only grants (decided by the user, 2026-11-29)

- [X] T018 Tests first (`TestReadOnly`): reads work (including a desk POST read); create, change,
  `set_value` and delete refused and nothing written; a write that skips permission checks and
  commits is refused by the database, and the same route still writes for clinic staff on the next
  request; print pages, PDF, export and email refused, each attempt logged; sign-in and the support
  user's own revoke still work. Each layer shown to fail its tests when reverted.
- [X] T019 `log_request`: read-only transaction (ended by `end_read_only`, `after_request`); print
  and export refused by route; `has_permission["*"]` leaves only read, select and report
- [X] T020 The lifecycle test reads on a Suspended clinic (writes are refused by the grant now)

## Phase 7: Second independent review (head 692363a)

- [X] T021 Tests first: roles shown to the clinic, a role gained mid-grant, roles changed before
  approval, roles outside the allow-list, roles edited in the database; an ended grant's session
  and API key not valid under a new grant (revoked, expired by the job, expired before the job);
  list-call rows name the DocType and argument names only
- [X] T022 Role allow-list, `roles` field (recorded, listed, signed, subset check); sign-ins ended
  in `_end`; `approve` expires past-due grants first; `_listing`; `_other_live_grants` locking read

## Phase 8: Third independent review (head 9d2ab4f)

- [X] T023 N1: the read-only tests' write route is whitelisted only while they run, and refuses
  outside tests; `test_suspension`'s stand-in is no longer whitelisted; Semgrep rule
  `clinic-whitelist-in-tests` (with its rule test) and a CI scan of the test files
- [X] T024 N2: `approve` no longer expires other clinics' grants; it ends the sign-ins itself, and
  the hourly job expires as the system; an ending grant leaves a later live grant's sign-ins
- [X] T025 Suggested: approval clears sessions; dispatched document methods, v2 method routes,
  `run_method` and `zip` checked against the print/export filter; the permission hook tested on
  its own; `frappe.flags.read_only` kept to the end of the request (commented)

## Phase 10: Sign-ins end in one transaction (review after merge)

- [X] T028 Tests first: a failure after the sign-ins end, in `approve` and in `revoke`, leaves the
  grant, sessions and API key as they were (failed on main: the approval and the Revoked status
  were committed by `delete_session`); the cache is dropped again after the commit
- [X] T029 `_end_sessions`: delete the Sessions rows in the transaction, drop the cache now and in
  `after_commit`; used by `approve` and `_end_sign_ins`

## Phase 11: Review of #22 (head d04814d)

- [X] T030 R1: a support user who ends their own grant after ten minutes keeps no session (Frappe's
  after-response session update re-cached it); test first
- [X] T031 One helper, `clinic_network/sessions.py` (`end_sessions(users)`): rows in the
  transaction, cache dropped now, after the commit and by user, the current request's session not
  written back, the "logged out" Activity Log row; `api_secret` removed with the key; a failed
  revocation leaves the old cookie working

## Phase 12: Review of #22 (head 0273ffe)

- [X] T032 R2: a cache outage doesn't stop a revocation (the scan's Redis errors are logged); the
  approval's audit step registers before the session clear-out; test first
- [X] T033 `hscan_iter` instead of `hgetall`, one `hdel`; the "logged out" row only for users who
  had a session, with the caller's reason; main (8152764, #20 and #21) merged

## Phase 13: Review of #22 (head fb10428)

- [X] T034 R3: the sessions known by their rows leave the cache even when the scan fails (their own
  `hdel` first, the scan after it, best effort); test first: with every scan failing, each ended
  session is gone from the cache and a new grant doesn't revive the old cookie
- [X] T035 the scan asks for 1,000 keys per round trip, once per call; main (8c0a856, #15, #17 and
  #18) merged

## Phase 9: Fourth independent review (head 0f24118)

- [X] T026 R-A: the print/export filter checks what Frappe will dispatch (its API URL map, the
  v2 `/method/<doctype>/<method>` controller method, both dispatcher names, overrides); tests for
  `download_template` over v2, `frappe.handler.runserverobj` and a document name with "/"
- [X] T027 R-B: `whitelisted_for_test` changes Frappe's registries in place; the Semgrep rule also
  matches `frappe.whitelist()(fn)`, and CI scans every Python file under any `tests/` folder
