# Feature Specification: Subscription Billing ($25 per clinic per month)

**Feature Branch**: `004-billing`

**Created**: 2026-11-28

**Status**: Draft

**Input**: Wave 2 task card A2 (`wave2/task-cards.md`): "A platform Company invoices each clinic
as an ERPNext Customer through ERPNext Subscription: one flat plan, $25/month per clinic, no
per-provider charge. Payment gateway behind an adapter; verified, deduplicated and ordered
webhooks drive the lifecycle."

Source spec sections: 1 (Assumptions: $25 per clinic per month, no per-provider charge), 3.5
(Billing: "A platform Company in the same site invoices each clinic as a Customer through ERPNext
Subscription and a payment gateway"), 3.6 (subscription lifecycle), 8 (Platform billing; rules for
every adapter: background jobs, webhooks verify signatures, are idempotent and resolve the clinic
from the payload, a mock provider for tests and staging), 12 Phase 2 ("A failed payment moves the
clinic through Past due to Suspended, with export still available").

Builds on [the lifecycle contract](../002-clinic-account-lifecycle/contracts/lifecycle.md). The
contract of this feature: [contracts/billing.md](contracts/billing.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Every new clinic is billed $25 a month by the platform, after its trial (Priority: P1)

When a clinic signs up, the platform Company gets a Customer for it and an ERPNext Subscription on
one flat plan ($25 per month, no per-provider charge). The trial in ERPNext is exactly as long as
the lifecycle's trial, so the first invoice falls on the day the lifecycle ends the trial.
Provisioning knows nothing about billing: billing reacts to the lifecycle's `Signup` event.

**Why this priority**: without it there is no revenue, and a trial that disagrees with the
lifecycle would invoice a clinic that is still in trial, or never invoice it.

**Independent Test**: enable billing, insert a Clinic Account, run the setup job; check the
Customer, the Clinic Account's `customer`, the Subscription's plan, price, company, party and
trial dates.

**Acceptance Scenarios**:

1. **Given** billing is enabled, **When** a Clinic Account is created (lifecycle event with source
   `Signup`), **Then** a setup job is queued to run after the signup commits, and it creates one
   Customer owned by the platform Company, sets `Clinic Account.customer`, and creates one
   Subscription for that Customer on the platform plan.
2. **Given** `Clinic Lifecycle Settings.trial_days` = N and a clinic in Trial, **When** its
   Subscription is created, **Then** it starts on `trial_ends_on` (N days after signup), nothing is
   invoiced before, and the first invoice is dated `trial_ends_on`; every later month is invoiced
   too, also after a reactivation.
3. **Given** a clinic created directly in Active, **When** its Subscription is created, **Then**
   it has no trial and the first month is invoiced at once.
4. **Given** the setup job ran already, **When** it runs again (retry, daily reconciliation),
   **Then** nothing is duplicated.
5. **Given** billing isn't enabled (no platform Company set), **When** a clinic signs up, **Then**
   signup works and nothing billing-related is created.
6. **Given** the plan, **When** an invoice is generated, **Then** it is one line of $25 for the
   month, whatever the clinic's number of providers.

---

### User Story 2 - Payment results reach the lifecycle only through verified, deduplicated, ordered webhooks (Priority: P1)

The gateway reports each payment's outcome by webhook. A webhook is accepted only with a valid
signature over the exact body, inside a short time window; each gateway event is applied at most
once; and an event older than the last one applied to that clinic doesn't change the clinic's
status. The clinic is found from the payload (gateway customer and invoice), never from the
request's host.

**Why this priority**: a forged or replayed "payment failed" could suspend a paying clinic and cut
it off from its records; a forged "succeeded" gives the service away. Gateways deliver events
late, twice and out of order.

**Independent Test**: send signed, unsigned, mis-signed, expired, replayed, duplicate and
out-of-order events through the real `/api/method/...` endpoint and through the processing
function; check the clinic's status and the recorded outcome each time.

**Acceptance Scenarios**:

1. **Given** an Active clinic, **When** a validly signed `payment.failed` for its invoice arrives,
   **Then** the clinic is Past due (through `lifecycle.payment_failed`).
2. **Given** a Past due clinic, **When** a signed `payment.succeeded` for its invoice arrives with
   the invoice's amount and currency, **Then** a Payment Entry is submitted against the invoice and
   the clinic is Active (through `lifecycle.payment_succeeded`).
3. **Given** any webhook with no signature, a wrong signature, a signature made with another
   secret, a body changed after signing, or a timestamp outside the tolerance, **Then** it is
   refused (HTTP 401), nothing is recorded and no status changes.
4. **Given** the site has no webhook secret configured, **When** any webhook arrives, **Then** it
   is refused (fail closed).
5. **Given** an event already processed, **When** the same event id arrives again (gateway retry
   or replay inside the window), **Then** nothing changes and the response says it's a duplicate.
6. **Given** a `payment.succeeded` at time t2 was applied, **When** a `payment.failed` with t1 < t2
   arrives, **Then** the clinic stays Active and the event is recorded as stale.
7. **Given** a `payment.failed` for an invoice that is already paid, **Then** the clinic's status
   doesn't change.
8. **Given** a `payment.succeeded` whose amount or currency doesn't match the invoice, or names an
   invoice of another clinic or a customer that isn't a clinic, **Then** it is rejected: no payment
   is booked and no status changes.
9. **Given** a webhook sent to a clinic's own domain, **Then** the clinic is still taken from the
   payload; the host plays no part.
10. **Given** a `payment.succeeded` for a Cancelled clinic, **Then** the payment is booked but the
    clinic isn't reactivated (a person's decision, lifecycle contract).

---

### User Story 3 - Unpaid clinics go through Past due to Suspended, keep their export, and come back on payment (Priority: P1)

Spec 12 Phase 2, end to end: a failed payment moves the clinic to Past due, the grace period runs
out and the daily job suspends it, export is still allowed, and a later payment makes it Active
again.

**Independent Test**: the full path with the gateway test double, real webhooks and the
lifecycle's daily job under frozen time.

**Acceptance Scenarios**:

1. **Given** an Active clinic with a monthly invoice, **When** the charge fails, **Then** it is
   Past due; after `grace_days` the daily job suspends it; `lifecycle.can(company, "export")` is
   still True; **When** the clinic adds a payment method, **Then** its unpaid invoices are charged
   again, and on `payment.succeeded` it is Active.

---

### User Story 4 - A clinic admin sees only its own invoices and can cancel its own subscription (Priority: P1)

A clinic admin sees its clinic's invoices from the platform (number, period, amount, outstanding,
status) and its payment status, and can cancel the subscription after a confirmation that states
the 90-day export window. No clinic member can see another clinic's invoices or any other
platform invoice; billing records are platform-scoped.

