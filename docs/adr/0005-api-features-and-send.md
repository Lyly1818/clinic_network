# ADR-005: Plan features and messaging in `clinic_network.api`

- **Status**: Proposed, not implemented. Changing `clinic_network.api` is a person's decision
  (workflow §7). If accepted:
  - A1 (`034-solo-plans`) implements `has_feature`.
  - A3 (`036-messaging`) implements `send`.
  - Each updates the api contract and spec 3.7 in its own PR.
- **Date**: 2026-12-03, revised the same day after an independent review
  (`reviews/cn-pr54-adr-005-review.md`: H1–H3, M1–M6, L1–L3, nits)
- **Context documents**:
  - Solo Therapist Change Spec (approved 2026-12-03): Changes 1, 2, 3 and 7, and "Revised
    roadmap and task cards" (Wave 4).
  - [spec](../spec.md) sections 3.5, 3.6, 3.7 and 8.
  - [ADR-002](0002-clinic-network-api-v1-and-access-classes.md),
    [ADR-003](0003-lifecycle-in-the-public-api.md).
  - ADR-004 (a proposal, in mental_health at `specs/001-mh-routing-roles/adr-004-proposal.md`).
  - The messaging contract, `specs/036-messaging/contracts/messaging.md`.

## Context

The solo-therapist launch sells plans: Profile (free), Practice and Clinic. Each plan switches
features on, and clinical apps must honour them. Reminders, booking messages and check-ins also
need one way to message people over WhatsApp or email, with consent, logging and retries in one
place (spec 8).

Both live in `clinic_network`, and other apps may import only `clinic_network.api` (rule 2), so
the platform needs two new public functions.

Two earlier proposals shape them:

- **ADR-003** proposed `clinic_can()` / `clinic_status()` with no `company` argument, so a
  clinical app can't learn another clinic's status by naming it. Its open question asks how
  background work gets an answer. Option 4 reads: "Restore `company=None`, but only outside a
  request. Inside a request it must equal `current_clinic()` or be omitted."
- **ADR-003 and ADR-004** both call themselves v1.1. Neither is implemented.

Reminders and check-ins run as scheduler jobs, for every clinic, so a function with no `company`
argument can't serve them. Section 1 gives the rule for these two functions. It follows ADR-002's
access classes rather than option 4 word for word.

## Decision (proposed)

Add two functions to `clinic_network.api`. Both are additive, so this is a minor version.

```python
def has_feature(company: str, feature: str) -> bool:
	"""Whether the clinic's plan includes `feature`."""

def send(
	company: str,
	to: tuple[str, str],
	purpose: str,
	template: str,
	context: dict,
	*,
	channel: str | None = None,
	key: str | None = None,
	reference: tuple[str, str] | None = None,
) -> str:
	"""Queue a message to a person of a clinic. Returns the Clinic Message Log name."""
```

### 1. Who may name a company, by access class (ADR-002 decision 3)

| Caller (`tenancy.access()`) | `has_feature` | `send` |
| --- | --- | --- |
| `all`: Administrator, scheduler jobs, code inside `api.cross_clinic(reason)` | Any clinic | Any clinic |
| `clinic`: a clinic member, in a request or in a job they enqueued | `current_clinic()` only | `current_clinic()` only |
| `platform`: platform staff | Any clinic | Refused |
| Guest, and `nobody` (signed in with no clinic) | Public features only (`directory_profile`, `booking_page`), any clinic | Refused |

- **A refusal** raises `frappe.PermissionError`. A clinic member naming another clinic raises it
  too, so the bug shows instead of returning False.
- **Platform staff** reach a clinic's people only through support grants (spec 3.5), never
  through `send`.
- **Code acting for a Guest** sends from code that has validated its own input and runs inside
  `api.cross_clinic(reason)`, which is logged. Example: A6 acknowledging a booking request made
  on the public page.
- **Scheduler jobs** run as Administrator, class `all`. A job a clinic member enqueued runs as
  that member, class `clinic`.
- This settles ADR-003's open question for these two functions only. `clinic_can()` /
  `clinic_status()` remain ADR-003's, still undecided.
- `registered_modules(company)` in v1 already takes any `company` with no check. That is
  unchanged here, and worth revisiting under the same table.

### 2. `has_feature(company, feature)`

