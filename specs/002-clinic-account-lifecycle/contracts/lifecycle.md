# Contract: Clinic Account lifecycle (`clinic_network.lifecycle`)

Internal to `clinic_network` (not part of `clinic_network.api`; see
[ADR-003](../../../docs/adr/0003-lifecycle-in-the-public-api.md), proposed). The Wave 2 tasks
(provisioning, billing, suspension and banners, export and purge, GDPR records, directory) build
on this page. Source spec: sections 3.5, 3.6, 5.1.

`clinic_network/lifecycle.py` is **the only way to change a Clinic Account's status** or its
lifecycle dates. Saving those fields any other way (form, REST, `doc.save()`, data import) is
refused, for every user including Administrator.

## States

| Status | Meaning | Dates set while in it |
| --- | --- | --- |
| `Trial` | Signed up, not paying yet | `trial_ends_on` |
| `Active` | Paying | — |
| `Past due` | A payment failed; grace period running | `past_due_since`, `grace_ends_on` |
| `Suspended` | Grace period over; read, export and finish notes only | `past_due_since`, `grace_ends_on`, `suspended_on` |
| `Cancelled` | Contract ended; 90-day export window, data held encrypted | `cancelled_on`, `purge_due_on`, `purge_notice_30_on`, `purge_notice_7_on` |
| `Archived` | Export window over; nothing is accessible; purge due or done | the Cancelled dates, `archived_on`, `purged_on` (set at purge) |

Every account also has `status_since` (Datetime the current status began). Dates of states the
account is no longer in are cleared; the history is in the event log below. All `*_on` dates
mean "the day this happens": the daily job acts when the date is today or earlier.

## Allowed transitions

`lifecycle.TRANSITIONS` (anything else raises `lifecycle.IllegalTransition`):

| From \ To | Trial | Active | Past due | Suspended | Cancelled | Archived |
| --- | --- | --- | --- | --- | --- | --- |
| *(new account)* | ✓ default | ✓ | | | | |
| Trial | | ✓ payment | ✓ trial ended unpaid, payment failed | | ✓ | |
| Active | | | ✓ payment failed | | ✓ | |
| Past due | | ✓ payment | | ✓ grace ended | ✓ | |
| Suspended | | ✓ payment | | | ✓ | |
| Cancelled | | ✓ reactivated before purge | | | | ✓ export window ended |
| Archived | | | | | | *(terminal)* |

A transition to the current status is a no-op (returns `None`, records nothing), so retried
payment webhooks are safe.

Two transitions are also **time-guarded, whoever asks** (scheduler or platform admin):
Past due → Suspended only once `grace_ends_on` has come, and Cancelled → Archived only once
`purge_due_on` has come and the 7-day purge notice went out at least 7 days earlier. Nobody can
cut a clinic's export window or grace period short.

## Capabilities

`lifecycle.can(company, capability) -> bool`. Capabilities (`lifecycle.CAPABILITIES`):

| Capability | Trial | Active | Past due | Suspended | Cancelled | Archived |
| --- | --- | --- | --- | --- | --- | --- |
| `sign_in` | ✓ | ✓ | ✓ | ✓ | ✓ | |
| `read` | ✓ | ✓ | ✓ | ✓ | | |
| `write` | ✓ | ✓ | ✓ | | | |
| `create_appointments` | ✓ | ✓ | ✓ | | | |
| `export` | ✓ | ✓ | ✓ | ✓ | ✓ | |
| `sign_started_notes` | ✓ | ✓ | ✓ | ✓ | | |
| `send_messages` | ✓ | ✓ | ✓ | | | |

