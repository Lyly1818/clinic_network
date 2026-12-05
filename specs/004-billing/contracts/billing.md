# Contract: Subscription billing (`clinic_network.billing`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5 (Billing), 3.6,
8 (Platform billing; rules for every adapter), 12 Phase 2. Builds on the
[lifecycle contract](../../002-clinic-account-lifecycle/contracts/lifecycle.md): billing changes a
clinic's status only through `lifecycle.payment_succeeded`, `payment_failed` and `cancel`.

## Money flow

```text
Clinic Account inserted ──(lifecycle event, source Signup)──▶ billing.on_lifecycle_event
        │ enqueue after commit
        ▼
billing.setup_clinic(company)       Customer (platform Company) · Clinic Account.customer
                                    Subscription (plan, start = trial_ends_on) · Clinic Billing Profile
        │ enqueue after commit
        ▼
billing.ensure_gateway_customer      adapter.create_customer → profile.gateway_customer

ERPNext Process Subscription ─▶ Sales Invoice (platform Company, clinic's Customer) submitted
        │ doc_events on_submit → enqueue after commit
        ▼
billing.charge_invoice(invoice)      adapter.charge(idempotency_key="invoice:<name>", payment_method_secret)
                                     → Charge(payment, event): an outcome known at once is applied
                                       like its webhook (same event id)

Gateway ──POST──▶ /api/method/clinic_network.billing.webhook.receive
        │ adapter.parse_webhook: signature + timestamp tolerance (else 401)
        ▼
billing.apply_event(event)           dedup (event id) · lock profile · ownership, amount, currency
                                     · Payment Entry · ordering · lifecycle.payment_* · Clinic Billing Event
```

## Plans (A1a, specs/034-solo-plans)

- Clinic Billing Settings holds one Clinic Billing Plan row per plan (Profile, Practice, Clinic),
  seeded by `billing.ensure_plans_seeded()` on install and migrate and by the patch
  `v2_0.billing_plans`. `billing.ensure_plans(s)` keeps one Subscription Plan per paid row; the
  Clinic row keeps "Clinic Network Monthly".
- A clinic's row is `Clinic Account.plan_code`. Its Customer's currency and its Subscription's plan
  come from that row; the old `monthly_price`, `plan` and `currency` on the settings are read only
  when the account has no `plan_code` (before the patch).
- `billing.billed(company)`: a billed status **and** a paid plan (an empty `plan_code` counts as
  paid). Every entry point in the money flow below checks it, so a clinic on the free Profile
  plan gets no Customer, Subscription, profile or gateway customer, and is never charged. The
  daily job cancels a running Subscription of a clinic that isn't billed.
- The lifecycle ignores payment on a free plan: no trial end, grace or suspension, and
  `payment_failed` does nothing. A new account's trial is its plan row's `trial_days`.
- **Changing plan (A1b, `specs/034-solo-plans/a1b-change-plan.md`):** `portal.change_plan(plan_code)`
  for the clinic's admin. Up is at once; down waits for the last day of the paid period
  (`pending_plan_code`, `plan_changes_on`, applied by `plan_change.daily`); a move to a free plan
  from Trial, Past due or Suspended is at once and makes the clinic Active. `billing.sync_plan`
  (queued after commit, and the daily repair) makes the Subscription follow: cancelled on a free
  plan, set up when missing, switched to the row's plan from its next invoice.

## Gateway adapter (`clinic_network.billing.gateway`)

