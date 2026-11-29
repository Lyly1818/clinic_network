---

description: "Task list for Subscription Billing (Wave 2, batch A, card A2)"
---

# Tasks: Subscription Billing

**Input**: [spec.md](spec.md), [plan.md](plan.md), [data-model.md](data-model.md),
[contracts/billing.md](contracts/billing.md)

**Tests**: Required (constitution V; card A2 "money paths are security-sensitive"): webhook
signature, replay, dedup, ordering and isolation tests are written first and must fail before the
implementation.

## Format: `[ID] [P?] [Story] Description`

---

## Phase 1: Contract

- [X] T001 Write the billing contract in `specs/004-billing/contracts/billing.md`

## Phase 2: Tests first (must fail)

- [X] T002 [US2] Signature: valid accepted; missing, malformed, wrong secret, tampered body, expired and future timestamps, no configured secret refused, in `clinic_network/tests/test_billing.py`
- [X] T003 [US2] Dedup and replay: same event id twice changes nothing and records one row; through the real endpoint, replay of a captured request is a duplicate and an expired one is refused
- [X] T004 [US2] Ordering: stale failure after a newer success leaves the clinic Active; same-second tie; failure for a paid invoice
- [X] T005 [US2] Rejections: amount, currency, invoice of another clinic, unknown customer, unknown type; clinic from payload, not host
- [X] T006 [US1] Setup: listener queues setup after commit; Customer, `Clinic Account.customer`, Subscription, plan and price; trial length = `trial_days`; idempotent; nothing when disabled; Active account invoiced at once
- [X] T007 [US3] Phase 2 path: failure → Past due → grace → Suspended (export allowed) → payment method attached → charge → success → Active
- [X] T008 [US4] Isolation: every harness path to platform invoices, subscriptions, customers, payment entries and billing records refused for clinic staff and admins of both clinics
- [X] T009 [US4] Clinic admin endpoints: own invoices only, allow-listed fields, company never from arguments, non-admin / other clinic / platform user / Guest refused; cancel needs the acknowledgement, records source Clinic, stops the Subscription

## Phase 3: Implementation

- [X] T010 DocTypes Clinic Billing Settings, Clinic Billing Profile, Clinic Billing Event
- [X] T011 `billing/gateway.py`: interface, event, test double with Stripe-like signing
- [X] T012 `billing/__init__.py`: settings, plan, setup, charge, apply_event, listeners, daily
- [X] T013 `billing/webhook.py`, `billing/portal.py`, Desk page `clinic-billing`
- [X] T014 `hooks_parts/billing.py`: scope, doc_events, scheduler

## Phase 4: Checks

- [X] T015 Full app suite, ruff, import-linter, Semgrep (ours and Frappe's)
- [X] T016 PR with spec sections and "Decisions for you"

## Phase 5: Review fixes (independent security review of PR #4)

- [X] T017 Trial as a future start date (no ERPNext trial fields); test of three periods and a reactivation; never a past start
- [X] T018 Cancelled clinics never charged; daily reconciliation of Subscription and lifecycle both ways; refuse enabling with `cancel_after_grace`
- [X] T019 Active only when no platform invoice is unpaid; payment dedup scoped to the platform's entry for this Customer and invoice
- [X] T020 Clinic Account refused for the platform Company; settings checks (accounts, tax template, two-decimal currency, Test gateway on production)
- [X] T021 Webhook: bytes comparison, id length cap, one generic message; one lock order; `_system` refuses signed-in requests

## Phase 6: Second review (after PR #4 merged; branch `004-billing-fixes`)

- [X] T022 Reactivation creates a new Subscription (ERPNext's restart never invoices again); test runs 3 periods, cancel, reactivate, 2 more
- [X] T023 Savepoint rollback drops after-commit jobs queued inside it; daily commits per clinic
- [X] T024 Charge attempts count distinct failed payments; integer-only amounts; `queue_charge` skips non-billed clinics; gateway customer idempotency key
- [X] T025 Tests: ordering on an unpaid invoice; a real Guest webhook request changes the clinic's status

## Phase 7: Re-review of PR #6

- [X] T026 R1: a failure is stale only if its own invoice is paid; times only pick the shown status; test of two invoices charged together
- [X] T027 R2: locking reads after the locks; daily makes paid-up Past due/Suspended clinics Active (settled since `past_due_since`); test of two concurrent webhook requests
- [X] T028 S1 unbooked money flagged in Error Log; S2 cancelled-Subscription debt left out of open invoices and charging; S3 TODO for #7; S4 Subscription Settings refuses `cancel_after_grace`

## Phase 8: Adopt `transaction.atomic` (after #7; branch `004-billing-atomic`)

- [X] T029 Tests first: webhook retries `TransactionLost`; listener steps re-raise it; the daily job goes on after a rolled-back loss and stops otherwise; a failed listener step drops its after-commit job and realtime message
- [X] T030 Replace billing's own `_savepoint` with `transaction.atomic` in listener, daily and webhook steps
- [X] T031 Review of #10: restore five #6 tests cut by an edit; `transaction.atomic` rolls back in full an inner loss from a doc event once outside it, so one clinic's deadlocked listener doesn't stop the daily runs (real-rollback test for `lifecycle._isolated` and `billing._daily_step`); docstrings: a lock wait timeout doesn't lose the transaction
