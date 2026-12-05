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
   (`create_repeated_entries` advances `next_schedule_date` after the call) and nothing is
   disabled. Auto Repeat backfills nothing after reactivation. A Subscription's period doesn't
   move while it is skipped, so on reactivation ERPNext invoices a period that fell due during the
   suspension if it ended less than one billing cycle earlier; after a longer gap it restarts the
   period from that day (PR #50 review L1).

## The fix (`clinic_network/suspension.py`, hooks part `suspension`)

- `recurring_allowed(company)`: `lifecycle.can(company, "write")`, which is True for any other
  Company or none and compares as the database does (PR #50 review L2).
- `ClinicAutoRepeatMixin.create_documents`: the clinic is the reference document's `company`
  (`scope.company_of`), else the Auto Repeat's own.
 030-suspension-platform-billing-l5
- `ClinicSubscriptionMixin.process`: the Subscription's `company`; returns False when skipped.
  The platform's Subscription for a clinic has the platform Company (never a clinic), so a
  Suspended clinic keeps being invoiced, which dunning needs. The clinic must not be resolved
  from the Subscription's party (PR #50 post-merge review L5).

- `ClinicSubscriptionMixin.process`: the company ERPNext invoices under, the Subscription's
  `company` else the default company (`erpnext.get_default_company()`, as `create_invoice`
  resolves it; PR #50 post-merge review L2); returns False when skipped. Without the fallback a
  Subscription with no `company` (saved before stamping, or one the backfill couldn't place)
  was checked against no clinic and invoiced a Suspended default company. The party's company
  is not checked: the platform's Subscription for a clinic has the platform Company and must
  keep invoicing a Suspended clinic (PR #50 post-merge review L5).
 main
  Whitelisted as upstream's is: Frappe resolves document methods on the extended class, so the
  form's "Fetch Subscription Updates" needs it (PR #50 review M2).
- Process Statement Of Accounts (PR #50 review M1): ERPNext's daily `send_auto_email` lists every
  statement set to auto-email with `frappe.get_list`, as Administrator, and emails each. Inside
  that job only, `suspension.query_conditions` hides the statements of clinics that can't
  `write`; the desk still lists them. Hidden, not refused: `send_auto_email` has no try/except,
  so one refusal would stop every later clinic's statements.
- Which job is running (PR #50 post-merge review H1): the scheduler queues every
  `scheduler_events` method through Frappe's `run_scheduled_job` wrapper, so the worker's
  `frappe.local.job.method` is the wrapper, never `send_auto_email`, and the first version of
  the check never fired in production. `suspension.job_method()` answers the method a job runs:
  for the wrapper, the `method` of the Scheduled Job Type named in the job's `kwargs`
  (`scheduled_job_type`; upstream marks `job_type` "not actually used, kept for logging"). This
  covers the daily run, a System Manager's "Execute" on the Scheduled Job Type and
  `bench trigger-scheduler-event`, which all go through `ScheduledJobType.enqueue`.
- A member's direct call (PR #50 post-merge review L1): `send_auto_email` is a whitelisted POST
  that writes through `send_emails` (queued mail, a Comment, `db.set_value` of the next date) and
  runs in no job, so the hiding above doesn't apply. It is in `WRITES_WITHOUT_HOOKS`, so the
  request gate needs `write`: a member of a Suspended or Cancelled clinic is refused at the
  request, not only by the Comment insert failing.

## Tests (`tests/test_suspension_recurring.py`, clinic S of the suspension harness)

- An Auto Repeat (Daily, submit on creation) on a submitted Journal Entry of clinic S creates no
  Journal Entry while S is Suspended or Cancelled, and stays enabled; it creates one while Active.
 030-suspension-platform-billing-l5
- `Subscription.process` reaches upstream only while S is Active, and stays whitelisted.
- `tests/test_billing.py` (`TestBillingPeriods.test_a_suspended_clinic_is_still_invoiced`): a
  clinic suspended through the real path (failed payment, grace period over) whose invoice is
  then settled by hand, while still Suspended, gets the next period's invoice from the
  platform's Subscription. It fails if the guard resolves the clinic from the party.
- `Subscription.process` reaches upstream only while S is Active, and stays whitelisted. A
  Subscription with no `company`, while S is the default company, reaches upstream only while S
  is Active (not Suspended or Cancelled).
 main
- `send_auto_email` sends no statement of S while S is Suspended or Cancelled, sends it while
  Active; the desk still lists it while Suspended. The job runs as the scheduler runs it: the
  real Scheduled Job Type's `enqueue`, Frappe's `run_scheduled_job` and the worker's
  `execute_job` (only the queue, the commits and the mail are faked), and must log Complete.
  The first version of this test set `frappe.local.job.method` by hand to `send_auto_email`, a
  value the worker never sets, so it passed while production failed.
- `tests/test_suspension.py` (`TestRequestGate`): a member's POST to `send_auto_email` passes the
  request gate only in statuses that allow `write` (refused while Suspended or Cancelled).
- `tests/test_extended_classes.py`: every `extend_doctype_class` override of a whitelisted
  upstream method is whitelisted.

## Not covered (follow-ups)

- Other scheduled upstream features that act on a clinic's records (Process Deferred Accounting,
  Repost Item Valuation, Marley's reminders, Marley's `schedule_due_medications` and
  `add_occupied_service_unit_in_ip_to_billables`, ERPNext's `post_depreciation_entries`) keep
  running: the contract keeps scheduled clinical and maintenance jobs on purpose. Whether any of
  them should stop is a policy decision (PR #50 review M1, "same class").
- A Subscription suspended for longer than one billing cycle (PR #50 post-merge review M1):
  on reactivation ERPNext's one-cycle catch-up window has passed, so the period served while
  Active is never invoiced, and with `cancel_at_period_end` the cancellation can then bill a
  new period. Fixing it needs a billing policy (which missed periods to invoice on
  reactivation, and whether periods spent Suspended are billed) and a reactivation hook; a
  person decides the policy first.
- `send_auto_email` run outside a job by platform staff (`bench execute`, or a System
  Manager's POST) sends every clinic's statements: platform staff are access class `all`.
- Auto Repeat "Notify by Email" for an existing, already-created document is not affected (it is
  sent only from `create_documents`, which is skipped).
