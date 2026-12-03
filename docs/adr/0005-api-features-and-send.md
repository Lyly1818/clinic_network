# ADR-005: Plan features and messaging in `clinic_network.api`

- **Status**: Proposed, not implemented. Changing `clinic_network.api` is a person's decision
  (workflow §7). If accepted, A1 (`034-solo-plans`) implements `has_feature` and A3
  (`036-messaging`) implements `send`. Each updates the api contract and spec 3.7 in its own PR.
- **Date**: 2026-12-03
- **Context documents**: Solo Therapist Change Spec (approved 2026-12-03), Changes 1 and 3 and
  "Revised roadmap and task cards" (Wave 4); [spec](../spec.md) sections 3.7 and 8;
  [ADR-002](0002-clinic-network-api-v1-and-access-classes.md);
  [ADR-003](0003-lifecycle-in-the-public-api.md); ADR-004 (proposal, in mental_health
  `specs/001-mh-routing-roles/adr-004-proposal.md`)

## Context

The solo-therapist launch sells plans (Profile free, Practice and Clinic paid). Each plan switches
features on, and clinical apps must honour them. For example, mental_health's clinical records
need `mental_health_clinical`, and its reminders need `reminders`. Reminders, booking messages and
check-ins also need one way to message a client over WhatsApp or email, with consent, logging and
retries in one place (spec 8).

Both live in `clinic_network`, and other apps may import only `clinic_network.api` (rule 2). So
the platform needs two new public functions.

Two earlier proposals shape them:

- **ADR-003** proposed `clinic_can()` / `clinic_status()` with no `company` argument, so a
  clinical app can't learn another clinic's status by naming it. It left open how a background
  job asks: its option 4 is "`company` allowed, but inside a request it must be the request's
  clinic".
- **ADR-003 and ADR-004** both call themselves v1.1. Neither is implemented.

Reminders and check-ins run as scheduled jobs, for every clinic. A function with no `company`
argument can't serve them, so this ADR takes ADR-003's option 4 for its own two functions.

## Decision (proposed)

Add two functions to `clinic_network.api`. Both are additive, so this is a minor version.

```python
def has_feature(company: str, feature: str) -> bool:
	"""Whether the clinic's plan includes `feature`."""

def send(
	company: str,
	patient: str,
	purpose: str,
	template: str,
	context: dict,
	*,
	channel: str | None = None,
	key: str | None = None,
) -> str:
	"""Queue a message to a clinic's client. Returns the Clinic Message Log name."""
```

### 1. Who may name a company (both functions)

- **A clinic member, in a request:** `company` must be `current_clinic()`. Naming another clinic
  raises `frappe.PermissionError`, instead of returning False, so the bug shows.
- **Anyone else may name any clinic:** Administrator, platform users, scheduled jobs and Guest.
  - Scheduled jobs run as Administrator, so a reminder job can ask about each clinic.
  - A Guest can find out whether a clinic offers booking from its public profile anyway.
- **Inside `api.cross_clinic(reason)`:** any clinic, logged as today.

This settles ADR-003's open question only for these two functions. `clinic_can()` /
`clinic_status()` remain ADR-003's, still undecided.

### 2. `has_feature(company, feature)`

- **Feature names** are part of the contract: `directory_profile`, `booking_page`, `messaging`,
  `reminders`, `checkins`, `mental_health_clinical`. Adding one is a minor version; renaming or
  removing one is major. An unknown name raises `ValueError`.
- **Where the answer comes from:** each plan's feature list is data, the `features` of its Clinic
  Billing Plan row (A1). Which plan includes which feature can change without an api change.
- **A clinic** (a Company with a Clinic Account) gets True when its plan includes the feature.
  - A clinic with no `plan_code` counts as the Clinic plan. That plan has every feature, so clinics
    that exist before A1's patch keep working, and the patch sets the field.
- **Not a clinic:**
  - A Company without a Clinic Account, on a site that hosts clinics: False (fail closed).
  - A site that hosts no clinics: True for every Company. That's upstream single-company
    behaviour, as ADR-002 decision 2 keeps it, so mental_health still works there.
- **Lifecycle isn't considered.** A Suspended clinic on Practice still "has" `reminders`; the
  suspension rules and `send()` (below) decide what it may do. Mixing the two would make a plan
  question depend on payment state.