- **Feature names** are part of the contract: `directory_profile`, `booking_page`, `messaging`,
  `reminders`, `checkins`, `clinical_records`.
  - Adding one is a minor version; renaming or removing one is major.
  - An unknown name raises `ValueError`.
  - The change spec's `mental_health_clinical` becomes `clinical_records`, because clinic_network
    names no app (rule 2).
- **Data, not code:** each plan's feature list is the Clinic Billing Plan row (A1), so which plan
  includes what can change without an api change.
- **A clinic** (a Company with a Clinic Account) gets True when its plan includes the feature.
  - `plan_code` is mandatory. A1's patch sets `Clinic` on every existing account.
  - A missing value afterwards answers False and writes an Error Log. It doesn't fall back to
    every feature.
- **Anything that isn't a clinic**, existing or not, on a site that hosts clinics: False.
- **A site that hosts no clinics:** True for every Company. That is upstream single-company
  behaviour (ADR-002 decision 2).
- **Lifecycle isn't considered.** Suspension and `send()` (below) decide what a clinic may do.
- **`clinical_records` gates creating new clinical records and starting clinical workflows,
  nothing else.**
  - It never switches off a clinical app's permission rules or hides records that exist.
  - Reading, exporting and signing started notes, and every protection, stay as they are on any
    plan. A downgrade doesn't weaken them, and the clinic still reaches its own notes (spec 3.6).

### 3. `send(...)`

**Arguments.** `send()` checks them and raises `ValueError` for a bad one.

- **`to`:** the recipient, as `(doctype, name)`.
  - `Patient` and `User` are built in.
  - An app registers another kind through the `clinic_message_recipients` hook, for example a
    booking request that has no Patient yet (section 5).
  - The recipient must belong to `company`. Otherwise `frappe.PermissionError`, even for class
    `all`.
- **`purpose`:** one of `reminder`, `booking`, `checkin`, `followup`.
  - Sign-in codes and account receipts (`account`) aren't sent through `api`. clinic_network sends
    them itself, through the same log and providers, without the consent gate. A8 lives in
    clinic_network.
- **`template`:** a template clinic_network has registered for that purpose. Its declared
  variables must equal `context`'s keys exactly.
- **`channel`:** None, `"whatsapp"` or `"email"`. SMS is added later, as a minor version.
- **`reference`:** the record the message is about, for example `("Patient Appointment", name)`.
  It must belong to `company` and is handed back with inbound replies (the messaging contract).
- **`key`:** idempotency. A log with the same company and key is returned instead of sending
  again (section 4).

**What happens.**

1. A Clinic Message Log is written with status Queued.
2. The checks below run in order. The first that fails ends the log **Skipped** with its reason.
3. Otherwise a delivery job is queued after commit.
4. `send()` returns the log's name either way. Delivery failures never raise to the caller.

The checks:

1. **Lifecycle:** `lifecycle.can(company, "send_messages")`, a new capability in the matrix.
   - It is allowed in Trial, Active and Past due (spec 3.6 allows Past due everything), and
     refused in Suspended, Cancelled and Archived.
   - A site without clinics skips this check, as `lifecycle.can` already does for non-clinics.
   - clinic_network's internal `account` messages ask `sign_in` instead, so a Suspended clinic's
     clients can still get a sign-in code.
2. **Feature for the purpose:**
   - `reminder` needs `reminders`;
   - `checkin` needs `checkins`;
   - `booking` needs `booking_page`;
   - `followup` needs `messaging`.

   One table in clinic_network holds this, so a caller that forgets to check can't send a paid
   feature's messages.
3. **Consent** (section 5).
4. **A channel both sides have:**
   - WhatsApp first, when the clinic has connected a number and the recipient has one;
   - then email. Fallback happens only after a permanent failure.
   - `channel` limits this to one.

**Platform writes.** Log inserts and every later status change are platform writes, made as
class `all`. So suspension enforcement can't refuse the log row that records a refusal.

### 4. Delivery, retries, idempotency

- **The job** receives only the log's name. It runs as Administrator, inside
  `cross_clinic("messaging delivery")`.
- **Before each attempt** it re-runs the lifecycle and consent checks. If either now fails, the
  log ends Skipped.
- **Retries:** a temporary failure is retried 3 times with backoff (4 attempts in all). Then the
  log is Failed and joins the clinic admin's dead-letter list (spec 8). A failure the provider
  reports later (a WhatsApp `failed` status after Sent) is handled like a permanent failure at
  send time: with `channel=None`, one email fallback inside the same log.
