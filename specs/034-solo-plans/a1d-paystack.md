# A1d: the Paystack gateway

- Wave / app: Wave 4 (Solo launch) / `clinic_network`. Last of the four A1 PRs (decided by a person
  2026-12-04), on top of A1c ([a1c-signup.md](a1c-signup.md)).
- Spec sections: 3.5 (platform billing), spec 8 "Platform billing" (adapter rules).
- Sources: the Solo Therapist Change Spec, Change 1 ("add Paystack as the ZAR provider behind the
  existing gateway interface ... Practice plans are charged to the therapist's saved card (Paystack
  charge authorization), triggered by the invoices the ERPNext Subscription creates"); the data
  model, "Gateway (review L10)"; `specs/004-billing/contracts/billing.md`.
- Paystack's documentation, read 2026-12-05: Webhooks (`Paystack-Signature`), Recurring Charges,
  Transaction API (Initialize, Verify, Charge Authorization), Customer API, Refund API, Errors.
- HTTP is mocked in the tests. A real check needs a person's Paystack **test** keys (below).

## How a Paystack clinic pays

1. **Customer.** `ensure_gateway_customer` creates a Paystack customer (`POST /customer`, the
   clinic's primary contact as email). Paystack needs an email: without one the job fails and the
   daily repair tries again.
2. **Card.** Paystack saves a card only after a first successful charge (local 2FA rules). The
   billing page's "add a card" link (`payment_method_url`) starts a **card check**: a transaction of
   the minimum Paystack recommends (ZAR 1.00; USD 2.00, NGN 50.00, GHS 0.10, KES 3.00), card only,
   returning to the billing page. Its `charge.success` webhook carries the card's
   `authorization`. If it is `reusable`, billing keeps `authorization_code` and the email it was
   made with (encrypted, Password field) and marks the card on file. **The card check is refunded**
   at once, by a job after the event commits.
3. **Invoices.** As today, each submitted platform invoice queues `charge_invoice`. For Paystack it
   calls Charge Authorization with the saved card. Paystack answers at once (`data.status`):
   `success` and `failed` are applied as events straight away (the same event ids as the webhook,
   so a later `charge.success` webhook is a duplicate); anything else waits for the webhook.
   Paystack documents no failure webhook, so the answer is the only failure signal: it is applied
   after a commit (the job's snapshot predates the call), with the webhook's retry, and an answer that
   still can't be applied leaves an Error Log for a person (kept through the job's rollback).
4. **Webhooks.** `Paystack-Signature: t=<unix>,v1=<key id>:<hex>` with
   `HMAC-SHA512(signing secret, "<t>." + raw body)`, any `v1` matching, `t` within the settings'
   tolerance (300 s). The legacy `x-paystack-signature` (no timestamp) is **not** accepted. Event ids
   are `<event>:<data.id>`, so Paystack's retries and resends are duplicates.

## Builds

1. `billing/paystack.py`: `PaystackGateway` (name `Paystack`), registered in `GATEWAYS`.
   - Secrets from site config only: `paystack_secret_key` (`sk_test_...`/`sk_live_...`) and
     `paystack_webhook_secret` (`whsec_...`). Missing → the call fails; a webhook is rejected (401).
   - Transaction references are made from our idempotency keys (`cn-` + an HMAC keyed from this
     site's master key, so another site on the same Paystack account never makes the same one;
     Paystack allows only letters, digits, `-`, `.`, `=`). A repeated reference (Paystack: duplicate)
     reads the existing transaction instead (Verify), booked only if it is this clinic's charge of
     this invoice, so a retried job never charges twice.
   - A gateway customer already held by another clinic (Paystack keeps one per email) isn't saved:
     an Error Log asks a person to give the clinic its own billing email.
   - A refused refund leaves an Error Log ("refund a card check by hand"); a repeated refund
     reference counts as done.
   - Events mapped: `charge.success` → `payment.succeeded` (invoice from `metadata.invoice`), or
     `payment_method.attached` for a card check; `charge.failed` (if Paystack sends it) →
     `payment.failed`; every other event keeps its Paystack name and is recorded as ignored.
2. **The gateway interface** (`gateway.py`):
   - `charge(..., payment_method_secret=None)` returns a `Charge(payment, event=None)`: the event, when the
     gateway already knows the outcome.
   - `payment_method_url(customer=, return_url=, currency=)`.
   - `refund(payment=, idempotency_key=)`.
   - `GatewayEvent` gains `payment_method`, `payment_method_label` and `refund_payment`.
   - Each adapter names its signature `HEADER`; the webhook endpoint picks the adapter by header
     among the gateways the settings use (their own and their plan rows').
3. **Billing**:
   - A new clinic's profile takes its gateway from its **plan row** (data model, L10), else the
     settings'. Existing profiles keep theirs.
   - `payment_method.attached` stores the event's `payment_method` (Password field
     `gateway_payment_method`) and its label (`payment_method_label`, e.g. "visa 4081"); a gateway
     that needs a stored method (Paystack) has none on file until one arrives.
   - `charge_invoice` passes the stored method, skips a Paystack clinic without one, and applies the
     charge's event once the job's own work is done.
   - `refund_payment` on any event queues `billing.refund_setup_charge` after commit.
4. **Schema** (exported by Frappe): `Paystack` added to the `gateway` options of Clinic Billing
   Settings and Clinic Billing Plan (the profile's `gateway` is Data); Clinic Billing Profile gains
   `gateway_payment_method` (Password, hidden) and `payment_method_label` (read-only).

## For a person

- **Paystack keys and dashboard**: put the test keys in site config, set the webhook URL
  (`/api/method/clinic_network.billing.webhook.receive`) and **generate a webhook signing secret**
  (Developers > API configuration). Then one real test-mode run: add a card, see the refund, charge
  an invoice.
- **Disputes** (`charge.dispute.*`) are recorded as ignored: nothing tells a person yet (Later).
- **Choosing Paystack** for a row or the settings is a person's setting, as is Practice's ZAR
  price. Outside developer and staging sites, enabling billing refuses the Test gateway on the
  settings and on every paid row.
- **Later**: a daily repair that re-reads a lost charge answer (Verify) without charging again.

## Acceptance criteria

- [x] A verified `charge.success` for an invoice books the payment; a forged, stale or unsigned one
      is rejected (401) with the same answer; a resend is a duplicate.
- [x] A card check stores the authorization (encrypted) and the label, marks the card on file,
      queues the unpaid invoices and queues the refund; a non-reusable card is not stored.
- [x] `charge_invoice` sends the saved card, amount in subunits, currency and a valid reference; a
      `failed` answer moves the clinic as a failed payment does; a `success` answer books it once
      even when the webhook arrives too; a duplicate reference reads the existing transaction.
- [x] A new clinic on a Paystack row gets a Paystack profile; the Test gateway keeps working.
- [x] Ruff, import-linter, Semgrep (the app's rules and Frappe's) pass.