**Why this priority**: platform invoices name every clinic; one clinic reading another's billing is
a confidentiality breach and a lead for competitors.

**Independent Test**: two clinics with invoices; every Desk/API access path for each billing record
as staff and admin of each clinic; the clinic billing endpoints with the company named in the
arguments, on the clinic's host and on another clinic's host.

**Acceptance Scenarios**:

1. **Given** clinic A's admin on clinic A's address, **When** they open the billing overview,
   **Then** they see A's invoices (allow-listed fields only) and A's payment status, and nothing of
   B or of other platform invoices.
2. **Given** any member of clinic A, **When** they try to list, open, count, search, report or
   print a Sales Invoice, Subscription, Customer or Payment Entry of the platform Company, or any
   Clinic Billing record, through Desk or the API, **Then** every path is refused.
3. **Given** clinic A's staff member who isn't an admin, **When** they call the billing overview
   or cancel, **Then** they are refused.
4. **Given** clinic A's admin, **When** they cancel without confirming the export window, **Then**
   nothing happens and they're told the 90-day window; **When** they confirm, **Then** the clinic
   is Cancelled through `lifecycle.cancel` with source `Clinic`, and the Subscription stops
   invoicing.
5. **Given** a platform user (not a clinic member) or a Guest, **When** they call the clinic
   billing endpoints, **Then** they are refused.
6. **Given** any clinic, **When** it is Cancelled from any source, **Then** its Subscription is
   cancelled; **When** a person reactivates it, **Then** a new Subscription starts from that day
   and keeps invoicing every month.

### Edge Cases

- Two webhooks for one clinic at the same time: the clinic's billing profile row is locked while
  an event is applied, so they are ordered and deduplicated one after the other.
- Two events with the same gateway timestamp: a success outranks a failure.
- A webhook whose processing fails unexpectedly: the request returns 500, the transaction (event
  row included) rolls back, and the gateway's retry processes it again.
- The gateway customer is created by a background job after commit (an external call); until it
  exists, invoices are queued for charging but the charge waits for the customer.
- A clinic whose first invoice is still being charged on `trial_ends_on` can show Past due for a
  few hours, because the lifecycle ends the trial independently (see "Decisions for you").
