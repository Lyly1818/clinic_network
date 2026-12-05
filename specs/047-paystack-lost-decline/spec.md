# 047: Paystack, a lost decline doesn't block a new card

- Wave / app: Later list (not blocking a gate) / `clinic_network`.
- From: the review of 043, I1 (`reviews/cn-043-paystack-lost-charge-review-94cf45b.md`), older than
  043: A1d (`reviews/cn-a1d-paystack-review.md`, H1). Written into 043's "Not changed".
- Spec sections: 3.5 (platform billing), spec 8 "Platform billing" (adapter rules: idempotent, no
  double charge).
- Depends on: A1d (#71), 043 (#76), merged.
- Paystack: Charge Authorization and Verify Transaction, as A1d and 043 use them. HTTP is mocked in
  the tests; nothing calls the real Paystack.

## The problem

`charge_invoice` names an invoice's attempt `invoice:<name>:attempt-<n>`, n = the failures recorded
for it, and Paystack's reference is a keyed hash of that name. A retried job sends the same
reference, so Paystack refuses a second transaction ("duplicate"), and A1d reads the first one
instead. That is what keeps a card from being charged twice.

When a decline's answer is lost (the job died after Paystack answered), no failure is recorded, so n
doesn't move. If the clinic then adds a new card before 043's daily repair reads the attempt again,
the new card queues the invoice, and `charge_invoice` sends attempt-n again **with the new card and
the old reference**. Paystack answers "duplicate", the old card's decline is read and applied, and
the new card is **never charged**. The clinic is Past due with a working card on file, until a
person or another new card. 043 narrowed the window to at most a day; this closes it.

A fresh reference alone isn't safe: if the old attempt was still processing, or succeeded and its
answer was lost too, a fresh reference charges the invoice twice.

## Builds

1. **The card on each attempt.** Clinic Billing Charge Attempt gets `card`: a keyed hash of the
   saved payment method it was sent with (`crypto.derived_key("billing-card")`, HMAC-SHA256, 40 hex
   characters). Never the card or its authorization: the hash can't be turned back into either,
   and differs between sites. Set when the attempt is recorded and each time it is sent again.
   Paystack's saved payment method also names the card check that saved it (`card_check`, its
   reference; never sent with a charge), so **each card add** is told apart, even the same card
   added again, whose authorization Paystack may give again (review L2): a clinic that tops up and
   adds its declined card again is retrying on purpose.