### 3. `send(...)`

- **Arguments:** `send()` checks them and raises `ValueError` for a bad one.
  - `purpose`: one of `reminder`, `booking`, `checkin`, `followup`, `account`.
  - `template`: a registered, platform-approved template. Its declared variables must equal
    `context`'s keys exactly.
  - `channel`: None, `"whatsapp"` or `"email"`. SMS is added later, as a minor version.
- **The patient** must be the clinic's (`Patient.company == company`); otherwise
  `frappe.PermissionError`.
- **What it returns:** a Clinic Message Log is written at once with status Queued, and
  `send()` returns its name. Delivery runs in a background job after commit. Delivery failures
  never raise to the caller: the job retries 3 times with backoff, then the log ends Failed and
  joins the clinic admin's dead-letter list (spec 8).
- **What it refuses:** these checks run in order, and the first that fails ends the send. The log
  ends **Skipped** with its reason, and `send()` still returns the log's name:
  1. **Lifecycle:** Suspended, Cancelled or Archived clinics send nothing. Trial, Active and Past
     due clinics send. (For a person to confirm: should Past due send?)
  2. **Feature for the purpose:**
     - `reminder` needs `reminders`.
     - `checkin` needs `checkins`.
     - `booking` needs `booking_page`.
     - `followup` needs `messaging`.
     - `account` (sign-in codes, receipts) needs none.

     One table in `clinic_network` holds this, so a caller that forgets to check can't send a
     paid feature's messages.
  3. **Consent:** an app answers through a hook (below), and otherwise the Patient's
     `communication_channels`. With no answer, nothing is sent (fail closed).
  4. **A channel the clinic and client both have:** WhatsApp first if the clinic has connected a
     number and the client has one, then email. `channel` limits this to one. Fallback happens
     only when the first channel fails permanently.
- **`key` (idempotency):** a scheduled job may call `send()` again for the same event. With a
  `key`, a log of the same company and key that isn't Failed is returned instead of sending
  again. (This adds `key` to the change spec's signature.)
- **No message content is stored.** The log keeps the template name and variable keys, not their
  values. The values travel only in the background job's arguments.

### 4. Consent comes from apps through a hook, not through `api`

clinic_network can't read MH Consent: it doesn't depend on mental_health. Apps declare
`clinic_messaging_consent = ["<app>.<module>.<function>"]`, the same pattern as
`clinic_write_capability` (ADR-003 amendment 1). Each function is called as
`fn(patient, channel, purpose) -> bool | None`:

- **Any False:** the channel is refused.
- **Otherwise any True:** the channel is allowed.
- **All None:** the Patient custom field `communication_channels` decides, which is set at booking
  for non-MH clients.

mental_health answers from the client's active MH Consent of type Communication (`allow_whatsapp`,
`allow_email`, `allow_sms`) when the patient has MH records, and None otherwise. The hook's name
and signature are platform contract, under the same versioning rule.

Inbound messages (Confirm and Reschedule buttons, replies to booking references) reach apps
through hooks too. That is the messaging contract's to define, not `api`'s.

## Version

ADR-003, ADR-004 and this ADR all add to v1, and none is implemented yet. The version is fixed
when each one is implemented: the first to merge becomes v1.1 and the next v1.2. Each records its
version in the api contract when it lands.

## Consequences

- mental_health gates its clinical records and its reminders and check-ins on `has_feature`
  without reading the Clinic Account or plan, which are platform scope.
- Every client message goes through one function, with consent, lifecycle and the plan checked in
  one place, and a log row per message. A clinical app can't send around them.
- Scheduled jobs can ask about any clinic. That is acceptable because a job runs platform code and
  each clinic's feature list is not sensitive.
- A clinic member's code still can't name another clinic in a request.
- Plan changes need no api change; only feature names are fixed.
- clinic_network owns templates. A clinical app that needs a new message asks the platform to add
  and approve the template. That is how the "no clinical content in templates" rule (spec 8) is
  enforced.

## For a person to decide

1. Accept the two functions and the company rule (section 1).
2. Should a Past due clinic still send messages?
3. Add `key` to `send()`'s signature (idempotency for scheduled jobs)?
4. May a Guest call `has_feature` for any clinic, or only clinic_network's own public endpoints?