- A Company with no Clinic Account (the platform's own Company, or `None`) isn't a clinic:
  `can()` returns `True` for it. The lifecycle never restricts non-clinics.
- An unknown capability name raises `ValueError` (a typo must not silently allow or deny).
- `send_messages` (ADR-005 §3, specs/036-messaging) gates `api.send`. The platform's own `account`
  messages (sign-in codes) ask `sign_in` instead, so a Suspended clinic's clients still get them.
- `write` excludes creating appointments and signing started notes, which have their own
  capability: a Suspended clinic can't `write` but can `sign_started_notes`. Enforcement treats
  "sign a note that was started before suspension" as its own path.
- Cancelled: `sign_in` is there only so the clinic can download its export; enforcement limits
  what a signed-in user of a Cancelled clinic can open to the export.
- The billing banner (Past due) and the suspended/cancelled notices are chosen from `status_of()`
  by the suspension-and-banners task; they aren't capabilities.

`lifecycle.capabilities(company) -> dict[str, bool]` returns the whole row.

This module only answers; **enforcement across the site (blocking writes, appointments, sign-in,
banners) belongs to the suspension-and-banners task.**

## Functions

```python
from clinic_network import lifecycle

lifecycle.status_of(company) -> str | None             # None: not a clinic
lifecycle.deadlines(company) -> dict | None            # status, trial_ends_on, grace_ends_on,
                                                       # suspended_on, purge_due_on (banners, notices)
lifecycle.can(company, capability) -> bool
lifecycle.capabilities(company) -> dict[str, bool]
lifecycle.allowed_next(status) -> tuple[str, ...]

lifecycle.transition(company, to_status, reason, source, *, expected_from=None) -> Document | None
lifecycle.payment_succeeded(company, reason) -> Document | None   # billing
lifecycle.payment_failed(company, reason) -> Document | None      # billing
lifecycle.cancel(company, reason, source) -> Document | None
lifecycle.purge_allowed(company) -> bool                         # export/purge task
lifecycle.mark_purged(company, reason, source="Scheduler") -> Document
```

- `transition` locks the account row (`SELECT ... FOR UPDATE`), checks the table, sets the dates,
  saves the account and inserts a **Clinic Lifecycle Event**, all in the caller's transaction and
  inside a savepoint: if anything fails (including a listener), the change and its event are
  undone and the error propagates. Undoing it also drops the work queued inside it to run after
  commit (`frappe.db.before_commit` / `after_commit`, so `enqueue(..., enqueue_after_commit=True)`
  jobs, and `publish_realtime(..., after_commit=True)` messages): Frappe's rollback to a savepoint
  keeps those queues, and the caller may still commit. Queued webhooks are dropped too. If the
  database transaction was lost (deadlock, lock timeout), `transition` raises
  `clinic_network.transaction.TransactionLost` instead: the whole transaction is undone and
  nothing it queued will run. **A listener or helper that catches errors to carry on must
  re-raise `TransactionLost`**; the transaction can't be used again. It returns the event, or
  `None` for a no-op.
- `expected_from`: if given and the account isn't in that status once its row is locked,
  `transition` does nothing and returns `None`. It must be one of `STATUSES` (a typo such as
  `"Past Due"` raises rather than silently matching nothing). Pass it whenever you decide on a transition from
  a status you read earlier (a listing, a webhook payload): otherwise a clinic that paid in the
  meantime could be moved on from its new status.
- The row lock reads the latest committed row. With MariaDB's snapshot isolation (on by default
  since 11.6, so on the pinned 11.8), a transaction that had already read the account before
  another request changed it gets `frappe.QueryDeadlockError` (error 1020) instead: roll back and
  retry. The daily job logs it for that account and retries it the next day.
- Listeners may call `transition()` themselves (savepoints are uniquely named). `reason` is required. `source` is one of
  `lifecycle.SOURCES`: `Signup`, `Billing`, `Scheduler`, `Platform Admin`, `Clinic`, `Migration`.
