# ADR-003: Clinic lifecycle state in `clinic_network.api` (v1.1)

- **Status**: Proposed, not implemented. `clinic_network.api` is unchanged by
  `002-clinic-account-lifecycle`; adding to it is a person's decision (CLAUDE.md rule 3).
- **Date**: 2026-11-28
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
def clinic_can(capability: str, company: str | None = None) -> bool:
	"""Whether the clinic (default: current_clinic()) may do `capability` in its current
	lifecycle status. Capabilities: sign_in, read, write, create_appointments, export,
	sign_started_notes. True for a Company that isn't a clinic. Unknown capability: ValueError."""

def clinic_status(company: str | None = None) -> str | None:
	"""Lifecycle status of the clinic (default: current_clinic()); None if not a clinic."""
```

Both delegate to `clinic_network.lifecycle.can` / `status_of`. Capability names become part of
the public contract: renaming or removing one is a major version; adding one is minor.

Not proposed: transitions or the event DocType in the public API. Clinical apps don't change a
clinic's subscription.

## Consequences

- Clinical apps can honour "sign already-started notes" during suspension without reading the
  Clinic Account (platform scope, which clinic members can't read anyway).
- Until accepted, the generic enforcement treats `sign_started_notes` on its own; a clinical app
  that needs it waits for this ADR.
