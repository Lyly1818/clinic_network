# Data model: Clinic Billing Plan (A1 groundwork)

- **Status:** proposed, 2026-12-03, revised after its review
  (`reviews/cn-pr55-56-messaging-contract-billing-plan-review.md`). This is Wave 4's third step. A1
  (`034-solo-plans`) builds it and adds `change_plan`, signup and the gateway.
- **Sources:**
  - The Solo Therapist Change Spec, Change 1.
  - [ADR-005](../../docs/adr/0005-api-features-and-send.md) §2 (`has_feature`).
  - The billing contract, `specs/004-billing/contracts/billing.md`.
  - `clinic_network/billing/__init__.py` and `lifecycle.py` as on `main` (`9445f39`).

## Today

- **Clinic Billing Settings** (single, `platform`) has one price: `monthly_price`, `currency`,
  `item` and `plan`, which links to the one ERPNext `Subscription Plan`, "Clinic Network
  Monthly".
- **One currency throughout:** the settings' currency must equal the platform Company's
  (`validate_currency`), and `_make_customer` creates each Customer with that `default_currency`.
  ERPNext refuses a Subscription whose plan currency differs from the Customer's or the Company's
  (`validate_party_billing_currency`).
- **`ensure_plan(s)`** keeps that item and plan in step with the settings.
- **Every clinic gets the same Subscription**, through `_make_subscription`.
- **Billing reaches a clinic from five places:** `on_lifecycle_event` queues `setup_clinic` (a
  Customer, a Clinic Billing Profile, then `ensure_gateway_customer`), `daily` repairs any billed
  clinic that isn't set up (`_repair_setup`) and cancels by status, and `queue_charge` charges a
  submitted invoice.
- **Lifecycle:** a new account starts in Trial for `Clinic Lifecycle Settings.trial_days` (30).
  The daily job moves an unpaid Trial to Past due, then to Suspended after the grace days.

## New: Clinic Billing Plan (child table of Clinic Billing Settings, field `plans`)

