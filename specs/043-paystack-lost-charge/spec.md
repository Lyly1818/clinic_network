# 043: Paystack, re-read a lost charge answer

- Wave / app: Later list (not blocking a gate) / `clinic_network`.
- From: the A1d review, H1 "Later" (`reviews/cn-a1d-paystack-review.md`); A1d's "For a person"
  ([../034-solo-plans/a1d-paystack.md](../034-solo-plans/a1d-paystack.md)).
- Spec sections: 3.5 (platform billing), spec 8 "Platform billing" (adapter rules: idempotent, no
  double charge).
- Depends on: A1d (#71, merged).
- Paystack: Verify Transaction (`GET /transaction/verify/:reference`), read for A1d. HTTP is mocked
  in the tests; nothing calls the real Paystack.

## The problem

`charge_invoice` charges a saved card with Charge Authorization. Paystack answers at once, and
documents no failure webhook, so a **decline exists only in that answer**. A1d applies it after a
commit, with the webhook's retry; if it still can't be applied, or the job dies between Paystack's
answer and the commit, the answer is gone. An Error Log ("a charge's answer needs a person") is the
only trace, and only in the first case. The same holds for an answer Paystack gave as `pending`
whose outcome never came by webhook.

A repair can't just charge the invoice again: once a decline *has* been applied, the next attempt
gets a new reference (`invoice:<name>:attempt-<n>`, n = failures recorded), so a naive daily
"charge the unpaid invoices" would charge a declined card every day. The repair must only **read**
attempts that were started and never answered, which needs a record of the attempts started.

## Builds

1. **Clinic Billing Charge Attempt** (new DocType, `platform` scope; System Manager, Platform Admin
   and Platform Billing **read only**, changes tracked; nobody writes but billing's code). One row
   per charge attempt sent to a
   gateway that can be re-read (`can_verify`, Paystack):
   - name `<gateway>:<idempotency key>`, so a retried or concurrent job finds the same row;
   - `gateway`, `idempotency_key`, `company`, `invoice`, `gateway_customer`, `payment` (the
     gateway's reference, known before the call), `status`, `started_at`, `checked_at`, `detail`.
   - `status`: **Started** (sent, no answer applied yet), **Answered** (an event for its payment is
     recorded), **No charge** (the gateway has no transaction with its reference), **Needs a
     person** (see below).
2. **`charge_invoice`** records the attempt as Started and **commits before calling the gateway**
   (the job has only read so far), so the record survives whatever happens after the call. When the
   same attempt is sent again (a new card), the row is Started again **from that call** (its hour
   and its 3 days count from it), unless it is Answered. The Test gateway (no `can_verify`) records
   none.
3. **The gateway interface** (`gateway.py`):
   - `Gateway.can_verify` (False by default) and `payment_reference(idempotency_key)`: the payment
     reference a charge with this key gets.
   - `verify(*, customer, invoice, idempotency_key, payment) -> Verified(found, event)`: reads the attempt's
     transaction. `found` False: the gateway has none. `event`: its outcome as the webhook would
     report it (same event id), or None while it is still processing.
   - Paystack: `GET /transaction/verify/<reference>`; "Transaction reference not found" (400/404) is
     `found=False`; a transaction that isn't this clinic's charge of this invoice is refused, as in
     A1d's duplicate-reference path (`_check_ours`), as is a recorded reference this site wouldn't
     make for the key (a restore with another master key would otherwise read "not found" for a
     charged card). **Verify never charges.**
4. **The daily repair** (`billing.repair_lost_answers`, a `daily_long` job: each Verify may wait
   30 s for Paystack): for each Started
   attempt older than **1 hour** (so a running job and the webhook have had their chance):
   - an event for its payment (`payment.succeeded` / `payment.failed`, any outcome) is recorded:
     **Answered**, no call;
   - else Verify. A final answer is applied as the charge's answer is (commit first, the webhook's
     retry, the Error Log if it still fails) and the row is **Answered**; the event id is the
     webhook's, so a webhook arriving too is a duplicate;
   - no transaction: **No charge**, with an Error Log: the card was never charged, and the invoice
     stays unpaid until it is charged again (a new card) or paid by hand;
   - still processing, or the gateway can't be reached: left Started, read again tomorrow, until the
     attempt is **3 days** old: then **Needs a person**, with an Error Log naming the invoice and
     the payment;
   - a transaction that isn't this invoice's: **Needs a person** at once, with an Error Log.
   - Each attempt is committed on its own; one failing attempt is logged with its traceback and the
     others go on; an attempt that keeps failing goes to a person at 3 days.
5. **Schema**: the DocType JSON generated in developer mode; classified `platform` in
   `hooks_parts/billing.py`.

## Not changed

- No new charge, ever, from the repair. Retrying a declined invoice stays as it is (a new card, or
  a person).
- `clinic_network.api`; the webhook endpoint; A1d's event mapping; the Error Log at the time of the
  answer (still written: a person learns of it the same day).
- An attempt marked "No charge" isn't charged again by the repair: the invoice waits for the next
  charge (a new card queues the unpaid invoices), as before; the Error Log tells a person.
- Older, from A1d (review of 043, I1): when a decline's answer is lost and the clinic adds a new card
  before the repair applies it, the re-sent attempt reads the old decline (same reference) and the
  new card isn't charged. 043 shrinks this to at most a day; a fix is a separate task.

## Acceptance criteria

- [ ] A Paystack charge attempt is recorded, and committed, before Paystack is called; its
      `payment` is the reference sent. The Test gateway records none.
- [ ] A decline whose answer was lost is applied by the daily repair: the clinic moves to Past due,
      once; the repair only calls Verify (no Charge Authorization).
- [ ] A success whose answer was lost is booked once; its webhook arriving later is a duplicate.
- [ ] An attempt whose answer was applied is marked Answered without any call.
- [ ] An attempt younger than 1 hour isn't read.
- [ ] A transaction Paystack doesn't have: "No charge" and an Error Log, no call but Verify; sending
      the same attempt again makes it Started again, from the new call, with the same reference.
- [ ] A charge still processing after 3 days, a transaction that isn't this clinic's charge of this
      invoice, a recorded reference this site wouldn't make, or an attempt that keeps failing for 3
      days, goes to a person (Error Log) and isn't read again.
- [ ] Platform staff only read attempts (no create, edit or delete).
- [ ] No clinic member reaches a Clinic Billing Charge Attempt.
- [ ] Ruff, import-linter, Semgrep (the app's rules and Frappe's) pass.

## For a person

- Billing change: a person reviews before merge.
- After merge, with Paystack **test** keys (A1d's "For a person"): charge an invoice, then check the
  Clinic Billing Charge Attempt list shows it Answered after the next daily run.
- "Needs a person" rows: look the reference up in the Paystack dashboard, then book the payment by
  hand with the reference as the Payment Entry's reference number, or record the failure.
- Review: `reviews/cn-043-paystack-lost-charge-review-94cf45b.md` (M1, M2, L1–L4, nits and test gaps
  fixed; I1 is older, above).
