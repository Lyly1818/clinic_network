# Data Model: Clinic Account Lifecycle

Module: **Clinic Network**. Scope column refers to the scope registry.

## Clinic Account — scope `platform` (existing; fields added)

| Field | Type | Rules |
| --- | --- | --- |
| status | Select: Trial, Active, Past due, Suspended, Cancelled, Archived | default Trial; read-only; changed only by `lifecycle` |
| status_since | Datetime | read-only; when the current status began |
| trial_ends_on | Date | read-only; Trial only: created + `trial_days` |
| past_due_since | Date | read-only; Past due and Suspended |
| grace_ends_on | Date | read-only; Past due and Suspended: past due since + `grace_days` |
| suspended_on | Date | read-only; Suspended only |
| cancelled_on | Date | read-only; Cancelled and Archived |
| purge_due_on | Date | read-only; Cancelled and Archived: cancelled on + 90 days (only ever postponed) |
| purge_notice_30_on | Date | read-only; purge due − 30 days |
| purge_notice_7_on | Date | read-only; purge due − 7 days |
| archived_on | Date | read-only; Archived only |
| purged_on | Date | read-only; set by `mark_purged` (export/purge task) |

`lifecycle.LIFECYCLE_FIELDS` lists all of them; a save that changes any of them outside
`lifecycle` is refused (controller `validate`). `lifecycle.STATE_FIELDS` says which dates each
status keeps; the others are cleared on a transition.

## Clinic Lifecycle Event — scope `platform`, append-only (new)

| Field | Type | Rules |
| --- | --- | --- |
| company | Link Company | required (= the Clinic Account's name) |
| event | Select: Transition, Purge notice, Purged, Backfill | required (Backfill: the patch only) |
| from_status | Data | empty for a new account |
| to_status | Data | status after the event |
| reason | Small Text | required |
| source | Select: Signup, Billing, Scheduler, Platform Admin, Clinic, Migration | required |
| user | Link User | session user |
| timestamp | Datetime | now |
| notice_days | Int | Purge notice only: 90, 30 or 7 |

Naming: hash. Permissions: Platform Admin and System Manager read/report/export; nobody creates,
writes or deletes (rows are inserted by `lifecycle`; validate/on_trash refuse changes, like the
other append-only logs). Indexed on company. Extension point: `doc_events` `after_insert`.

## Clinic Lifecycle Settings — single, scope `platform` (new)

| Field | Type | Default | Rules |
| --- | --- | --- | --- |
| trial_days | Int | 30 | ≥ 1 |
| grace_days | Int | 14 | ≥ 1 |
| cancel_after_suspended_days | Int | 0 | ≥ 0; 0 = never |

Permissions: Platform Admin and System Manager read/write.

## Patch

`clinic_network.patches.v2_0.clinic_account_lifecycle_dates` (post model sync): for each
Clinic Account created before the lifecycle (no `status_since`), set `status_since` (now) and the
dates its status needs, counting from the patch day so no deadline lands in the past: Trial →
trial end = today + `trial_days`; Past due → since today, grace end = today + `grace_days`;
Suspended → suspended today, past due since today − `grace_days`, grace end today (as if its
grace period had just ended); Cancelled → cancelled today, purge due today + 90. An Archived
account not yet purged becomes **Cancelled** the same way (spec D10); an Archived account already
purged stays Archived and only gets `status_since`. Each account it changed gets an event with
source `Migration`: `Backfill` when its status is unchanged (spec D11), `Transition` for Archived →
Cancelled; Cancelled ones also get the 90-day purge notice.

`clinic_network.patches.v2_0.clinic_account_lifecycle_dates_corrections` (post model sync, after
the patch above): for sites that ran the first version of that patch. Clears the cancellation,
purge and archive dates of an Archived account that was purged before it was "cancelled" (only
the first patch did that), and gives a Suspended account without `past_due_since` the Past due
dates of a grace period ending on its `suspended_on`. Records a `Backfill` event per account it
corrects; finds nothing on a site that ran only the fixed patch.