| Field | Type | Rule |
| --- | --- | --- |
| `plan_code` | Select: Profile, Practice, Clinic | Required; unique within the table |
| `label` | Data | Required; shown at signup and in "change plan" |
| `monthly_price` | Currency (options: `currency`) | 0 for Profile. Above 0 for any other row that is on sale; an off-sale row may leave it unset |
| `currency` | Link Currency | Required on a paid row. **Every on-sale paid row uses the settings' currency** (section "Currency"). Can't change once a Subscription uses the row's plan |
| `subscription_plan` | Link Subscription Plan | Read-only; set by `ensure_plans`. Empty when the price is 0 or unset |
| `on_sale` | Check | Offered at signup and in change plan. An off-sale plan keeps its current clinics |
| `is_default_for_signup` | Check | Exactly one row, and it must be on sale |
| `trial_days` | Int | Days in Trial after signup; 0 means Active at once. Must be 0 when the price is 0. **The only source of a trial's length** (section "Lifecycle") |
| `directory_profile` | Check | Feature (ADR-005) |
| `booking_page` | Check | Feature |
| `messaging` | Check | Feature |
| `reminders` | Check | Feature |
| `checkins` | Check | Feature |
| `clinical_records` | Check | Feature (the change spec's `mental_health_clinical`; ADR-005 renames it, since clinic_network names no app) |

- **Features are one Check per name, not a list field.**
  - The form shows them as ticks.
  - A validator checks them like any field.
  - Each name is exactly an ADR-005 feature name.
  - Adding a feature to ADR-005 means adding a column here, in the same PR.
  - `has_feature` reads the column named after the feature, so no mapping table can drift.
- **Validation** (Clinic Billing Settings `validate`):
  - one row per `plan_code`;
  - exactly one `is_default_for_signup`, and it is `on_sale`;
  - a price of 0 only on Profile; a price above 0 on every other on-sale row;
  - `trial_days` 0 on a row priced 0;
  - a `currency` on each paid row, equal to the settings' currency when the row is on sale;
  - a row's `currency` unchanged once a Subscription uses its `subscription_plan`;
  - removing a row that any Clinic Account uses, as `plan_code` or `pending_plan_code`, is
    refused.

### Proposed launch rows (prices are a person's decision; change spec, open question)

| plan_code | label | monthly_price | currency | on_sale | default | trial_days | features |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Profile | Profile | 0 | (none) | 1 | 1 | 0 | directory_profile, booking_page |
| Practice | Practice | *to set* | ZAR | 0 until priced | 0 | 0 | all six |
| Clinic | Clinic | 25 (today's `monthly_price`) | USD (today's `currency`) | 1 until decided | 0 | 30 (today) | all six |

- Practice has no trial: a therapist tries Lumen on the free Profile plan and upgrades when
  ready. Whether it should have one is a person's decision.
- With the one-currency rule, Practice (ZAR) and Clinic (USD) can't both be on sale. Switching
  the settings to ZAR, and pricing Practice, takes Clinic off sale (section "Currency").

## Currency (review H4)

ERPNext bills each Customer in one currency, and today's billing uses one currency throughout. So
the launch rule is **one sale currency**:

- **The settings' `currency`** stays equal to the platform Company's, as `validate_currency`
  requires. Every on-sale paid row uses it.
- **For a ZAR launch** a person sets the platform Company and the settings to ZAR (section "For a
  person to decide"). Practice can then go on sale, and the Clinic row (USD) goes off sale.
- **A Customer's `default_currency`** comes from the plan row at signup (`_make_customer` reads
  the row, not the settings).
- **Existing clinics** keep their USD Customer and Subscription: their plan's currency equals
  their Customer's, which ERPNext accepts whatever the Company's currency. Their invoices are
  then foreign-currency invoices if the Company moves to ZAR. That needs a USD receivable account
  and exchange rates in the platform Company, which the switch checklist in A1 sets up.
- **A plan change across currencies** (Clinic in USD to Practice in ZAR) is refused by
  `change_plan`, with a message to contact the platform. A person moves such a clinic by hand
  (a new Customer).
- **The billing contract** (`specs/004-billing/contracts/billing.md`) keeps its invariant that
  the settings' currency is the platform Company's. A1 updates it where the Customer's currency now
  comes from the plan row, and for `billed()` below.
- **Gateway (review L10):** each paid row has a `gateway` (Paystack for ZAR, Test in CI). New
  clinics copy it from their row; existing clinics keep `Clinic Billing Profile.gateway`.

## Changed: Clinic Billing Settings

- **`monthly_price` and `plan` stay this release, hidden and read-only** (review M10), so the
  patch can read them. A later release's patch removes them.
- **`gateway`** gains `Paystack` (A1). `Test` stays for CI. It becomes the default for new rows.
- **`ensure_plan(s)` becomes `ensure_plans(s)`:**
  - one ERPNext Subscription Plan per paid row, named `Clinic Network <label>`;
  - a row's plan is updated when its price changes. **A price change applies to every clinic on
    the plan** from its next invoice, since ERPNext reads the plan's cost when it creates each
    invoice (today's behaviour; review L9). A plan's currency can't change once used;
  - a row priced 0 or unset gets none.
  - The existing "Clinic Network Monthly" plan becomes the Clinic row's, so current subscriptions
    keep their plan.

## Changed: Clinic Account

| Field | Type | Rule |
| --- | --- | --- |
| `plan_code` | Select: Profile, Practice, Clinic | **No schema default** (review M10). Required on insert: signup sets it from the default plan, unless the signup chose another on-sale plan. Guarded like the lifecycle fields (below) |
| `pending_plan_code` | Select (same options, may be empty) | A move down, waiting for the period end. Guarded |
| `plan_changes_on` | Date | When `pending_plan_code` applies. Guarded |

- **The plan fields are guarded (review L8)** as `lifecycle.guard` guards the lifecycle fields:
  they change only under a flag that `change_plan`, signup and the patch set. A form's read-only
  setting doesn't stop REST or Data Import, and a changed `plan_code` would give features with no
  Subscription.
- **An empty `plan_code`** (an account from before the patch, until it runs):
  - `has_feature` answers False and writes an Error Log (ADR-005 §2);
  - billing and lifecycle treat it as **paid**, which is today's behaviour, so they fail safe.

### "Billed" (review M8)

A clinic is billed when its status is in `BILLED` **and** its plan is paid (priced above 0, or
`plan_code` empty). One function, `billing.billed(company)`, decides it, and every entry point
uses it:

- `on_lifecycle_event` queues `setup_clinic` only for a billed clinic;
- `setup_clinic` and `ensure_gateway_customer` do nothing for a clinic that isn't billed: no
  Customer, no Clinic Billing Profile, no gateway customer (no external call for Profile);
- `daily` repairs only billed clinics, and **cancels a running Subscription on a free plan** (the
  safety net for `change_plan`);
- `queue_charge` charges only a billed clinic's invoice.

### Lifecycle (review M9)

- **The plan row is the only source of a trial's length.** Provisioning starts a new account in
  Trial for the row's `trial_days`, or Active when it is 0. `Clinic Lifecycle Settings.trial_days`
  is retired: the patch copies it into the Clinic row once, and lifecycle stops reading it.
- **A free plan never enters Past due or Suspended.** All three daily transitions skip it: the
  trial end, the grace period and suspension. `payment_failed` is ignored for it.
- **A clinic moving to a free plan while Past due or Suspended** moves to Active, a lifecycle
  transition with source "Billing", and its Subscription is cancelled. What happens to the unpaid
  invoices is a person's decision, as billing's decision (c) already says.
- **The other states stay**, so a free clinic can still be Cancelled and Archived.
- **`has_feature(company, feature)`** (ADR-005 §2) returns the row's check, read through the
  account's `plan_code`. The answer is cached per company and cleared when the account or the
  settings change.

## Seeding the rows (review M11)

`billing.ensure_plans_seeded()` runs from `after_install` and `after_migrate`, as
`provisioning.ensure_setup` does. When `plans` is empty it adds Profile (default for signup),
Practice (off sale, price unset) and Clinic (from the settings' price and currency, or off sale
with the price unset on a new site). It never changes existing rows. So a new site, CI's site and
every new production site have rows without running any patch (Frappe marks every patch done on
install).

## Patch (A1): `v2_0.billing_plans`

In `[post_model_sync]`. It runs once, and running it again changes nothing:

1. `ensure_plans_seeded()`, then fills the Clinic row from the old `monthly_price` and `currency`
   (still present, hidden), with the old `plan` as its `subscription_plan`, `trial_days` from
   `Clinic Lifecycle Settings` (30), all six features, and `on_sale` 1 until a person decides.
2. It sets `plan_code = "Clinic"` on every Clinic Account whose `plan_code` is empty. Signups
   after the release already have one, so a second run moves nobody.

**Regression (Change 1 acceptance):** an existing clinic's Subscription, plan, price and
lifecycle are unchanged after the patch, and unchanged if the patch hasn't run yet (an empty
`plan_code` is treated as paid).

## For a person to decide

1. **The sale currency.** ZAR for a South African launch means setting the platform Company and
   the settings to ZAR, adding a USD receivable account and exchange rates for existing USD
   clinics, and taking the Clinic (USD) plan off sale. Or keep USD and price Practice in USD.
2. **Practice's ZAR price**, and whether it has a trial.
3. **Whether the Clinic plan stays on sale.**
4. **Unpaid invoices** of a clinic that moves to a free plan while Past due or Suspended.

## Not in this schema

- `paystack_subaccount_code` on Clinic Account comes with client payments (Change 2; the payment
  card).
- `change_plan`, the signup choice, "Just me" and the Paystack gateway are A1's.