- Unknown event types are recorded as ignored and answered 200, so the gateway stops retrying.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: A single **Clinic Billing Settings** names the platform Company (never a clinic),
  the price (default 25), the currency (default USD), the gateway and optional tax template and
  deposit account; enabling it creates the subscription item and the one Subscription Plan.
- **FR-002**: Billing listens to Clinic Lifecycle Event (`after_insert`) and queues
  `setup_clinic` after commit for a new account; `setup_clinic` is idempotent and creates the
  Customer (platform Company), sets `Clinic Account.customer`, creates the Subscription and the
  Clinic Billing Profile, then the gateway customer.
- **FR-003**: Trial: the Subscription's `start_date` is `trial_ends_on` (a future start), not
  ERPNext's trial fields: once `trial_period_end` is set, ERPNext's `get_current_invoice_start`
  returns `trial_period_end + 1` for every period and only one invoice is ever generated. A
  Subscription never starts in the past (a late setup bills from today).
- **FR-004**: A submitted Sales Invoice of the platform Company for a clinic's Customer is charged
  through the gateway adapter by a background job after commit, with the invoice as idempotency
  key. Results arrive only by webhook.
- **FR-005**: The gateway sits behind an adapter interface (`create_customer`,
  `payment_method_url`, `charge`, `parse_webhook`). Only a test double ships; it makes no network
  call. Secrets come from site config, never the database or the repository.
- **FR-006**: Webhooks: signature (HMAC-SHA256 over `timestamp.body`, constant-time compare),
  timestamp tolerance (default 300 s), dedup by gateway event id (primary key of Clinic Billing
  Event), per-clinic ordering by (gateway time, success over failure), amount/currency/ownership
  checks, clinic from the payload. Outcomes recorded in an append-only Clinic Billing Event.
- **FR-007**: Status changes only through `lifecycle.payment_succeeded`, `payment_failed` and
  `cancel`; billing never edits lifecycle fields.
- **FR-008**: A clinic admin endpoint returns the caller's own clinic's invoices (field
  allow-list) and payment status; the clinic is `api.current_clinic()`, never an argument. A
  cancel endpoint requires the export-window acknowledgement and records source `Clinic`.
- **FR-009**: The three new DocTypes are classified `platform` in `hooks_parts/billing.py`.
- **FR-010**: A daily reconciliation creates any missing billing setup (a lost job, billing
  enabled after clinics existed) and keeps each Subscription in step with the lifecycle in both
  directions (billed clinic → running; Cancelled/Archived → cancelled).
- **FR-011**: Only billed clinics (Trial, Active, Past due, Suspended) are ever charged; a
  Cancelled clinic adding a card is not charged its old invoices.
- **FR-012**: A payment makes the clinic Active only when none of its platform invoices is still
  unpaid.
- **FR-013**: A payment counts as booked only by a platform Payment Entry for the clinic's
  Customer that references that invoice; the same gateway payment booked against another invoice
  is rejected.
- **FR-014**: Billing can't be enabled while `Subscription Settings.cancel_after_grace` is on, with
  a currency that hasn't two decimals, with accounts or a tax template of another Company, or with
  the Test gateway on a production site. The platform Company can never get a Clinic Account.
- **FR-015**: Webhook hardening: signatures compared as bytes, event ids capped at 100 characters,
  one generic rejection message.

### Key Entities

- **Clinic Billing Settings** (single, platform), **Clinic Billing Profile** (one per clinic,
  platform), **Clinic Billing Event** (append-only, platform). See [data-model.md](data-model.md).
- Upstream: Customer, Subscription, Subscription Plan, Item, Sales Invoice, Payment Entry, all
  owned by the platform Company.

## Success Criteria *(mandatory)*

- **SC-001**: Every webhook security test passes: unsigned, mis-signed, tampered, expired,
  replayed, duplicate, out-of-order, mismatched amount, wrong clinic.
- **SC-002**: The Phase 2 path (failed → Past due → Suspended with export → paid → Active) passes
  end to end with the test double.
- **SC-003**: No clinic member reaches any platform billing record through any probe of the
  isolation harness; a clinic admin sees exactly its own invoices.
- **SC-004**: The app's full suite, ruff, import-linter and Semgrep pass in CI.

## Assumptions

- A clinic admin is a member of the clinic who holds the **Clinic Admin** role or is the Clinic
  Account's `primary_contact` (provisioning creates that user; see "Decisions for you").
- One gateway at a time for the platform; per-clinic gateways (spec 8, client payments) are
  Phase 5 and out of scope.
- The gateway owns retries of a failed charge; billing also re-charges unpaid invoices when a
  payment method is added.
