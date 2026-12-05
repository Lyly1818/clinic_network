# A1a: Plans, `plan_code` and `has_feature`

- Wave / app: Wave 4 (Solo launch) / `clinic_network`
- Card: A1, first of four PRs (decided by a person 2026-12-04): **A1a** plans and features, A1b
  `change_plan`, A1c signup ("Just me", the plan choice, ZAR for ZA, setup steps), A1d the
  Paystack gateway.
- Spec sections: 3.5 (platform billing), 3.6 (lifecycle), 3.7 (`clinic_network.api`).
- Sources: the Solo Therapist Change Spec, Change 1; [data-model.md](data-model.md) (merged in #56,
  reviewed); [ADR-005](../../docs/adr/0005-api-features-and-send.md) §1, §2 (accepted, #54);
  `specs/004-billing/contracts/billing.md`; `specs/002-clinic-account-lifecycle`.
- Depends on: ADR-005 (merged), the data model (merged).

## Builds

1. **Clinic Billing Plan**, a child table of Clinic Billing Settings (field `plans`), with the
   fields and validation of the data model. Each paid row also has a `gateway` (data model, review
   L10); only `Test` exists until A1d. Also refused (review of #68): changing a row's plan code,
   and leaving a row that clinics use (`plan_code` or `pending_plan_code`) without a price, since
   a free row isn't billed and the daily job would cancel those clinics' Subscriptions.
2. **`billing.ensure_plans(s)`** replaces `ensure_plan(s)`: one ERPNext Subscription Plan per paid
   row (`Clinic Network <plan code>`: never the label, which is free text), updated when its price
   changes. The Clinic row keeps "Clinic Network Monthly", so current subscriptions keep their
   plan. A row priced 0 or unset gets none. A Subscription Plan another row links to is never
   taken over.
3. **`billing.ensure_plans_seeded()`** from `after_install` and `after_migrate`: Profile (default for
   signup), Practice (off sale, price unset), Clinic (from the settings' price and currency: the old
   values on an existing site, the schema defaults, 25 USD, on a new one). It never changes
   existing rows, and it validates only the rows, so a setting that changed since the settings were
   last saved can't make migrate fail.
4. **Clinic Account** gains `plan_code`, `pending_plan_code` and `plan_changes_on`, guarded like the
   lifecycle fields: they change only under the `plan_change` flag (the patch now; `change_plan` in
   A1b, signup in A1c).
5. **`billing.billed(company)`**: in a billed status **and** on a paid plan (priced above 0, or
   `plan_code` empty). Every billing entry point uses it: `on_lifecycle_event`, `setup_clinic`,
   `ensure_gateway_customer`, `daily`, `queue_charge`, `charge_invoice`. `daily` also cancels a
   running Subscription of a clinic on a free plan.
6. **The Subscription and Customer come from the account's plan row**: `_make_subscription` uses the
   row's `subscription_plan`, and `_make_customer` the row's currency. The settings' old `plan` is
   used only when the account has no row (before the patch); a paid row without its Subscription
   Plan is an error, never a subscription at another plan's price.
7. **Lifecycle on a free plan**: the daily trial-end, grace and suspension transitions skip it, and
   `payment_failed` ignores it. A new account's trial length is its plan row's `trial_days`
   (Active at once when 0). An account whose row can't be read keeps `Clinic Lifecycle Settings`'
   `trial_days`, today's behaviour.
8. **`api.has_feature(company, feature) -> bool`**, ADR-005 §1 and §2, as api **v1.1**: contract
   `specs/001-clinic-isolation-core/contracts/api.md` and spec 3.7 updated.
9. **Patch `v2_0.billing_plans`** (`[post_model_sync]`): seed the rows, fill the Clinic row from the
   old price, currency, plan and `trial_days` with all six features, and set `plan_code = "Clinic"`
   on every account without one. Running it again changes nothing.

## One deviation from the data model

The data model makes `plan_code` required on insert, set by signup. A1c builds the signup choice.
Until then, and for anything else that inserts an account (a platform admin in the desk, test
fixtures, mental_health's CI, which runs against clinic_network `main`), **an account inserted
without `plan_code` gets `Clinic`**: paid, every feature, today's behaviour. This is set in code on
insert, not as a schema default, so the data model's point (review M10: a schema default would also
apply to existing rows before the patch) still holds. A1c makes signup set the chosen plan.

## `has_feature(company, feature)` (ADR-005)

| Caller (`tenancy.access()`) | May ask about |
| --- | --- |
| `all` (Administrator, scheduler, `cross_clinic`) | any clinic |
| `clinic` (a member, or a support grant) | `current_clinic()` only; another clinic raises `PermissionError` |
| `platform` | any clinic |
| Guest and `nobody` | public features (`directory_profile`, `booking_page`) of any clinic; another feature raises `PermissionError` |

- An unknown feature name raises `ValueError`, whoever asks.
- A Company with a Clinic Account: the plan row's check, read through `plan_code`.
- An empty `plan_code`, or a `plan_code` with no row: False, and an Error Log.
- A Company without a Clinic Account on a site that hosts clinics: False.
- A site that hosts no clinics: True for any Company.
- Lifecycle isn't considered.
- Answers are cached per company and cleared when the account or the settings change.

## Acceptance criteria

- [ ] On a new site the three rows exist after install; on an existing site after migrate. Seeding
      never changes a row a person edited.
- [ ] Settings validation refuses each case the data model lists.
- [ ] Each paid row has its Subscription Plan; the Clinic row keeps "Clinic Network Monthly"; a free
      row has none.
- [ ] **Regression (Change 1):** an existing clinic's Customer, Subscription, plan, price and
      lifecycle are unchanged after the patch, and unchanged before it runs (empty `plan_code` is
      billed). Running the patch twice changes nothing.
- [ ] A Profile clinic gets no Customer, no Clinic Billing Profile, no gateway customer and no
      Subscription; its invoices (if any) aren't charged; it never enters Past due or Suspended;
      the daily job cancels a running Subscription it still has.
- [ ] `plan_code`, `pending_plan_code` and `plan_changes_on` can't be changed by a form save, REST or
      Data Import.
- [ ] `has_feature` follows the table above for each access class, with the two clinic fixture.
- [ ] Ruff, import-linter and Semgrep pass; the classification test passes.

## Not in A1a

`change_plan` (A1b); moving a Past due or Suspended clinic to Active when it moves to a free plan
(A1b, with `change_plan`); the signup choice and "Just me" (A1c); Paystack (A1d); removing the old
`monthly_price` and `plan` fields and `Clinic Lifecycle Settings.trial_days` (a later release).

## For a person (unchanged from the data model)

The sale currency, Practice's ZAR price and trial, whether Clinic stays on sale, and unpaid invoices
on a move to a free plan.
