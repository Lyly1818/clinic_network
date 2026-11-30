---

description: "Task list for Clinic staff invites (Wave 2, B4)"
---

# Tasks: Clinic staff invites

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md),
[contracts/staff.md](contracts/staff.md)

**Tests**: Required (constitution V): the feature creates users, gives roles and changes clinic
membership. Tests first, failing before the implementation.

## Phase 1: Tests first (must fail)

- [X] T001 [US2] Assignable roles: allowlist and hook; System Manager, platform, automatic and Flow roles refused; a role with a Custom DocPerm on User refused, also when a hook names it, in `clinic_network/tests/test_staff.py`
- [X] T002 [US2] Who may call: non-admin staff, another clinic's admin, platform user, guest refused; another clinic's member or invite, a portal patient "not found"
- [X] T003 [US1, US2] Invite: pending row, link on the platform subdomain, no user yet; existing accounts (other clinic's staff, portal patient, platform user, Administrator's address, own staff) get the same response and a notice, no token, no membership change; re-invite replaces the token; rate limits
- [X] T004 [US1] Accept: one user, the invited roles, one Company User Permission, default Company; token burned; refusals (used, expired, revoked, superseded, wrong host, email taken meanwhile, role no longer assignable) with one text and the token kept
- [X] T005 [US3] Role change keeps non-assignable roles; last Clinic Admin kept; no self-deactivation
- [X] T006 [US3] Audit rows for invite, resend, accept, revoke, role change, deactivation; none for a change that rolls back
- [X] T007 [US4] `write` needed for invite, resend, role change, accept; not for deactivate and revoke
- [X] T008 [US1, US3] Real requests: invite → accept → set password → sign in on the clinic, refused on another clinic and the platform; deactivation refuses the member's cookie and API key on the next request
- [X] T009 Daily job: expiry, deletion after 30 days

## Phase 2: Implementation

- [X] T010 DocType Clinic Staff Invite (`direct`, no clinic DocPerm), classified in `hooks_parts/staff.py`
- [X] T011 `clinic_network/staff.py`: endpoints, assignable roles, accept, audit, request check, daily job
- [X] T012 `provisioning.activate` hands unknown tokens to `staff.accept`
- [X] T013 Audit action `staff` (`audit.ACTIONS`, Clinic Audit Log options)
- [X] T014 Hooks: `auth_hooks`, daily job, `clinic_scope`

## Phase 2b: Review of PR #17 (`reviews/pr17-staff-invites-review.md`)

- [X] T017 [R1] Tests first, then: acceptance needs an active Clinic Admin sender; deactivation and removing Clinic Admin revoke the sender's pending invites (audited)
- [X] T018 [S1] Tests first, then: one whole address (no lists, `fullmatch`)
- [X] T019 [S2] Tests first, then: reset key cleared on deactivation; `before_job` refuses jobs of disabled members; open sockets recorded as a known limit
- [X] T020 [S3] Tests first, then: last-admin check under the Clinic Account lock, locking read of admins
- [X] T021 Nits: role-profile members refused in `set_roles`; OAuth wording in the contract

## Phase 2c: Second review of PR #17 (`reviews/wave2-batch-b-review.md`, "#17")

- [X] T022 [Important] Tests first, then: a member's User document shared only with themselves; deactivation removes other shares and API keys; only the member or an unrestricted user sets the password or re-enables
- [X] T023 [Medium] Tests first, then: primary contact not demoted or deactivated here; alerted of admin changes
- [X] T024 [Medium] Tests first, then: mail cap per clinic and address plus a site ceiling, checked before the token changes
- [X] T025 Nits: masked invitee addresses in audit rows; inviter name validated; card deviation recorded; lock tested from a second connection; platform-role holders not staff

## Phase 2d: Re-check of PR #17 at `c1800f6` (`reviews/pr17-staff-invites-review.md`)

- [X] T026 [S4] Tests first, then: a refused job queues a Clinic Audit Log row for the member's clinic (method name, no arguments)
- [X] T027 [S5] Tests first, then: `accept` locks the Clinic Account row before the invite row (one lock order with `deactivate` and `set_roles`)
- [X] T028 Nit, tests first, then: mail counters are incremented first and the cap decided on their new values; a refused send is undone

## Phase 2e: Review after #23: deactivation commits part-way

- [X] T029 Tests first, then: `deactivate` ends sessions with `sessions.end_sessions` (no commit part-way; a later failure rolls back the sessions too); the purge's sign-out of the primary contact likewise (`test_purge`'s expected failure becomes a test)
- [X] T031 Tests first (with `frappe.local.login_manager` set, as in a request), then: sessions end before the User is saved, so Frappe's sign-out on disable finds none and commits nothing (CI at `009609e`)

## Phase 2f: Review of #23 (`reviews/pr23-staff-invites-recheck-review.md`)

- [X] T030 The race test asserts both counters around a refused send (no patch of a call the code no longer makes); tests first, then: invite and mail counters counted in one Redis script that keeps an expiry on each

## Phase 2g: Held clinic domains (after #19, specs/003)

- [X] T032 Tests first, then: `invite` and `resend_invite` to an address on a held clinic domain (`passwords.held_domain`) store no token (a token stored before the hold is cleared, also past the mail cap) and send nothing, no link and no notice; the response, invite and audit row are as for any other address, and the send is counted on the mail counters like any other

## Phase 3: Checks

- [X] T015 ruff, ruff format, import-linter, Semgrep (architecture and Frappe rules)
- [X] T016 `test_staff`, `test_provisioning`, `test_provisioning_e2e`, `test_audit`, `test_classification` on the dev bench; CI for the full suite
