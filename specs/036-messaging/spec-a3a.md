# A3a: `api.send` v1.2, the Clinic Message Log, email delivery (`036-messaging`)

Source: change spec "Lumen Solo Therapist Pivot", Change 3 and card A3; spec 8 (messaging), 3.6
(lifecycle), 3.7 (the api). Implements [ADR-005](../../docs/adr/0005-api-features-and-send.md) §1,
§3, §4 and §5 for `send`, and the [messaging contract](contracts/messaging.md) §1, §2 and §3,
without WhatsApp: frappe_whatsapp, the WhatsApp provider and the webhook are A3b and A3c.

## Decisions (a person, 2026-12-05)

- A3 is three PRs: **A3a** (this), **A3b** (frappe_whatsapp, WhatsApp provider), **A3c** (webhook,
  inbound).
- Contract §8 decision 4: a send that times out is not retried. The log is Failed with
  `provider_timeout` and goes on the dead-letter list, where a person decides.
- Contract §8 decision 1: sign-in codes (`send_account`) go by email only at launch.

## What A3a delivers

- `api.send(company, to, purpose, template, context, *, channel=None, key=None, reference=None)`,
  the api's v1.2 (`has_feature` was v1.1). Its rules are ADR-005's; this PR adds nothing to them.
- `clinic_network.messaging.send_account(company, to, template, context)`: the internal twin for
  `account` messages (contract §1).
- **Clinic Message Log** (`direct`) as in contract §1, plus one field: `channel_fixed` (Check), set
  when the caller named a channel, so the delivery job knows whether a WhatsApp failure may fall
  back to email.
- The template registry (`messaging/templates.py`) with the six launch templates in English.
  Placeholders are filled by plain substitution, not a template engine, so a value is never read
  as template code.
- Consent: the `clinic_messaging_consent` hook and the fallback to `Patient.communication_channels`
  (Custom Field, Table MultiSelect of **Clinic Message Channel**: `whatsapp`, `email`, `sms`).
- The lifecycle capability `send_messages` (Trial, Active, Past due).
- Providers: Email and Mock. WhatsApp is A3b: until then no clinic has a WhatsApp channel, and
  `channel=None` sends by email.
- Delivery: one job per log, retries after 1, 5 and 30 minutes (4 attempts), timeouts not retried,
  the email fallback after a permanent WhatsApp failure (exercised through Mock), and the
  dead-letter list: one Notification Log per Failed log to each of the clinic's Clinic Admins, and
  a "Failed messages" list in the Clinic Network workspace.

## Where A3a differs from the contract, and why

1. **An email log is final when Sent.** Email has no later status (no read receipt, no `failed`
   webhook), so its values are cleared at Sent instead of 72 hours later. WhatsApp logs keep the
   contract's rule (A3b).
2. **No "Retry" on the dead-letter list.** The contract clears a log's values when it is Failed,
   and also has "Retry" reuse the log, which needs them. Keeping values on Failed logs would break
   acceptance "No message content in logs". A3a ships the list and the notifications; a retry
   needs the caller to send again with a new key. For a person (below).
3. **A User recipient** (staff) has no channel field of its own, so with every consent hook
   answering None nothing is sent to them. Only Patient and app recipient kinds have a fallback.
4. **No `account` template is registered**: A8 adds them (contract §2). `send_account` is tested
   with a template the test registers.
5. **Stale logs.** An attempt is committed before the provider is called (contract §1). A log
   that has an attempt but no outcome an hour later is Failed with `no_outcome` (its message may
   have gone, so it is not retried, as with a timeout); a Queued log never attempted after ten
   minutes (a lost job) is enqueued again.

## Data

**Clinic Message Log**: the fields of contract §1, plus `channel_fixed` and `in_flight` (set while
a provider call is under way, so a second worker never sends the same log). The contract's `key`
column is `idempotency_key`: `key` is a reserved word in MariaDB, and Frappe's `add_unique` doesn't
quote it. Unique index on (`company`, `idempotency_key`); it is NULL when the caller passes no key,
so keyless logs don't collide. Index on `provider_message_id`. Permissions: Clinic Admin and System Manager read; the controller
refuses every insert and save that doesn't come from `messaging` (flag `clinic_messaging`).

**Clinic Message Channel** (`global`): one record per channel, named by it, created on install and
migrate. **Clinic Communication Channel** (child, `via_parent`): `channel` (Link Clinic Message
Channel). **Patient.communication_channels**: Custom Field, Table MultiSelect of it. Desk users
may select the channel records (to pick them on the Patient form) but not read them, so the
sidebar's "Message Channels" entry shows to System Managers only.

The Clinic Network workspace gets a "Failed messages" shortcut (the clinic's Failed logs, with
their count), beside Audit Log; the sidebar gets "Message Log" (clinic administration) and
"Message Channels" (platform settings).

## Acceptance (contract §7, the parts in A3a)

- [ ] Consent: with a hook allowing WhatsApp, `send()` delivers through Mock and the log reaches
      Sent; with it refusing, Skipped `no_consent:whatsapp` and Mock saw nothing. With every hook
      None, the Patient's `communication_channels` decides; `followup` is never allowed by it.
- [ ] Features and lifecycle: a Profile clinic's `reminder` is Skipped `feature_off:reminders`; a
      Suspended clinic's is Skipped `lifecycle:Suspended`, and its log row is still written.
- [ ] Who may send: a platform user's or Guest's `send()` raises PermissionError; a member naming
      another clinic, or a recipient or reference of another clinic, raises it too.
- [ ] Idempotency: two calls with one key make one log, also when the second loses the race at
      the unique index; a Failed or Skipped log keeps its key and a second call returns it and sends
      nothing; the same key with another recipient, purpose or template raises ValueError.
- [ ] Retries: a temporary failure is retried after 1, 5 and 30 minutes, then Failed; a timeout
      is Failed `provider_timeout` with no retry; a permanent WhatsApp failure with `channel=None`
      falls back to email once, in the same log, and not with `channel="whatsapp"`.
- [ ] Dead-letter: a Failed log notifies each of its clinic's Clinic Admins, and no other clinic's.
- [ ] Templates: no registered text contains a deny-listed clinical word; no variable is a
      credential; a context whose keys differ from the template's variables raises ValueError.
- [ ] No message content: after a final status no Clinic Message Log, Email Queue, Error Log or
      job argument holds a template value; the delivery job's only argument is the log name.
- [ ] Isolation: clinic A's Clinic Admin can't read clinic B's logs; nobody can write a log
      through the desk or REST.
- [ ] `send_account`: email only, no consent check, `sign_in` capability (a Suspended clinic's
      client still gets it), no value stored, and with `company=None` no log at all.

## For a person

- **Retry from the dead-letter list** (difference 2): either keep a Failed log's values,
  encrypted, for a short time so an admin can retry, or leave retries to the caller (a new key).
  A3a does the second.
- **The workspace list** is a link to the Failed logs, not a dashboard; A7 may want more.
