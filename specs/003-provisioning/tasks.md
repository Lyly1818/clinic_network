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
