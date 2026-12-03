# Data model: Clinic Billing Plan (A1 groundwork)

- **Status:** proposed, 2026-12-03. This is Wave 4's third step. A1 (`034-solo-plans`) builds it
  and adds `change_plan`, signup and the gateway.
- **Sources:**
  - The Solo Therapist Change Spec, Change 1.
  - [ADR-005](../../docs/adr/0005-api-features-and-send.md) §2 (`has_feature`).
  - The billing contract, `specs/004-billing/contracts/billing.md`.
  - `clinic_network/billing/__init__.py` and `lifecycle.py` as on `main` (`9445f39`).

## Today

- **Clinic Billing Settings** (single, `platform`) has one price: `monthly_price`, `currency`,
  `item` and `plan`, which links to the one ERPNext `Subscription Plan`, "Clinic Network
  Monthly".
- **`ensure_plan(s)`** keeps that item and plan in step with the settings.
- **Every clinic gets the same Subscription**, through `_make_subscription`.
- **Lifecycle:** a new account starts in Trial for 30 days (`lifecycle.DEFAULTS["trial_days"]`).

## New: Clinic Billing Plan (child table of Clinic Billing Settings, field `plans`)

| Field | Type | Rule |
| --- | --- | --- |
| `plan_code` | Select: Profile, Practice, Clinic | Required; unique within the table |
| `label` | Data | Required; shown at signup and in "change plan" |
| `monthly_price` | Currency (options: `currency`) | 0 for Profile; above 0 for the others |
| `currency` | Link Currency | Practice: ZAR. Clinic: the old settings' currency (USD) |
| `subscription_plan` | Link Subscription Plan | Read-only; set by `ensure_plans`. Empty when the price is 0 |
| `on_sale` | Check | Offered at signup and in change plan. An off-sale plan keeps its current clinics |
| `is_default_for_signup` | Check | Exactly one row, and it must be on sale |
| `trial_days` | Int | Days in Trial after signup; 0 means Active at once. Profile: 0 |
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
  - a price of 0 only on Profile;
  - a `currency` on each paid row;
  - removing a row that any Clinic Account uses is refused.

### Proposed launch rows (prices are a person's decision; change spec, open question)

| plan_code | label | monthly_price | currency | on_sale | default | trial_days | features |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Profile | Profile | 0 | ZAR | 1 | 1 | 0 | directory_profile, booking_page |
| Practice | Practice | *to set* | ZAR | 1 | 0 | 0 | all six |
| Clinic | Clinic | 25 (today's `monthly_price`) | USD (today's `currency`) | *to decide* | 0 | 30 (today) | all six |

- Practice has no trial: a therapist tries Lumen on the free Profile plan and upgrades when
  ready. Whether it should have one is a person's decision.

## Changed: Clinic Billing Settings

- **`monthly_price` and `plan` are removed.** Their values move into the Clinic row, through the
  patch below. `item` stays: every Subscription Plan uses the one subscription Item.
- **`gateway`** gains `Paystack` (A1). `Test` stays for CI.
- **`ensure_plan(s)` becomes `ensure_plans(s)`:**
  - one ERPNext Subscription Plan per paid row, named `Clinic Network <label>`;
  - a row's plan is updated when its price or currency changes;
  - a row priced 0 gets none.
  - The existing "Clinic Network Monthly" plan becomes the Clinic row's, so current subscriptions
    keep their plan.

## Changed: Clinic Account

| Field | Type | Rule |
| --- | --- | --- |
| `plan_code` | Select: Profile, Practice, Clinic | Mandatory, default `Profile`. Set from the default plan at signup, unless the signup chose another on-sale plan. Read-only on the form; only `change_plan` (A1) and the patch write it |
| `pending_plan_code` | Select (same options, may be empty) | A move down, waiting for the period end |
| `plan_changes_on` | Date | When `pending_plan_code` applies |

- **`_make_subscription`** reads the account's plan row. A plan priced 0 makes no Subscription
  and no gateway customer.
- **Lifecycle** (`lifecycle.py`), on a plan priced 0:
  - **It never enters Past due or Suspended.** `payment_failed` is ignored for it, and the
    grace-period job skips it.
  - **It starts Active**, since `trial_days` is 0.
  - **The other states stay**, so a free clinic can still be Cancelled and Archived.
- **`has_feature(company, feature)`** (ADR-005 §2) returns the row's check, read through the
  account's `plan_code`. The answer is cached per company and cleared when the account or the
  settings change. After the patch, an account with no `plan_code` answers False and writes an
  Error Log (ADR-005 §2). The patch, not `has_feature`, gives existing clinics the Clinic plan.

## Patch (A1): `v2_0.billing_plans`

It runs once, idempotently:

1. If `plans` is empty, it adds the Clinic row from the old `monthly_price` and `currency`, with
   the old `plan` as its `subscription_plan`, `trial_days` from `lifecycle` (30), all six
   features, and `on_sale` 1. It also adds Profile (default for signup) and Practice
   (`on_sale` 0 until a person sets its price), using the features above.
2. It sets `plan_code = "Clinic"` on every existing Clinic Account.

**Regression (Change 1 acceptance):** an existing clinic's Subscription, plan, price and
lifecycle are unchanged after the patch.

## Not in this schema

- `paystack_subaccount_code` on Clinic Account comes with client payments (Change 2; the payment
  card).
- `change_plan`, the signup choice, "Just me" and the Paystack gateway are A1's.
