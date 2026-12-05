# A1b: `change_plan`

- Wave / app: Wave 4 (Solo launch) / `clinic_network`. Second of the four A1 PRs (decided by a
  person 2026-12-04), on top of A1a ([spec.md](spec.md)).
- Spec sections: 3.5 (platform billing), 3.6 (lifecycle).
- Sources: the Solo Therapist Change Spec, Change 1 ("Moving up creates or switches the
  Subscription; moving down takes effect at the period end"); [data-model.md](data-model.md)
  (currency, "Billed", Lifecycle); the review of #68, finding 7.

## The endpoint

`clinic_network.billing.portal.change_plan(plan_code)`: POST, for the clinic's admin only (the
same check as the other portal endpoints: the clinic is the request's, never an argument; Clinic
Admin or the account's primary contact). Returns `{plan_code, pending_plan_code, plan_changes_on}`.
`portal.overview()` also returns the clinic's plan fields, and `portal.plans_on_sale()` (GET) the plans on
sale (code, label, price, currency, features), for the setup screens in A1c.

## Rules

A move is **up** when the target's monthly price is at least the current plan's, **down** when it
is lower. A free plan is priced 0.

| Case | Result |
| --- | --- |
| Target isn't a plan row, or isn't on sale | Refused |
| Clinic Cancelled or Archived | Refused: a person reactivates a clinic |
| Target's currency differs from the clinic's Customer's | Refused, with a message to contact the platform (data model, "Currency"); a person moves the clinic by hand |
| Target paid, billing off | Refused: paid plans aren't available yet |
| Target paid, the clinic's Customer has any unpaid platform invoice (a cancelled Subscription's included), or the clinic is Past due or Suspended | Refused: settle the unpaid invoice or contact the platform. Otherwise free and paid moves could keep paid features without paying (review of #69, 1) |
| Past due or Suspended, target free | At once, even when the clinic already has that plan or a pending move to it; the clinic moves to Active (lifecycle, source Billing) and its Subscription is cancelled. Unpaid invoices stay open: a person's decision (data model, item 4) |
| Up | At once: `plan_code` changes, any pending move is dropped; reminders and the other features follow at once |
| Down, with a paid period still running | `pending_plan_code` and `plan_changes_on` = the last day of the paid period (the day before ERPNext invoices the next one). The current plan and its features last until then |
| Down, with no paid period ahead (Trial, no running Subscription, or that day already here) | At once |
| Target is the current plan | Drops a pending move; otherwise nothing changes |
| To a free plan from Trial | At once, and the clinic moves to Active (a free plan has no trial) |

## The Subscription follows the plan (`billing.sync_plan(company)`)

A job queued after commit by every change, and run by the daily job for any billed clinic whose
Subscription is on another plan than its row's. Idempotent:

- not billed (a free plan): its running Subscription is cancelled (finding 7 of the #68 review:
  at once, not at the next daily run);
- billed with no running Subscription: `setup_clinic` (Customer, profile, Subscription from today
  or the trial's end, gateway customer);
- billed with a running Subscription on another plan: the Subscription's plan is switched. ERPNext
  reads the plan's cost when it creates each invoice, so the new price applies from the next
  invoice; the period already invoiced isn't re-billed.

## Daily: due moves (`plan_change.daily`)

Accounts with `pending_plan_code` and `plan_changes_on` on or before today: `plan_code` becomes the
pending plan, the pending fields are cleared, then `sync_plan`. A Past due or Suspended clinic
moving to a free plan becomes Active. The move is dropped, with an Error Log for a person, when
the target row has gone, now costs more than the current plan, or is in another currency than the
clinic's Customer: never a move the admin didn't agree to. A target that went off sale still
applies (the admin chose it while it was on sale). Each account runs and commits on
its own, as the other daily jobs do. Applied on the last day of the paid period, so a cheaper plan
or a cancellation is in place before ERPNext invoices the next period. If the daily run fails that
day, the move is applied late and ERPNext may invoice one period at the old price: the repair is a
person's (a credit note).

## Recorded

The plan fields are tracked (Clinic Account has `track_changes`), so each change leaves a Version
with the user who asked.

## Not in A1b

A platform admin's plan change from the desk (a person can still edit through the patch path);
proration; the signup choice (A1c); Paystack (A1d).

## Acceptance criteria

- [ ] Profile → Practice: at once; `has_feature(..., "reminders")` is True straight after; the
      job creates the Customer and Subscription in the Practice row's currency.
- [ ] Clinic → Practice (cheaper): pending until the paid period's last day; the daily job then
      switches the plan and the next invoice is at Practice's price.
- [ ] Practice → Profile while Active: pending; on the day, `plan_code` is Profile and the
      Subscription is cancelled.
- [ ] Past due → Profile: Active at once, Subscription cancelled, unpaid invoice left open and not
      charged.
- [ ] Each refusal in the table.
- [ ] Only the clinic's admin can call it, for their own clinic.
- [ ] Ruff, import-linter, Semgrep pass.
