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