```python
class Gateway:                      # one per payment provider
	name: str
	def create_customer(self, *, reference: str, name: str, email: str | None) -> str
	HEADER: str                     # the header its webhooks are signed in
	needs_payment_method: bool      # True: charged only with a stored payment method (Paystack)
	def payment_method_url(self, *, customer: str, return_url: str, currency: str | None) -> str
	def charge(self, *, customer: str, amount: int, currency: str, reference: str,
	           idempotency_key: str, payment_method_secret: str | None) -> Charge
	def refund(self, *, payment: str, idempotency_key: str) -> None
	def parse_webhook(self, body: bytes, headers) -> GatewayEvent   # raises WebhookRejected

@dataclass(frozen=True)
class Charge:
	payment: str                   # gateway payment id
	event: GatewayEvent | None     # the outcome, when the gateway answers at once; else by webhook

@dataclass(frozen=True)
class GatewayEvent:
	id: str            # gateway event id: the dedup key
	type: str          # PAYMENT_SUCCEEDED | PAYMENT_FAILED | PAYMENT_METHOD_ATTACHED | other
	created: int       # gateway time, Unix seconds: the ordering key
	customer: str      # gateway customer id: how the clinic is found
	invoice: str | None   # our Sales Invoice name (sent as `reference` with the charge)
	payment: str | None   # gateway payment id
	amount: int | None    # minor units (cents)
	currency: str | None
	reason: str | None    # failure reason, for the record (no card data)
	payment_method: str | None        # attached: what charges the method again (stored encrypted)
	payment_method_label: str | None  # attached: e.g. "visa 4081"
	refund_payment: str | None        # a payment to give back once the event commits (a card check)
```

- `gateway.get(name)` returns the adapter by name (default: Clinic Billing Settings'). A clinic is
  charged through its profile's `gateway`, set when the profile is made from its **plan row's**
  `gateway`, else the settings'. Adapters: `TestGateway` ("Test": Stripe-like, no network calls,
  keeps charges and refunds in memory, builds signed webhooks for tests and staging with
  `TestGateway.signed(event_dict)` → `(body, headers)`) and `PaystackGateway` ("Paystack", A1d,
  below). Each is registered in `gateway.GATEWAYS` with `gateway.register`.
- Secrets come from site config only: `clinic_billing_webhook_secret` (Test),
  `paystack_secret_key` and `paystack_webhook_secret` (Paystack). With no secret, every webhook is
  refused.
