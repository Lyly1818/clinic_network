# Implementation Plan: Subscription Billing

**Branch**: `004-billing` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

## Summary

A `clinic_network/billing/` package: settings and setup (`__init__.py`), the gateway adapter and
its test double (`gateway.py`), the webhook endpoint (`webhook.py`) and the clinic admin endpoints
(`portal.py`). ERPNext does the invoicing (Customer, Subscription, Sales Invoice, Payment Entry,
all in the platform Company); billing reacts to lifecycle events, charges submitted invoices, and
turns verified gateway webhooks into `lifecycle.payment_succeeded/failed`. Contract:
[contracts/billing.md](contracts/billing.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: MariaDB 11.8; three new DocTypes; no change to existing ones

**Testing**: `bench run-tests --app clinic_network` (`IntegrationTestCase`, `FrappeAPITestCase`
for real webhook requests), ruff, import-linter, Semgrep; CI is the source of truth

**Constraints**: `lifecycle.py`, provisioning, `api.py`, `classification.py` untouched; no network
calls; no secrets in the repo

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | ERPNext Subscription/Sales Invoice/Payment Entry used as is; one `doc_events` hook on Sales Invoice `on_submit` |
| II. Isolated by default | Pass | New DocTypes `platform`; platform billing records are `direct` records of the platform Company, which no clinic member matches; the clinic admin view reads its own Customer's invoices through an explicit field allow-list, clinic from `api.current_clinic()` |
| III. One public interface | Pass | `api.py` unchanged; billing imports `lifecycle` and `tenancy` inside clinic_network only |
| IV. Spanning clinics is explicit | Pass | Billing's system work (setup, charging, webhooks) runs inside `api.cross_clinic(reason)`, so each use is logged; no raw SQL |
| V. Test-first | Pass | Webhook security, ordering, isolation and lifecycle tests written first |
| VI. Least-invasive extension | Pass | New DocTypes and `doc_events`; no override |

## Design decisions

- **ERPNext owns invoicing, the gateway only collects.** Invoices, the ledger and the trial come
  from ERPNext Subscription (spec 3.5); the gateway charges each submitted invoice once (invoice
  name as idempotency key). This keeps accounting in ERPNext and makes the gateway swappable.
- **Webhooks are the only source of payment outcomes.** `charge()` returns a payment id; success
  or failure arrives by webhook, so a retried charge or a late result is handled by one path.
- **Dedup by primary key.** Clinic Billing Event is named `<gateway>:<event id>`; the profile row
  lock serialises a clinic's events, and the primary key catches any race left.
- **Ordering per clinic** on the gateway's own event time (not arrival time), success outranking
  failure at the same second. A stale success still books its payment (money received is a fact);
  only the status decision is skipped.
- **Setup after commit.** The listener only queues `setup_clinic` with `enqueue_after_commit`: it
  makes ERPNext documents and an external call, and must not save the Clinic Account inside the
  provisioning transaction that is still holding it. A daily reconciliation repairs anything
  missed, so billing can never block a signup.
- **System user for ERPNext's own checks.** ERPNext's accounting code checks the session user's
  permissions (`get_payment_entry`, invoice save during Subscription processing). Webhooks arrive
  as Guest and jobs run as their enqueuer, so billing runs that work as Administrator inside
  `api.cross_clinic(reason)` (logged), only after it has authorised the actor itself (a verified
  signature, its own queued job). No `ignore_permissions` on clinic data.
- **Clinic admin** = member of the clinic with role `Clinic Admin` or the account's
  `primary_contact` (provisioning owns the role; billing doesn't create it).
- **Trial as a future start date** (review finding 1): ERPNext's trial fields pin every period
  to `trial_period_end + 1` (`get_current_invoice_start`), so only one invoice would ever be
  generated. The Subscription starts on `trial_ends_on` instead and never in the past.
- **One lock order**: Clinic Account row, then the billing profile (webhook, setup, lifecycle).
- **Settings of its own** (Clinic Billing Settings), not fields on Clinic Lifecycle Settings,
  which belongs to the lifecycle.
- **Test double in the package, not only in tests** (spec 8: "a mock provider for tests and
  staging"). It never makes a network call and its webhooks need the site's secret.

## Project Structure

```text
clinic_network/
├── billing/
│   ├── __init__.py            # settings, setup_clinic, charge_invoice, apply_event, listeners, daily
│   ├── gateway.py             # Gateway interface, GatewayEvent, TestGateway, get()
│   ├── webhook.py             # receive() (Guest, POST)
│   └── portal.py              # clinic admin endpoints
├── hooks_parts/billing.py     # scope, doc_events, scheduler
├── clinic_network/doctype/
│   ├── clinic_billing_settings/
│   ├── clinic_billing_profile/
│   └── clinic_billing_event/
├── clinic_network/page/clinic_billing/   # Desk page for clinic admins
└── tests/test_billing.py
specs/004-billing/
```

## Complexity Tracking

None.
