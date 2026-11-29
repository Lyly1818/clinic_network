# ADR-003: Clinic lifecycle state in `clinic_network.api` (v1.1)

- **Status**: Proposed, not implemented. `clinic_network.api` is unchanged by
  `002-clinic-account-lifecycle`; adding to it is a person's decision (CLAUDE.md rule 3).
- **Date**: 2026-11-28; revised 2026-11-29 (independent review: the functions take no `company`
  argument, so a clinical app can't ask about another clinic)
- **Context documents**: [spec](../spec.md) section 3.6;
  [lifecycle contract](../../specs/002-clinic-account-lifecycle/contracts/lifecycle.md);
  [ADR-002](0002-clinic-network-api-v1-and-access-classes.md)

## Context

Wave 2 adds the Clinic Account lifecycle (Trial, Active, Past due, Suspended, Cancelled,
Archived) and a capability matrix in the internal module `clinic_network.lifecycle`. Generic
enforcement (blocking writes and new appointments for a Suspended clinic, banners) is built inside
`clinic_network` and needs no public interface.

Clinical apps will need it, though. Spec 3.6 lets a Suspended clinic "sign already-started
notes" while it can't write anything else; only the clinical app knows what a started note is and
when one is being signed, so it has to ask the platform whether the clinic may do that now. A
clinical app may also want to hide actions (new session, new prescription) rather than let the
generic block refuse them. Clinical apps may import only `clinic_network.api`.

## Decision (proposed)

Add two functions to `clinic_network.api`, a minor version (v1.1, additive):

```python
def clinic_can(capability: str) -> bool:
	"""Whether the current clinic (current_clinic()) may do `capability` in its current lifecycle
	status. Capabilities: sign_in, read, write, create_appointments, export, sign_started_notes.
	True when the request has no clinic (a platform user). Unknown capability: ValueError."""

def clinic_status() -> str | None:
	"""Lifecycle status of the current clinic (current_clinic()); None if the request has none."""
```

Both delegate to `clinic_network.lifecycle.can` / `status_of` with `current_clinic()`. They take
no `company` argument: a clinical app must not learn another clinic's status (whether it is
suspended, cancelled or behind on payment) by naming it, and the request's own clinic is the only
one it acts for. A platform feature that needs another clinic's status uses
`clinic_network.lifecycle` directly. Capability names become part of the public contract:
renaming or removing one is a major version; adding one is minor.

Not proposed: transitions or the event DocType in the public API. Clinical apps don't change a
clinic's subscription.

## Consequences

- Clinical apps can honour "sign already-started notes" during suspension without reading the
  Clinic Account (platform scope, which clinic members can't read anyway).
- Until accepted, the generic enforcement treats `sign_started_notes` on its own; a clinical app
  that needs it waits for this ADR.

### Open: background work isn't covered (for a person to decide)

Without a `company` argument, these functions only answer for the request's clinic. Outside a
request, `current_clinic()` is the acting user's clinic, and a scheduled job runs as
Administrator, who belongs to none: `clinic_can()` would return True for every clinic, so a
clinical app's scheduled job (reminders, reports) couldn't respect a Suspended or Cancelled
clinic. Options, not chosen here:

1. **Keep it request-only.** Document that a scheduled job gets no answer and must not rely on
   one. Simplest; clinical background work then ignores suspension.
2. **`clinic_can(capability, doc=None)`.** The clinic is taken from a record the caller already
   holds (`doc.company`); inside a request `assert_same_clinic(doc)` applies first, so a clinical
   app can only ask about its own clinic's records. A job asks per record it is about to act on.
3. **Run clinical jobs in a clinic context.** A platform helper runs a job once per clinic with
   `current_clinic()` set to it (and skips clinics that may not do the job's capability). Needs a
   new `api` context manager and every clinical job written that way.
4. **Restore `company=None`, but only outside a request.** Inside a request it must equal
   `current_clinic()` or be omitted. Smallest change; a clinical app can still ask about any
   clinic from a job.

## Amendment 1 (proposed, 005-suspension): enforcement needs no `api` change

- **Status**: Proposed with `005-suspension`; `clinic_network.api` is still unchanged.

Generic enforcement (`clinic_network/suspension.py`) now covers every capability, including
`sign_started_notes`, without any public function. A clinical app takes part through hooks that
name only its own functions, as `clinic_scope` and `clinic_modules` already do:

```python
clinic_modules = [{..., "appointment_doctypes": ["<its booking DocTypes>"]}]  # need create_appointments
clinic_write_capability = {"<Note DocType>": "<app>.notes.write_capability"}
# write_capability(doc, ptype) -> "sign_started_notes" | "write" | "create_appointments" | None
```

When a Suspended clinic saves a record of a classified DocType, enforcement asks the function
which capability the write needs; `sign_started_notes` is accepted only for a record that already
exists. The app decides what a "started note" is; enforcement decides whether the clinic may.

A function that returns `sign_started_notes` **must** compare the record with
`doc.get_doc_before_save()` and return it only when the saved version is an unsigned draft and
every changed field is one of the signing fields (status, signed by, signed on, signature).
Anything else it must classify as `write`: otherwise a Suspended clinic could edit a note's
content by "signing" it. Code review of the clinical app checks this; enforcement can't.

What the hook can't do is let the app's UI *ask* before acting (hide "New session" or "Sign"
buttons, explain why). `api.clinic_can()` / `api.clinic_status()` as proposed above remain the
way to do that; this amendment doesn't change the proposal, and accepting it is still a person's
decision. Until then a clinical app's UI learns of a refusal from the `ClinicLifecycleError`
message (HTTP 403) and the Desk banner.

The hook names and the capability names become part of the platform contract (the same
versioning rule: renaming one is a major version).