- **The job catches its own exceptions** and records only the log name and the error class and
  code. Frappe's job error log would otherwise store the job's arguments.
- **`key`:**
  - It is stored in a column with a unique index on `(company, key)`, and **every log keeps its
    key**, Failed included. A job that runs again (A7's reminder job runs every 5 minutes) gets
    the Failed log back and sends nothing. Retries are the log's own attempts. A person's retry
    from the dead-letter list reuses the log. A caller that really wants a new attempt passes a
    new key. (Changed after the messaging contract's review, H3: freeing the key on Failed made
    a late failure send again on every run.)
  - Two runs racing on one key: the second hits the unique index and gets the first log.
  - A call with the same key but a different recipient, purpose or template raises `ValueError`.
  - **A Skipped log keeps its key.** The event was decided: a reminder refused for lack of consent
    isn't sent later under that key.

### 5. Where content goes, and consent

- **Content:**
  - **The Clinic Message Log** keeps the template name and variable keys. The values are kept on
    the log, encrypted with the clinic's key (`api.encrypt`), only until the log reaches a final
    status: Delivered, Read, Failed or Skipped, or 72 hours after Sent with no later status. Sent
    alone isn't final, because a later `failed` needs the values for the email fallback.
  - **Providers:**
    - frappe_whatsapp's WhatsApp Message row stores the parameters sent. It is classified
      `direct`, so it is read like any clinic record.
    - The email provider redacts the Email Queue row's body once it is sent, as clinical apps
      already do for sign-in mail.
  - **Sign-in codes** (`account`) are never stored readable anywhere: not in the log, not in
    Email Queue, not in Error Log (Change 7). A8's security review owns the test.
- **Consent through hooks, not `api`.** clinic_network can't read a clinical app's consent
  records. An app declares `clinic_messaging_consent = ["<app>.<module>.<function>"]`, the same
  pattern as `clinic_write_capability` (ADR-003 amendment 1). Each function is called as
  `fn(to, channel, purpose) -> bool | None`, with `to = (doctype, name)`.
  - **Any False** refuses the channel. An app returns False when the person has any consent
    record of that kind that isn't active (revoked, expired) or that disallows the channel. It
    returns None only when none has ever existed.
  - **Otherwise any True** allows the channel.
  - **All None** falls back to the recipient's own channel field: `communication_channels` on
    Patient, set at booking, or an app recipient's own field. That covers `reminder`, `booking`
    and `checkin`.
  - **`followup` needs an explicit opt-in** (POPIA, Change 6). The fallback never allows it, so
    it needs a True from a hook. Until an app provides that opt-in, `followup` sends nothing.
- **Recipient kinds:** `clinic_message_recipients = {"<DocType>": "<app>.<module>.<function>"}`.
  Each function is called as `fn(name) -> {"company", "whatsapp", "email", "language",
  "channels"}`, where `channels` is that record's own consent field.
- **Contact fields** and the clinic's email sending identity are named in the messaging contract,
  not here.

## Version

ADR-003, ADR-004 and this ADR all add to v1, and none is implemented yet. The version is fixed
when each is implemented: the first to merge becomes v1.1 and the next v1.2. Each records its
version in the api contract when it lands.

## Consequences

- Clinical apps gate new clinical work and their reminders and check-ins on `has_feature`,
  without reading the platform-scope Clinic Account. A plan change never weakens a protection.
- Every message to a clinic's people goes through one function or its internal `account` twin,
  with consent, lifecycle, plan, log and retries in one place. A clinical app can't send around
  them.
- Platform staff and Guests can't message anyone through the API. Members are held to their own
  clinic in requests and in their own jobs.
- Plan changes need no api change; only feature names are fixed.
- clinic_network owns templates. A clinical app that needs a new message asks the platform to add
  and approve the template. That is how the "no clinical content in templates" rule (spec 8) is
  enforced.
- A new lifecycle capability, `send_messages`, joins the matrix. Its name becomes part of the
  platform contract, under ADR-003's rule.

## For a person to decide

1. Accept the two functions, the access-class table (section 1) and the recipient model (`to`,
   plus the `clinic_message_recipients` hook).
2. Accept `clinical_records` in place of the change spec's `mental_health_clinical`.
3. Accept that `followup` sends nothing until a clinical app offers an explicit opt-in.