- The webhook endpoint picks the adapter by signature header (`gateway.for_webhook`), among the
  gateways the settings use (their own and their plan rows'). No such header, or more than one
  adapter's: rejected (401).

### Paystack (`clinic_network.billing.paystack`, specs/034-solo-plans/a1d-paystack.md)

- **Card**: `payment_method_url` starts a card check (`POST /transaction/initialize`, card only,
  the smallest amount Paystack allows in the clinic's currency, metadata `purpose: card_check`).
  Its `charge.success` → `payment_method.attached` with the reusable authorization (code and
  email, JSON) as `payment_method` and `refund_payment` = the check's reference. A card that isn't
  reusable is not stored (`Ignored`); the check is refunded either way
  (`billing.refund_setup_charge`, queued after commit; `POST /refund`, a repeat counts as done).
- **Charge**: Charge Authorization with the stored card; reference `cn-` + a hash of the
  idempotency key; a duplicate reference reads the existing transaction (Verify). Paystack's
  `success`/`failed` answer is applied at once as the event `charge.<status>:<id>`, the id its
  webhook will carry. A Paystack clinic with no stored card is not charged.
- **Webhook**: `Paystack-Signature: t=<unix>,v1=<key id>:<hex>`,
  `v1 = HMAC-SHA512(signing secret, f"{t}." + body)`, any `v1` matching, `t` within
  `webhook_tolerance`. The legacy `x-paystack-signature` is not accepted. Event id
  `<event>:<data.id>`. `charge.success` → `payment.succeeded` (invoice from `metadata.invoice`),
  `charge.failed` → `payment.failed`; any other event keeps its name and is recorded `Ignored`.

### Test gateway signature (Stripe-like)

Header `Clinic-Billing-Signature: t=<unix seconds>,v1=<hex>` where
`v1 = HMAC-SHA256(secret, f"{t}.".encode() + body)`. Refused (`WebhookRejected`, HTTP 401) when
the header is missing or malformed, `v1` doesn't match (constant-time compare), or `|now − t|` >
`webhook_tolerance` (Clinic Billing Settings, default 300 s). Body: JSON
`{"id", "type", "created", "data": {"customer", "invoice", "payment", "amount", "currency", "reason"}}`.

## Webhook endpoint

`POST /api/method/clinic_network.billing.webhook.receive` (Guest; POST only).

| Result | HTTP | Recorded |
| --- | --- | --- |
| Bad or missing signature, expired timestamp, no secret configured, malformed body | 401 | nothing |
| Event id seen before | 200 `{"outcome": "Duplicate"}` | nothing new |
| Processed | 200 `{"outcome": <outcome>}` | one Clinic Billing Event |
| The database asks to restart the transaction (1020 record changed since the snapshot; a deadlock, which `transaction.atomic` reports as `TransactionLost`) | retried in a fresh transaction with the failed attempt's messages dropped, up to 3 attempts (not a 1205 lock wait timeout: it already waited ~50 s; the gateway retries the 500) | as above |
| Unexpected error | 500 | nothing (rolled back; the gateway retries) |

The clinic comes from the payload (`customer` → Clinic Billing Profile), never from the host.

## Applying an event (`billing.apply_event`)

Runs as a system user inside `api.cross_clinic("billing: verified payment webhook")`, after the
signature check (`_system` refuses to run in a signed-in user's request). In order:

1. **Dedup**: a Clinic Billing Event named `<gateway>:<event id>` exists → `Duplicate`.
2. **Clinic**: Clinic Billing Profile with that `gateway_customer`. None → `Ignored`. Locks, in
   the one order used everywhere: the Clinic Account row, then the profile row, so concurrent
   events for one clinic apply one after the other.
3. **Type**: `payment_method.attached` → the event's `payment_method` (Password field
   `gateway_payment_method`, encrypted) and `payment_method_label` stored,
   `payment_method_on_file = 1`, unpaid invoices queued for charging if the clinic is still
   billed → `Applied`; with no `payment_method` for a gateway that needs one → `Ignored`. Unknown
   type → `Ignored`.
4. **Invoice**: must be a submitted Sales Invoice of the platform Company for the profile's
   Customer. Otherwise → `Rejected`.
5. **Succeeded**: amount (minor units) and currency must equal the invoice's outstanding amount
   and currency, else `Rejected`. A Payment Entry is submitted against the invoice once: a
   platform Payment Entry for this Customer with that gateway payment id and a reference to this
   invoice means it's booked; one referencing another invoice → `Rejected`.
6. **Failed**: stale only if **its own invoice** is paid by now (read under the lock); a
   failure of an unpaid invoice always counts, whatever its time, so two invoices charged
   together where one succeeds and one fails leave the clinic Past due. A failure for an invoice
   of a cancelled Subscription (old debt) → `Ignored`.
7. **Result**: event times (`created`, success > failure at the same second) only decide which
   result the profile shows as `last_payment_status`. A success makes the clinic Active only
   when none of its open platform invoices is unpaid (read with a locking read); otherwise
   `Applied`, status unchanged. Then `payment_succeeded(company, reason)` or
   `payment_failed(company, reason)`. A success for a Cancelled/Archived clinic raises
   `IllegalTransition` in the lifecycle → `Ignored` (payment kept, no reactivation).
   All reads after the locks are locking reads (profile, invoice, open invoices): under
   repeatable read, a plain read would see the snapshot taken before a concurrent webhook paid.
8. One **Clinic Billing Event** row with the outcome. An event with `refund_payment` (not a
   duplicate) queues `billing.refund_setup_charge` after commit. A success recorded `Rejected` or `Ignored`
   (money moved but not booked: wrong amount, a cancelled clinic, another clinic's invoice) also
   raises an Error Log "Clinic billing: a gateway payment needs a person".

Outcomes: `Applied`, `Stale`, `Ignored`, `Rejected` (and `Duplicate`, not stored).

## Lifecycle listener (`billing.on_lifecycle_event`, doc_events after_insert)

| Event | Billing does |
| --- | --- |
| New account (`from_status` empty) | enqueue `setup_clinic(company)` after commit (if billing enabled) |
| → Cancelled | cancel the clinic's Subscription (stops invoicing) |
| Cancelled → a billed status (reactivated by a person) | enqueue `setup_clinic` after commit: a **new** Subscription from today (ERPNext's `restart_subscription` keeps `start_date`, so its next period ends before it starts and it never invoices again) |

Listeners never raise for a billing problem: a failure is logged (Error Log) and repaired by the
daily reconciliation, so billing can't block a signup or a cancellation.

## Clinic admin endpoints (`clinic_network.billing.portal`)

Clinic = `api.current_clinic()`; the caller must be a member of that clinic who holds `Clinic
Admin` or is the account's `primary_contact`. No argument names a clinic.

| Method | Returns / does |
| --- | --- |
| `overview()` (GET) | `status`, lifecycle `deadlines`, `payment_method_on_file`, `payment_method_label`, `last_payment_status`, `invoices`: `name, posting_date, from_date, to_date, grand_total, outstanding_amount, currency, status` |
| `payment_method_url()` (POST) | the gateway's hosted page to add a card |
| `cancel_terms()` (GET) | the confirmation text, stating the 90-day export window and its end date |
| `cancel_subscription(acknowledge_export_window)` (POST) | refuses unless acknowledged; `lifecycle.cancel(company, reason, "Clinic")` |

Desk page `clinic-billing` shows these.

## Scheduled

- `billing.daily` (daily): `setup_clinic` and `ensure_gateway_customer` for every billed clinic
  without a complete profile; then each Subscription is put in step with the lifecycle: a billed
  clinic whose Subscription is cancelled gets a new one (from `trial_ends_on` for a clinic still in
  Trial), a Cancelled/Archived clinic's running Subscription is cancelled. Each clinic's repair
  runs in its own savepoint and is **committed on its own** (scheduler only; tests replace
  `billing._commit`), so no row lock or gateway call is held across clinics.
- Then every Past due or Suspended clinic with no open unpaid platform invoice, whose latest
  invoice's last settlement (Payment Ledger row: payment or credit note) was **entered** (`creation`,
  not its possibly backdated `posting_date`) on or after the day it fell behind (`past_due_since`), is made
  Active through `lifecycle.payment_succeeded` (a payment booked by hand, no webhook). Right after a
  trial ends, before the first invoice exists, nothing happens.
- Every billing step runs in `clinic_network.transaction.atomic` (savepoint; on failure it also
  drops what the step queued for the commit: after-commit jobs, realtime messages, webhooks).
  Listener and daily steps never raise a billing failure, except `TransactionLost` (the database
  lost the transaction): a listener re-raises it (its caller's work is gone too); the daily job
  carries on with the next clinic when atomic() could roll back in full (`rolled_back`; each clinic
  commits on its own) and re-raises otherwise (a dead connection). A loss inside a listener (a doc
  event, where Frappe won't roll back) is rolled back in full by the `atomic` block outside it. After a lock wait timeout or a changed record only
  the statement failed, so it's logged like any other billing failure.
- Open invoices leave out those of a cancelled Subscription: a cancelled clinic's old debt
  neither blocks its reactivation nor is charged automatically (a person decides).
- Invoices themselves come from ERPNext's own Subscription processing. ERPNext's own
  `cancel_after_grace` must stay off (enabling billing refuses it).
- `queue_charge`, `charge_invoice` and the re-charge on `payment_method.attached` act only for
  billed clinics.
- Charge attempts: the idempotency key is `invoice:<name>:attempt-<n>`, n = the number of
  **distinct** failed gateway payments recorded for the invoice, so a repeated failure event for one
  charge never opens a second charge.
- `create_customer` takes `idempotency_key="customer:<company>"`.

## Guards

- Clinic Account `validate`: no account for the platform Company.
- Subscription Settings `validate`: `cancel_after_grace` can't be turned on while billing is enabled.
- Clinic Billing Settings: platform Company not a clinic; currency = the platform Company's, with
  two decimals; deposit account and tax template of the platform Company; enabling refused while
  `Subscription Settings.cancel_after_grace` is on, or with the Test gateway unless the site is a
  developer site, a test run or has `clinic_billing_allow_test_gateway` in its config (staging).
- Webhooks: signatures compared as bytes; event id ≤ 100 characters, other ids ≤ 140; every
  rejection answers the same "Webhook rejected" (401).