- It doesn't check the session user's permission: callers authorise their actor (a verified
  payment webhook, a clinic admin's cancel button). The one whitelisted entry point,
  `clinic_network.lifecycle.change_status(company, status, reason, expected_from)`, is for
  Platform Admin (and System Manager) and records source `Platform Admin`. `expected_from` is the
  status the admin saw (the form sends `frm.doc.status`); if the clinic has moved on since (it
  paid while the admin was cancelling it), the call raises `lifecycle.StaleStatus` and changes
  nothing, so the admin reloads and decides again.
- `payment_succeeded`: Trial / Past due / Suspended → Active; already Active → no-op; Cancelled
  or Archived → `IllegalTransition` (reactivating a cancelled clinic is a person's decision, made
  with `transition(..., "Active", ...)`).
- `payment_failed`: Trial / Active → Past due; already Past due or Suspended → no-op (the grace
  period isn't restarted); Cancelled / Archived → no-op.
- `purge_allowed(company)`: Archived, not yet purged, `purge_due_on` reached **and** the 7-day
  purge notice sent at least 7 days earlier.
- `mark_purged`: only while `purge_allowed(company)` is True; sets `purged_on` and records an event `Purged`. It deletes nothing: the purge
  itself is the export/purge task's, which checks `purge_allowed` before deleting anything.
- `deadlines` doesn't check permissions (clinic members can't read Clinic Account). A
  whitelisted wrapper around it (for a banner) **must take the company from
  `api.current_clinic()`, never from a client argument**, so a clinic sees only its own.
- Errors: `lifecycle.IllegalTransition` and `lifecycle.StaleStatus` (both `frappe.ValidationError`),
  `frappe.DoesNotExistError` for a Company without a Clinic Account.

## Time-based transitions (daily job `clinic_network.lifecycle.daily`)

**Scheduler only.** `daily()` commits after each account, so never call it from a request, a
listener or other code that expects to roll back; tests replace `lifecycle._commit`.

In this order. The listing is unlocked, so each account is re-checked under its row lock
(status and date) before anything changes; each runs in its own savepoint and is **committed on
its own**, so a failure (logged in Error Log) or a deadlock costs only that account's step, and a
row lock is held only while that account is processed. A failed account's after-commit work is
dropped with its step, so the commit that follows doesn't send it (nor again on each retry). A
lost transaction that was rolled back in full costs that account's step only; one that couldn't
be rolled back stops the run (`TransactionLost`), to be retried the next day:

1. Trial with `trial_ends_on` ≤ today → Past due ("Trial ended without payment").
2. Past due with `grace_ends_on` ≤ today → Suspended ("Grace period ended").
3. Suspended for `cancel_after_suspended_days` or more → Cancelled, only when that setting is
   above 0. It is 0 (never) by default: non-payment alone never starts the purge clock.
4. Cancelled or Archived, not purged: purge notices that are due (below); then a Cancelled
   account → Archived when `purge_due_on` ≤ today and the 7-day notice went out at least 7 days
   ago. (Archived accounts get notices too: one patched in as Archived still gets its 30- and
   7-day notices before purge is allowed.)

### Purge notices

A Clinic Lifecycle Event with `event = "Purge notice"` and `notice_days` 90 (at cancellation,
inserted by the transition itself), 30 and 7 (inserted by the daily job on or after
`purge_notice_30_on` / `purge_notice_7_on`). Each is recorded once per cancellation (a
reactivation followed by a new cancellation starts a new cycle). If a notice
goes out late (the scheduler was down), `purge_due_on` moves later so the clinic still gets the
full 30 or 7 days: the purge date is only ever postponed, never brought forward. **Sending the
email or in-app message is the listener's job** (export/purge task), not this module's.

## Constants and fields

`lifecycle.STATUSES`, `TRANSITIONS`, `CAPABILITIES`, `ALLOWED` (status → capabilities),
`SOURCES`, `STATE_FIELDS` (status → dates it keeps), `LIFECYCLE_FIELDS` (every guarded field).
Use the constants (`lifecycle.SUSPENDED`, ...) rather than string literals.

## Settings: Clinic Lifecycle Settings (single, platform)

| Field | Default | Rule |
| --- | --- | --- |
| `trial_days` | 30 | ≥ 1; sets `trial_ends_on` when an account starts in Trial |
| `grace_days` | 14 | ≥ 1; sets `grace_ends_on` on entering Past due |
| `cancel_after_suspended_days` | 0 | ≥ 0; 0 = never cancel automatically |

`lifecycle.PURGE_AFTER_DAYS = 90` and `lifecycle.PURGE_NOTICE_DAYS = (30, 7)` are constants, not
settings: the 90-day window is contractual (spec 3.6). Changing a setting doesn't move dates
already set.

## Reacting to transitions (extension point)

Every transition, purge notice and purge inserts one **Clinic Lifecycle Event** (append-only,
platform scope). React to them with ordinary `doc_events` in your own `hooks_parts/<feature>.py`;
no edit to lifecycle files is needed:

```python
# clinic_network/hooks_parts/banners.py
doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.banners.on_lifecycle_event"},
}
```

```python
def on_lifecycle_event(event, method=None):
	if event.event == "Transition" and event.to_status == "Suspended":
		...
```

Only `lifecycle` can insert events (any other insert is refused, even with
`ignore_permissions`), and the server sets `user` and `timestamp`: a backdated notice can't
unlock an early purge.

### What stops other ways round the lifecycle

- `save()` from any path (form, REST, import, code): the controller's `validate` guard.
- `doc.db_set(...)` of a lifecycle field, whatever the field name expression: refused by
  `ClinicAccount.db_set` at runtime (`lifecycle.py` never calls `db_set`).
- Semgrep rule `clinic-lifecycle-fields-outside-lifecycle` (outside `lifecycle.py` and
  `patches/`): `frappe.db.set_value("Clinic Account", ...)` naming a lifecycle field, or with
  fields that aren't one literal name (a dict, a variable, `field=` keyword) or `dt=` keyword;
  `db_set` with a literal lifecycle date field; `frappe.db.bulk_update("Clinic Account", ...)`;
  `frappe.qb.update("Clinic Account")` / `DocType("Clinic Account")`; setting
  `flags.lifecycle_change` or `flags.from_lifecycle` (attribute, subscript, `setattr`,
  `setdefault`, `update(...)`, or a new `flags` dict naming them); creating a Clinic Lifecycle
  Event (`frappe.get_doc({"doctype": ...})`, `new_doc`, `bulk_insert`); any `db_insert()`, which
  skips every controller check (a backdated purge notice inserted that way could unlock an early
  purge); and any `db_update()`, which skips `validate` and the `db_set` guard.
- **Known limits** (review catches these, nothing else does): `frappe.qb.update(<variable>)`,
  `frappe.qb.into(...)`, a doctype or flag name held in a
  variable (`frappe.db.set_value(dt, ...)`, `setattr(doc.flags, name, ...)`), copying a document's
  `flags` wholesale, and raw SQL inside `api.cross_clinic(...)`.

Event fields: `company`, `event` (`Transition`, `Purge notice`, `Purged`, `Backfill`),
`from_status` (empty for a new account), `to_status`, `reason`, `source`, `user`, `timestamp`,
`notice_days` (purge notices only).

`Backfill` is recorded only by the migration patch, for an account that existed before the
lifecycle and only got its dates (`from_status` = `to_status`, source `Migration`): no status
changed, so a listener reacting to `Transition` events doesn't fire. A pre-lifecycle Archived
account that was never purged really changes status (to Cancelled, spec D10) and gets a
`Transition` event and its 90-day purge notice like any cancellation.

Rules for listeners:

- They run inside the transition's transaction, after the account is saved: `status_of()` already
  returns the new status. If a listener raises, the whole transition rolls back (and the daily job
  logs it and retries the account tomorrow). Keep them quick and idempotent; don't commit.
- Slow or external work (email, DNS, payment gateway) goes in
  `frappe.enqueue(..., enqueue_after_commit=True)` (or `publish_realtime(..., after_commit=True)`),
  so it runs only if the transition commits: if the transition is undone, the lifecycle drops what
  its listeners queued.
- Check `event.event` before `to_status`: `Purge notice`, `Purged` and `Backfill` events carry a
  `to_status` too.
- A new account produces a `Transition` event with an empty `from_status` and source `Signup`.
  Provisioning may set `doc.flags.lifecycle_reason` before `insert()` to word its reason. A new
  account is inserted in Trial (default) or Active; any other initial status is refused, and the
  lifecycle dates are computed, not taken from the inserted values.
