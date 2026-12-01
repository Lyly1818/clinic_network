---

description: "Task list for Provisioning and subdomains (Wave 2, A1)"
---

# Tasks: Provisioning and subdomains

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md),
[contracts/provisioning.md](contracts/provisioning.md)

**Tests**: Required (constitution V): a public, unauthenticated surface that creates users,
Companies and domains. Tests first, failing before the implementation.

## Phase 1: Tests first (must fail)

- [X] T001 [US2] Slug rules: format, reserved, taken by a domain or a claimed signup, in `clinic_network/tests/test_provisioning.py`
- [X] T002 [US2] Signup as Guest: pending record and confirmation email only; identical response for existing users (notice instead of link); per-address cap; refused on a clinic host and when unconfigured
- [X] T003 [US2] Confirmation: wrong, reused and expired tokens; slug race; job queued once
- [X] T004 [US1] Job: Company, Clinic Account through the lifecycle (Trial, Signup, reason) before any clinic user; primary subdomain; Virtual and physical location; practitioner; admin roles without System Manager; data key works and fails for another clinic; existing Company never adopted
- [X] T005 [US3] Failure rolls everything back, marks Failed, logs, notifies Platform Admins; retry completes; second run is a no-op
- [X] T006 [US4] Domains: add/list/check/remove as Clinic Admin only, own clinic only; refused hosts; TXT check with fake resolver and another clinic's token; TLS adapter; primary switch; claim expiry; controller guards, in `clinic_network/tests/test_domains.py`
- [X] T007 [US1, US2] End to end with `Host` headers: signup, confirm, job, set password by the emailed link, sign in on the subdomain only; rate limit answers 429; signup refused on a clinic host, in `clinic_network/tests/test_provisioning_e2e.py`

## Phase 2: Implementation

- [X] T008 DocTypes Clinic Signup and Clinic Provisioning Settings; classify them `platform` in `hooks_parts/provisioning.py`
- [X] T009 Role Clinic Admin and Custom Field `is_virtual` on install and migrate
- [X] T010 `provisioning.py`: validation, signup, confirmation, job, retry, daily expiry
- [X] T011 `domains.py` and Clinic Domain controller guards; hourly job; TLS and DNS adapters
- [X] T012 Web pages `/clinic-signup` and `/clinic-signup-verify`

## Phase 3: Polish

- [X] T013 Ruff, import-linter, Semgrep (architecture and Frappe rules), full app suite
- [X] T014 PR with spec sections and "Decisions for you"

## Phase 4: After the security reviews

- [X] T015 Commit guard during the build; regional Custom Fields ahead for the countries open for signup; test that forces DDL
- [X] T016 Signup off by default, open countries, platform-wide caps (Held), IPv6 /64 limits, challenge hook, brand names, NFKC and mixed-script names, release and deletion of signups, re-queue of lost jobs
- [X] T017 Clinic Domain Claim (first to verify wins), caps, rate limit, job budget, daily re-check with grace period
- [X] T018 Healthcare Practitioner `user_id`: own clinic's staff only, one answer
- [X] T019 Activation link: single-use hashed token on the clinic's host that hands over to Frappe's set-password page (tests first)
- [X] T020 Re-review: practitioner guard without a company, permanent deletion of signups, resend activation, sticky commit guard, country re-checks and pinned conflict pairs, DNS outages not counted, domain immutable, attempt limit, bulk release
- [X] T021 Post-merge suggestions: activation token only on the platform subdomain and compared under the lock; `release_held` filters and a notice to released signers; unreachable DNS withdrawn after 14 days; Resend offered until a password exists; indexes on the token hashes
- [X] T022 Review of the follow-up: control lookup before counting a domain unreachable; a clinic's only domain is kept and reported; the notice says the DNS no longer answers; `release_held` needs a filter or `all=1`
- [X] T023 Token pages: `Referrer-Policy: no-referrer` and the token removed from the address bar (activation and confirmation pages)
- [X] T024 Review of #16: a clinic's only domain is withdrawn after 7 more days (with a platform subdomain in its place); bulk release as a background job in chunks; `ip` filter validated; control lookup also asks a name outside the platform
- [X] T025 Bulk release and the domain jobs use `transaction.atomic()` (D12) instead of bare savepoints; a lost transaction costs one chunk or one domain
- [X] T026 Review of #19: no domain emails to mailboxes on a failing domain; set-password links, invitations and activation mail on hold from the first failed check (Clinic Reset Hold after withdrawal); sessions and API keys ended when an only domain's last days begin and at its withdrawal; a timeout never withdraws in the last days; neutral subdomain for reserved names; contact who left the clinic; token removed from the address before the site's head HTML
- [X] T027 Re-review of #19: every email to a suspect domain dropped at Email Queue; no sign-in link by email; hold kept when a failing domain is removed or verifies again after days; ended sessions removed from the cache again after commit; OAuth tokens revoked; sessions ended for a primary domain too; resolver errors count as no answer; no support grant approved without a platform subdomain
- [X] T028 Domains created by hand get a Verified claim (on save, and a patch for existing ones) with 14 days' notice; the record to publish never goes to a mailbox on the domain; cached sessions dropped by user
- [X] T029 Review at 8d6113f: the session cache is best effort (known sessions first, one HSCAN per clinic, never raises); a Pending claim becomes the claim of a domain then created by hand; Archived clinics left out; live check on removal during the notice; one answer for a held address in `activate` and `staff.accept`; the platform domain can't be changed under the clinics
- [X] T030 Follow-ups to #19: a clinic's only domain gets its platform subdomain on the first of its last 7 days; a record missing while a signup is released is logged as a failure; an email that loses some recipients names them in its `error` field; domain withdrawals end sessions through `sessions.end_sessions` (chunked, never raises for the cache)
- [X] T031 Review of #33: one rule for a clinic's platform subdomain (direct child of the platform domain) in `domains.platform_subdomain`; the note on an email that lost recipients gives a count and the domains, no addresses; the manual order for moving the platform domain is in the contract, with a test
 003-hold-clears-links
- [X] T032 Follow-up to #19 and #37: a domain that goes on hold cancels the links already sent to mailboxes on it (pending invites, activation links, set-password keys), at the first failed check and on every Clinic Reset Hold; the Platform Admins' notice gives the count (tests first, `tests/test_hold_clears_links.py`)

- [X] T032 Review of #34 (N6-S1): a name deeper under the platform domain is not another address of the clinic at a withdrawal (the failing domain gets its 7 days and a platform subdomain) and never becomes primary
main
