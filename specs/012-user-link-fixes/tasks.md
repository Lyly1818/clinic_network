---

description: "Task list for the Wave 1 user-link fixes (password reset, Link-to-User probing)"
---

# Tasks: Password reset on the clinic's address, and no user probing through links

**Input**: [spec.md](spec.md), [plan.md](plan.md)

**Tests**: Required (constitution V): tenancy and permissions. Written first and seen failing.

## Phase 1: Tests first (must fail)

- [X] T001 [US1] `tests/test_passwords.py`: reset link host for Clinic A staff, Clinic A portal client, platform user; scheme and port kept
- [X] T002 [US1] End to end: Forgot Password on each host returns one answer for A's staff, B's staff, a platform user and a nonexistent email
- [X] T003 [US1] End to end: update with the key on Clinic A's host succeeds and signs in; on Clinic B's and the platform host it answers 410, keeps the old password and the key, and logs no session out
- [X] T003a [US1] End to end: a reset asked for on Clinic A's address still links Clinic B's member to Clinic B; Marley's "Invite as User" welcome link points to the clinic
- [X] T004 [US2] `tests/test_user_links.py`: Clinical Note and ToDo probes from Clinic A for B's staff, a nonexistent user (same error, same message) and A's staff/client (allowed)
- [X] T005 [US2] Unchanged foreign value saves; child-table and Dynamic Link values checked; platform user and Administrator unaffected
- [X] T006 [US2] Enumerate from metadata every DocType with a Link-to-User field (child tables included) the clinic staff roles can create; each refuses the probe
- [X] T006a [US2] End to end: Assign To (one and many) and Share (add, set permission) give one answer for B's staff, a platform user and nobody; A's staff allowed

## Phase 2: Implementation

- [X] T007 [US1] `tenancy.sign_in_refusal(user, host)`
- [X] T008 [US1] `passwords.py`: `clinic_reset_link`, `ClinicUserMixin._reset_password`, `update_password` override; `hooks_parts/passwords.py`
- [X] T009 [US2] `user_links.py`: `has_permission`, `check_users` and the four endpoint overrides; `hooks_parts/user_links.py`

## Phase 3: Checks

- [X] T010 Full app suite, ruff, import-linter, Semgrep
- [X] T011 Hand-over note for PR #5 (`_send_activation` can use `user._reset_password()` directly)

## Phase 4: Review of #11 (cb75120)

- [X] T012 R1 tests: explicit foreign `company` (Clinical Note, ToDo) and a save of Clinic B's note give one answer for B's staff, B's client and nobody
- [X] T013 R1: check against the member's own clinic only; "unchanged" only on a record the member can read
- [X] T014 R2 tests: platform subdomain only (never the clinic's own domain, even TLS Active); no platform domain or subdomain → upstream link; guest can't pick the clinic
- [X] T015 R2: `platform_domain`, `platform_subdomain`; request-clinic fallback only for a signed-in requester
- [X] T016 S1: provisioning's `url_scheme`, else https (never the site's http default); rebased on #5, reusing `domains.platform_domain`/`platform_label`/`settings`
- [X] T017 S3: `share.add` drops request `flags`; S7: `set_permission` with a falsy value needs no check; S5: `test_hooks_parts` fails on an override key in two parts
- [X] T018 Rebased on #5 (495ddbf): one shared refusal (`user_links.refuse`) for the generic and the practitioner `user_id` guard; #5's "refusals look alike" test passes
