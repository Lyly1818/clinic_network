# Feature Specification: Clinic Account Lifecycle (Wave 2, sequential step)

**Feature Branch**: `002-clinic-account-lifecycle`

**Created**: 2026-11-28

**Status**: Draft

**Input**: "Implement Wave 2's first, sequential step in clinic_network: Clinic Account lifecycle
states. A small, documented contract that the six parallel Wave 2 tasks (provisioning, billing,
suspension and banners, export and purge, GDPR records, directory) build on."

Source spec sections: 3.5 (platform admin area: billing, per-clinic data tools), 3.6
(subscription lifecycle), 5.1 (Clinic Account), 12 (Phase 2: "A failed payment moves the clinic
through Past due to Suspended, with export still available").

Contract for the parallel tasks: [contracts/lifecycle.md](contracts/lifecycle.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic's status changes only along allowed paths, and every change is recorded (Priority: P1)

A clinic's subscription status decides what the clinic may do with its clinical records. The
status changes only through the lifecycle (signup, payment, the daily job, a platform admin, the
clinic cancelling) and only along the transitions of spec 3.6. Every change records who made it,
when, from which status, to which status and why.

**Why this priority**: a status set by hand, or to a state that skips a step (Active straight to
Archived), could cut a clinic off from its records or start the purge clock. The record of changes
is the evidence when a clinic disputes a suspension.

**Independent Test**: create a Clinic Account, drive it through each allowed transition and try
every disallowed one; try editing the status through the document, the REST API and as
Administrator.

**Acceptance Scenarios**:

1. **Given** a new Clinic Account, **When** it is created without a status, **Then** it is in
   Trial with a trial end date, and a creation event is recorded.
2. **Given** an Active clinic, **When** a payment fails, **Then** it moves to Past due with a
   grace end date `grace_days` later, and the event records user, time, from, to and reason.
3. **Given** an Active clinic, **When** code asks to move it to Archived (or Suspended),
   **Then** the change is refused and nothing is recorded.
4. **Given** any clinic, **When** anyone (including Administrator) edits its status or a
   lifecycle date directly, **Then** the save is refused.
5. **Given** a Past due clinic, **When** a payment succeeds, **Then** it returns to Active and
   the Past due dates are cleared.
6. **Given** a transition to the status the clinic already has, **When** it is requested (a
   retried webhook), **Then** nothing changes and nothing is recorded.
7. **Given** a transition without a reason, **When** it is requested, **Then** it is refused.
8. **Given** a clinic member or a Platform Billing user, **When** they call the platform admin's
   status endpoint, **Then** they are refused; a Platform Admin succeeds.

---

### User Story 2 - Time moves a clinic through grace, suspension and archive without anyone acting (Priority: P1)

A daily job ends trials that weren't paid, suspends clinics whose grace period is over, and,
after cancellation, sends the purge notices and archives the clinic when the 90-day export window
ends.

**Why this priority**: the Phase 2 acceptance criterion ("a failed payment moves the clinic
through Past due to Suspended, with export still available") depends on it.

**Independent Test**: set the dates of test accounts in the past and run the job; check the
resulting statuses, events and notices. Run it twice: the second run changes nothing.

**Acceptance Scenarios**:

1. **Given** a Past due clinic whose grace end date is today or earlier, **When** the daily job
   runs, **Then** it is Suspended and can still read and export its records.
2. **Given** a Trial clinic whose trial end date has passed, **When** the job runs, **Then** it is
   Past due (it gets the grace period, it isn't suspended at once).
3. **Given** a Suspended clinic and the default settings, **When** the job runs any number of
   days later, **Then** it stays Suspended: non-payment alone never starts the purge clock.
4. **Given** `cancel_after_suspended_days` set to N > 0 and a clinic Suspended N days ago,
   **When** the job runs, **Then** it is Cancelled with a purge due date 90 days later.
5. **Given** a clinic Cancelled today, **Then** a 90-day purge notice event exists; **When** the
   job runs 60 and 83 days later, **Then** a 30-day and a 7-day notice event are recorded once
   each.
6. **Given** the 30-day notice was missed (scheduler down) and goes out 10 days late, **Then** the
   purge due date moves so the clinic still gets 30 days; it never moves earlier.
7. **Given** a Cancelled clinic whose purge due date has passed and whose notices went out,
   **When** the job runs, **Then** it is Archived and can do nothing.
8. **Given** one account whose transition fails (a listener raises), **When** the job runs,
   **Then** the failure is logged, that account is unchanged, and the other accounts still move.

---

### User Story 3 - Other features ask what a clinic may do and react to changes without editing lifecycle code (Priority: P1)

The suspension, billing, export/purge and directory tasks ask "may this clinic do X now?" and
react to status changes, through a documented capability matrix and event.

**Why this priority**: six parallel tasks depend on it; without one contract each would read the
status string and re-derive spec 3.6 differently.

**Independent Test**: for each status, check every capability against spec 3.6; register a
listener through a hooks part and check it runs on a transition.

**Acceptance Scenarios**:

1. **Given** a clinic in each status, **When** each capability (`sign_in`, `read`, `write`,
   `create_appointments`, `export`, `sign_started_notes`) is asked, **Then** the answers match
   the matrix in contracts/lifecycle.md.
2. **Given** a Company that isn't a clinic, **When** any capability is asked, **Then** it is
   allowed (the lifecycle never restricts non-clinics).
3. **Given** an unknown capability name, **When** it is asked, **Then** an error is raised.
4. **Given** a listener registered with `doc_events` on Clinic Lifecycle Event, **When** a
   transition happens, **Then** the listener sees the event and the account's new status; if it
   raises, the transition is rolled back.

### Edge Cases

- Two transitions at once (a payment webhook and the daily job): the account row is locked, so
  the second sees the first's result and is checked against it; the daily job also re-checks
  status and date under the lock (`expected_from`), so a clinic that paid after the job listed it
  is left alone.
- Purge of an account that isn't Archived, or whose purge date hasn't come: `purge_allowed()` is
  False and `mark_purged` refuses.
- Reactivating a Cancelled clinic before purge (Cancelled → Active): allowed for a person (platform
  admin), clears the purge dates; a later cancellation starts a new 90-day window and new notices.
- Accounts created before this feature: a patch fills in the dates their status needs, counting
  from the patch day (never earlier).
- Settings changed: dates already set don't move.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Clinic Account status MUST be one of Trial, Active, Past due, Suspended, Cancelled,
  Archived (spec 3.6, 5.1).
- **FR-002**: Status MUST change only through `clinic_network.lifecycle`; any other save that
  changes status or a lifecycle date MUST be refused, for every user.
- **FR-003**: Only the transitions in contracts/lifecycle.md are allowed; others MUST raise
  `IllegalTransition` and change nothing. A new account starts in Trial (default) or Active.
- **FR-004**: Every transition MUST insert an append-only Clinic Lifecycle Event with company,
  from, to, reason (required), source, user and timestamp, in the same transaction as the change.
- **FR-005**: Entering a state MUST set its dates: trial end (Trial), past-due-since and grace end
  (Past due), suspended-on (Suspended), cancelled-on, purge due = cancellation + 90 days and the
  30- and 7-day notice dates (Cancelled), archived-on (Archived). Dates of states left are cleared.
- **FR-006**: A platform settings record MUST hold `trial_days` (default 30), `grace_days`
  (default 14) and `cancel_after_suspended_days` (default 0 = never), editable by Platform Admin.
- **FR-007**: A daily job MUST apply the time-based transitions of contracts/lifecycle.md, each
  account in isolation, idempotently.
- **FR-008**: Purge notices MUST be recorded at cancellation and 30 and 7 days before purge, once
  each per cancellation; a late notice MUST postpone the purge so the full notice period is kept.
- **FR-009**: `lifecycle.can(company, capability)` and `capabilities(company)` MUST answer the
  spec 3.6 matrix for the six capabilities; non-clinics are unrestricted; unknown capabilities
  raise.
- **FR-010**: Other features MUST be able to react to lifecycle events through `doc_events` on
  Clinic Lifecycle Event, without editing lifecycle files.
- **FR-011**: Billing MUST be able to report payment success and failure through
  `payment_succeeded` / `payment_failed` without knowing the transition table.
- **FR-012**: Purge code MUST be able to check `purge_allowed(company)` and record the purge
  with `mark_purged`; this feature deletes nothing.
- **FR-013**: Platform Admin MUST be able to change a status by hand (allowed transitions only,
  with a reason); nobody else through the web.
- **FR-014**: New DocTypes MUST be classified (`platform`); `clinic_network.api` MUST NOT change.

### Key Entities

- **Clinic Account** (existing): gains lifecycle dates. See [data-model.md](data-model.md).
- **Clinic Lifecycle Event** (new, platform, append-only): one row per transition, purge notice
  and purge.
- **Clinic Lifecycle Settings** (new, single, platform): the knobs of FR-006.

## Success Criteria *(mandatory)*

- **SC-001**: Every pair of statuses is tested: each allowed transition succeeds and records one
  event; each disallowed one fails and records none.
- **SC-002**: The Phase 2 path "failed payment → Past due → (grace ends) Suspended, export still
  available" passes as one test.
- **SC-003**: The capability matrix test covers 6 statuses × 6 capabilities against spec 3.6.
- **SC-004**: Running the daily job twice in a day changes nothing the second time.
- **SC-005**: The full clinic_network suite, ruff, import-linter and Semgrep pass.

## Decisions on spec gaps (safest reading for clinical data)

Each is listed under "Decisions for you" in the PR.

- **D1. Cancelled vs Archived.** Spec 3.6 says Archived "starts at cancellation" but also that a
  Cancelled clinic can download its export and that "after cancellation the clinic has 90 days to
  export". Reading: Cancelled *is* the 90-day export window (data held encrypted, export only);
  Archived starts when the window ends (purge due), and nothing is accessible. The clinic never
  loses export access before day 90.
- **D2. "Suspension exceeds the contract term".** The term isn't defined. Setting
  `cancel_after_suspended_days`, default 0 = a suspended clinic is never cancelled automatically:
  spec 3.6 says clinical records are never deleted because of non-payment alone, and cancellation
  starts the purge clock. A platform admin cancels by hand, or the setting is set once the
  contract defines the term.
- **D3. Trial end.** The spec gives no trial length or what follows it. `trial_days` default 30;
  an unpaid trial goes to Past due (gets the grace period), not straight to Suspended.
- **D4. Reactivation.** Cancelled → Active is allowed (a person's decision, before purge), so a
  mistaken cancellation doesn't cost a clinic its data. Archived is terminal.
- **D5. Purge notices postpone, never shorten.** A notice sent late moves the purge date so the
  clinic still gets its full 30 or 7 days.
- **D6. Capabilities of Cancelled.** `sign_in` and `export` only (no `read`): spec 3.6 grants
  only "download a full export". Enforcement limits a signed-in Cancelled clinic to its export.
- **D7. Non-clinic Companies are unrestricted.** `can()` returns True for a Company with no Clinic
  Account (and for None), so the platform's own Company and single-company sites keep upstream
  behaviour.
- **D8. Purge window and notice days are constants** (90; 30 and 7), not settings: they are
  contractual in spec 3.6.
- **D9. Lifecycle in `clinic_network.api`.** Not added (a person's decision). Clinical apps will
  need it (for example to allow signing a started note while Suspended);
  [ADR-003](../../docs/adr/0003-lifecycle-in-the-public-api.md) proposes `api.clinic_can()` and
  `api.clinic_status()`.

- **D10. Archived accounts from before the lifecycle.** The patch turns an existing Archived
  account that hasn't been purged into Cancelled, with a 90-day export window counted from the
  patch day, and then the usual notices: under D1 Archived is the state after the export window,
  and these accounts never had one. An Archived account already purged stays Archived and only
  gets `status_since` (no purge date or notice: its data is gone).

- **D11. Backfill events.** An existing account whose status the patch doesn't change gets a
  `Backfill` event (source `Migration`), not a `Transition` from a status to itself, so listeners
  reacting to transitions (billing, the contract's example) don't fire. The Archived → Cancelled
  change of D10 is a real `Transition`.

- **D12. Undone transitions send nothing.** A transition that is rolled back to its savepoint
  also drops the work queued inside it to run after commit (jobs, emails, realtime messages):
  Frappe keeps those queues on a savepoint rollback, and the caller (or the daily job) may still
  commit. The helper is `clinic_network.transaction.atomic()`, for any feature that rolls back to
  a savepoint and carries on. It drops the commit callbacks, realtime messages and webhooks the
  block queued and runs its rollback watchers. If the savepoint is gone (deadlock, lock timeout),
  the whole transaction is: it drops every queue (inside a doc event Frappe's `rollback()` only
  warns) and raises `TransactionLost`, which catch-alls must re-raise. The daily job carries on
  only when the transaction was rolled back in full, since it held just that account's step.

### Open questions for a person (not implemented)

- **Q1. Administrative suspension.** There is no way to suspend a clinic for abuse, legal or
  security reasons: Active → Suspended isn't in the spec 3.6 table, and Suspended is reached only
  after a grace period. If the platform needs it, it should probably be a separate flag or state
  rather than reusing billing suspension (whose deadlines and banners differ).
- **Q2. What Suspended blocks.** The matrix gives Suspended no `write`, while spec 3.6 says only
  "no new appointments" besides read, export and signing started notes. Read strictly, a
  suspended clinic also can't cancel existing appointments, record risk information or update a
  safety plan. The suspension-and-banners task should get a decision on which writes stay open
  (for example cancelling appointments, risk and safety records) before enforcing.
- **Q3. Sealing lifecycle events.** Clinic Lifecycle Events are append-only (no edit or delete,
  inserts only from the lifecycle) but aren't in the audit log's hash chain, so a direct database
  change wouldn't be detected. The spec treats them as the evidence in a suspension dispute.
  Should they be sealed like the audit log? (Independent review, 2026-11-29.)

## Assumptions

- Payment-driven transitions are triggered by the billing task through this module; the purge
  itself, notice emails, banners and blocking are their tasks' work.
- Callers of the Python functions authorise their actor; only `change_status` is whitelisted.
