# Fix: recurring documents stop while a clinic can't write (review M2)

Spec sections: 3.6 (capability matrix: a Suspended or Cancelled clinic can't `write`), 12 (Phase
2: suspension). Finding M2 of the Wave 2 automated isolation review
(`reviews/wave2-isolation-review.md`, 2026-12-01, `main` at `ad370ce`). Updates
[the suspension contract](../005-suspension/contracts/suspension.md). No change to
`clinic_network.api`.

## The bug (Frappe/ERPNext v16.61.0)

The scheduler runs as Administrator, access class `all`, which `suspension._write_clinic`
never restricts. Two upstream features create documents from it on a clinic's behalf:

- **Auto Repeat** (`frappe.automation...auto_repeat.create_repeated_entries` →
  `AutoRepeat.create_documents`): copies the reference document, inserts it with
  `ignore_permissions`, optionally submits it and emails it. A member with Accounts User
  (assignable by a clinic admin) set one up while Active; after the clinic was Suspended a new
  Journal Entry was still created and submitted. Marley allows Auto Repeat on Service Request and
  Medication Request too (clinical orders).
- **Subscription** (ERPNext `process_all` → `Subscription.process`): keeps generating invoices
  for the clinic's customers (read in the review, not run).

## Choices considered

1. Restrict every write by the scheduler by the document's company: would also stop what the
   contract keeps running on purpose (appointment reminders, lifecycle jobs, billing), and
   upstream maintenance jobs that touch clinic rows.
2. Refuse the inserts Auto Repeat makes (`doc.flags.updater_reference`) in the write hooks:
   Auto Repeat catches the error, logs it, **disables** the Auto Repeat and emails the owner, so
   reactivation would need each one switched back on; Subscriptions don't set that flag.
3. **Chosen:** skip the run at its entry point (`extend_doctype_class`, calling `super()` when
   allowed): `AutoRepeat.create_documents` and `Subscription.process` do nothing for a clinic
   whose status doesn't allow `write`. The schedule moves on as if the run had happened
   (`create_repeated_entries` advances `next_schedule_date` after the call), nothing is disabled,
   and nothing is backfilled after reactivation.

## The fix (`clinic_network/suspension.py`, hooks part `suspension`)

- `recurring_allowed(company)`: `lifecycle.can(company, "write")` for a clinic, True for any
  other Company or none.
- `ClinicAutoRepeatMixin.create_documents`: the clinic is the reference document's `company`
  (`scope.company_of`), else the Auto Repeat's own.
- `ClinicSubscriptionMixin.process`: the Subscription's `company`; returns False when skipped.

## Tests (`tests/test_suspension_recurring.py`, clinic S of the suspension harness)

- An Auto Repeat (Daily, submit on creation) on a submitted Journal Entry of clinic S creates no
  Journal Entry while S is Suspended or Cancelled, and stays enabled; it creates one while Active.
- `Subscription.process` reaches upstream only while S is Active.

## Not covered (follow-ups)

- Other scheduled upstream features that act on a clinic's records (ERPNext Process Statement of
  Accounts emails, Process Deferred Accounting, Repost Item Valuation, Marley's reminders) were
  not audited here; the contract keeps scheduled jobs unrestricted except these two.
- Auto Repeat "Notify by Email" for an existing, already-created document is not affected (it is
  sent only from `create_documents`, which is skipped).
