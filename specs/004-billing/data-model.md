# Data Model: Subscription Billing

All three DocTypes are module "Clinic Network", classified `platform` in
`hooks_parts/billing.py` (Platform Admin, Platform Billing and System Manager read; clinic members
never). None holds clinic clinical data.

## Clinic Billing Settings — single, scope `platform` (new)

| Field | Type | Rule |
| --- | --- | --- |
| `enabled` | Check | Off: signup creates nothing billing-related |
| `platform_company` | Link Company | Required when enabled; must not have a Clinic Account |
| `monthly_price` | Currency | Default 25; > 0; kept on the Subscription Plan |
| `currency` | Link Currency | Default USD; the platform Company's currency, two decimals |
| `gateway` | Select | `Test` (only adapter shipped) |
| `webhook_tolerance` | Int | Seconds, default 300, 30–3600 |
| `sales_tax_template` | Link Sales Taxes and Charges Template | Optional; on every Subscription |
| `deposit_account` | Link Account | Optional, of the platform Company; where payments land (default: its default bank/cash account) |
| `item` | Link Item | Read-only; created on enable ("Clinic Network Subscription", non-stock) |
| `plan` | Link Subscription Plan | Read-only; created on enable (Fixed Rate, monthly, `monthly_price`) |

Secrets are **not** fields: `clinic_billing_webhook_secret` is read from site config.

## Clinic Billing Profile — scope `platform` (new; one per clinic, named by `company`)

| Field | Type | Meaning |
| --- | --- | --- |
| `company` | Link Company | The clinic (unique) |
| `customer` | Link Customer | The platform's Customer for the clinic |
| `subscription` | Link Subscription | The clinic's ERPNext Subscription |
| `gateway` | Data | Adapter name |
| `gateway_customer` | Data | Gateway customer id (unique; how webhooks find the clinic) |
| `payment_method_on_file` | Check | Set by `payment_method.attached` |
| `last_event_created` | Int | Gateway time (Unix s) of the last applied payment event |
| `last_event_rank` | Int | 1 success, 0 failure (tie-break at equal times) |
| `last_event_id` | Data | Its gateway event id |
| `last_payment_status` | Select | ``, `Succeeded`, `Failed` |

All fields read-only in the form; written by `clinic_network.billing` only.

## Clinic Billing Event — scope `platform`, append-only (new)

Named `<gateway>:<gateway event id>` (the primary key is the dedup key).

| Field | Type |
| --- | --- |
| `gateway`, `event_id`, `event_type` | Data |
| `company` | Link Company |
| `invoice` | Link Sales Invoice |
| `payment` | Data (gateway payment id) |
| `amount` | Int (minor units), `currency` | Data |
| `occurred_at` | Int (gateway Unix s) |
| `received_at` | Datetime (server) |
| `outcome` | Select `Applied`, `Stale`, `Ignored`, `Rejected` |
| `detail` | Small Text (why; never card data or clinical content) |

`audit.refuse_change` / `audit.refuse_delete` as for Clinic Lifecycle Event.

## Upstream records (owned by the platform Company)

- **Customer** (one per clinic; `company` = platform Company, `customer_type` Company).
  `Clinic Account.customer` points to it.
- **Subscription** (party = that Customer; `company` = platform Company; plan × 1;
  `generate_invoice_at` = Beginning of the current subscription period; `submit_invoice` = 1;
  `start_date` = `trial_ends_on` for a Trial clinic, else today; no ERPNext trial fields, FR-003).
- **Item**, **Subscription Plan**: global reference data (classified already).
- **Sales Invoice**, **Payment Entry**: `company` = platform Company. These are `direct` DocTypes,
  so clinic members never match them (their clinic ≠ the platform Company).

## Patch

None: new DocTypes only; billing stays off until a person enables it.