2. **`charge_invoice`, before sending an attempt again with another card.** When attempt-n's row
   exists, isn't Answered, and its `card` isn't the current card's (or is empty: rows from before
   this change), the old attempt is read first with Verify (a GET, never a charge):
   - **declined**: the decline is applied as its answer would have been (043's `_apply_answer`:
     commit first, the webhook's retry, its event id), the row is Answered, and the invoice is
     charged with the new card as the **next** attempt (n + 1), so a **fresh reference**;
   - **succeeded**: the payment is booked, the row is Answered, and nothing more is charged (the
     invoice is paid);
   - **no transaction**: the old card was never charged; attempt-n is sent with the new card and
     its (unused) reference, as before;
   - **still processing**, or Paystack **can't be read**: nothing is charged; an Error Log tells a
     person that the new card wasn't charged and why. The row is left as it was, so the daily
     repair still reads it;
   - **not this clinic's charge of this invoice**, or a reference this site wouldn't make: the
     attempt goes to a person (043's rule), and nothing is charged.
3. **Unchanged for the same card add.** A retried or concurrent job with the same saved card sends
   the same reference and reads the first transaction (A1d). A declined card isn't charged again
   until a card is added again.
4. **The daily repair skips a row sent again since it was listed** (it reads the row again and
   checks its hour, review L3): a new card's call may be in flight, and reading it then could
   close it as "No charge" while the card is charged.
5. **The race of seconds is told** (review I1): when the transaction found for a re-sent reference
   was made with another card and declined, an Error Log says the new card wasn't charged.

## Not changed

- The daily repair (043) still never charges. It reads attempts as before, and records nothing about
  cards.
- An attempt Answered keeps its reference, whatever the card.
- `clinic_network.api`; the webhook endpoint; event mapping; the Test gateway (it records no
  attempts).
- When the old attempt is still processing or Paystack can't be read at the moment a new card is
  added, the new card isn't charged automatically: a person is told at once (Error Log), and
  adding the card again, or the next invoice, charges it. Charging it anyway could charge twice.
- A race of seconds remains: the old card's call still in flight (Paystack has no transaction yet)
  when the new card's job reads it. The new card then takes the same reference, Paystack keeps
  whichever call comes first, and the other reads that one's answer. Never two charges; when the
  old card's decline wins, an Error Log tells a person the new card wasn't charged.
- Saved cards from before 047 have no `card_check`; they work as before. No patch: `bench migrate`
  adds the `card` column, and an empty `card` means "read first". Run migrate before the workers
  restart (the usual `bench update` order): new code reads the column.

## Acceptance criteria

- [ ] A lost decline, then a new card: Verify reads the old attempt, its decline is applied once,
      and the new card is charged once with a **fresh** reference; the invoice is paid and the
      clinic Active.
- [ ] A lost success, then a new card: Verify books it, the new card isn't charged.
- [ ] An old attempt Paystack has no transaction for, then a new card: the new card is charged
      with attempt-n's reference, no second Verify.
- [ ] An old attempt still processing, or Paystack unreachable, then a new card: no charge, an Error
      Log naming the invoice, the row still Started for the repair.
- [ ] A transaction that isn't this invoice's: Needs a person, no charge.
- [ ] The same card sent again (a retried job): no Verify first, the same reference (A1d unchanged).
- [ ] The same card added again (a new card check) after a lost decline: read first, then charged
      with a fresh reference.
- [ ] A decline another writer recorded while the job read it: the new card is still charged; a
      decline that isn't counted: no charge, an Error Log.
- [ ] The daily repair doesn't read a row sent again since it was listed.
- [ ] Another card's decline found by a re-sent reference: an Error Log for a person.
- [ ] An attempt row from before this change (no `card`) is read first, as for a new card.
- [ ] The attempt's `card` is a keyed hash, never the authorization or its code.
- [ ] Ruff, import-linter, Semgrep (the app's rules and Frappe's) pass.

## For a person

- Billing security change: a person reviews before merge (charging, references, card data).
- After merge, with Paystack **test** keys: decline a charge with a test card, lose the answer
  (stop the worker after the call), add a good test card the same day, and check the invoice is
  paid by a second transaction with another reference.

## Review

`reviews/cn-047-paystack-lost-decline-review-ddc3980.md` (approve; no High or Medium). Fixed after the
review:

- **L1:** commit after the old attempt's answer is applied and its row closed, so the next key is
  read fresh (a decline the repair recorded first no longer stops the new card). Test
  `test_a_decline_another_writer_recorded_first_still_charges_the_new_card` (the bench has one
  transaction, so it proves the Duplicate path; the snapshot itself isn't reproduced).
- **L2:** each card add is told apart (`card_check` in Paystack's saved card). Test
  `test_the_same_card_added_again_is_a_new_card`.
- **L3 (043):** the repair skips a row sent again within the hour. Test
  `test_the_repair_skips_an_attempt_sent_again_since_it_was_listed`.
- **I1:** another card's decline read through a re-sent reference writes an Error Log. Test
  `test_another_cards_decline_found_by_reference_tells_a_person` (test_paystack).
- **I2:** no patch; deploy order written above and in the PR.
- **Nits:** the Error Log says the repair reads the earlier attempt only when it does (a Started
  row); `_reread_attempt` uses `ATTEMPT_FIELDS`. The `detail` string stays as 043's.
- **Tests T1–T4:** a decline not counted (`test_a_decline_that_doesnt_count_leaves_the_new_card_to_a_person`),
  the `card` written on a re-send, a new card on a "No charge" row, the invoice in the unreachable
  test's Error Log.
