# Feature Specification: GDPR Records per Clinic

**Feature Branch**: `009-gdpr-records`

**Created**: 2026-12-01

**Status**: Draft

**Input**: Wave 2 task card C1 (`wave2/task-cards.md`): "Four `direct` DocTypes with the fields in
5.1, clinic roles, and isolation probes ... Data Subject Request: `due_on` = received + 30 days;
overdue reminders; access/portability runs `export_patient` (B1) and logs the disclosure; erasure
respects the clinic's legal retention ... Breach Record: platform can create one for several
clinics and notify each ... 72-hour authority deadline shown to the clinic ... Processing Record
pre-filled from a platform template on provisioning ... Retention Rule: per DocType, period, legal
basis, country; read by B1's purge and by erasure."

Source spec sections: 5.1 ("GDPR records (per clinic, scope `direct`)": Data Subject Request,
Breach Record, Processing Record, Retention Rule and their key fields), 7 ("GDPR baseline":
Accountability, Data subject rights "due within 30 days; erasure respects the clinic's legal duty
to keep health records", Breaches "the platform tells affected clinics without undue delay, so
each clinic can notify its authority within 72 hours where required; every incident gets a Breach
Record", Local law "retention periods (Retention Rule)", Access requests "logs the disclosure"),
11 (Platform row: "Data Subject Requests are tracked to their 30-day due date"), 12 Phase 2.

Builds on [the export contract](../006-export-purge/contracts/export-purge.md)
(`export.export_patient`, `_clinic_for_admin`, the patient selection) and on
[the lifecycle contract](../002-clinic-account-lifecycle/contracts/lifecycle.md) (Signup and Purge
notice events, `lifecycle.can`). Contract: [contracts/gdpr.md](contracts/gdpr.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic answers a data subject within the month (Priority: P1)

A patient (or someone acting for them) asks the clinic for their data, a correction, erasure,
restriction, portability or objects to processing. The clinic admin records the request; it is due
30 days after receipt, the clinic is reminded before and after the due date, and for access and
portability the patient's export is produced and its handover logged.

**Independent Test**: record an access request for a Clinic A patient; prepare the export; complete
the request; the export is the patient's, of Clinic A, and two `export` audit rows name the patient.

**Acceptance Scenarios**:

1. **Given** a request received on day D, **When** it is saved (whatever `due_on` the client
   sends), **Then** `due_on` = D + 30; a receipt date in the future, or a change of the receipt
   date after it was recorded, is refused.
2. **Given** an open request due within 7 days, **When** the daily job runs, **Then** the clinic's
   admins, primary contact and the handler get one reminder; once overdue, one reminder a week.
   Another clinic's admins get nothing about it.
3. **Given** an access or portability request linked to a patient, **When** the clinic's admin
   asks for the export on the clinic's address, **Then** B1's patient export is queued for that
   patient and clinic, linked to the request, and an `export` audit row is written; asking again
   returns the same export. Staff without Clinic Admin, other clinics' admins and platform users
   are refused.
4. **Given** that export is Ready, **When** the request is Completed, **Then** `disclosed_on` is
   set and an `export` audit row records the disclosure; completing before the export is Ready is
   refused. Closing any request needs a written response.

---

### User Story 2 - Erasure keeps what the law requires and says why (Priority: P1)

**Independent Test**: a patient with Vital Signs; a Retention Rule keeps Vital Signs 10 years;
the erasure review keeps them and names the rule and its legal basis; with the period over, erase
deletes them (no Deleted Document copy) and keeps the request.

**Acceptance Scenarios**:

1. **Given** an erasure request, **When** the admin reviews it, **Then** each DocType holding the
   patient's records is listed with counts kept and erasable and the reason (Retention Rule name,
   period, legal basis, country, keep-until date; or "no Retention Rule"; or "linked through
   another record"; or "withheld by its clinical app"; or "accountability"); the review is stored
   on the request.
2. **Given** no Retention Rule for a DocType, **Then** its records are kept (health data: keep
   unless a rule says the period is over).
3. **Given** a rule whose period is over, **When** the admin erases, **Then** those records are
   deleted permanently with the admin's own permissions; what can't be deleted is kept with the
   error class as reason; the Patient goes last and only if nothing else of theirs is kept;
   another clinic's records are untouched.

---

### User Story 3 - The platform tells each affected clinic of a breach (Priority: P1)

**Independent Test**: a platform incident listing Clinics A and B; notify; each clinic gets one
Breach Record of its own (source Platform) and an alert; A's admin can't see B's record or the
incident; notifying again sends nothing new.

**Acceptance Scenarios**:

1. **Given** a Clinic Breach Incident listing clinics, **When** a Platform Admin notifies, **Then**
   each clinic not yet notified gets a Breach Record (detected on, description, data affected,
   people affected, `clinic_notified_on`) and an email and in-app alert to its admins; the
   authority deadline is 72 hours after the notice.
2. **Given** the description names a listed clinic, **When** the incident is saved, **Then** it
   is refused (the text goes to every listed clinic); once sent, the description can't change and
   notified clinics can't be removed.
3. **Given** a clinic records its own breach, **Then** the deadline is 72 hours after it became
   aware (default: detected on); "Not required" needs a reason; closing a "Required" breach needs
   the authority notification date. A clinic can't create a record claiming to come from the
   platform, or rewrite what the platform reported.

---

### User Story 4 - Each clinic starts with its record of processing (Priority: P2)

**Acceptance Scenarios**:

1. **Given** a clinic signs up, **When** its Clinic Account is created, **Then** a Processing
   Record (GDPR Art. 30 fields) is created from the platform template (Clinic GDPR Settings, with
   built-in defaults), `{clinic_name}` replaced, and the template version recorded.
2. One record per clinic: the clinic admin edits it but can't create another; the daily job (and
   the migration patch) create a missing one.

---

### User Story 5 - Retention Rules (Priority: P2)

**Acceptance Scenarios**:

1. A clinic admin sets one enabled rule per clinic DocType: years, counted from the record's
   creation or the patient's last record, legal basis, country. A DocType that isn't a clinic
   DocType is refused.
2. Erasure reads the rules (Story 2). At each purge notice, the clinic's admins are reminded in-app
   which rules still run, so they keep their export long enough (decision D5).

### Edge Cases

- A request without a patient: tracked; export and erasure ask for the patient link first.
- A Suspended clinic can still prepare exports for its data subjects (`export`); erasure needs
  `write`.
- A purged clinic listed on an incident is skipped (nothing left, nobody to tell).
- No outgoing email account: the in-app alert is still written; the mail failure is logged.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Data Subject Request, Breach Record, Processing Record and Retention Rule are `direct`
  DocTypes with a standard `company` field, stamped from the request's clinic; Clinic GDPR Settings
  and Clinic Breach Incident are `platform`.
- **FR-002**: Clinic Admin creates and edits requests, breach records and rules and edits the
  Processing Record; Clinic Auditor reads them; nobody deletes requests, breach records or the
  Processing Record (only the purge removes them, with the clinic).
- **FR-003**: Every path of the Wave 1 isolation harness refuses another clinic's GDPR records to
  staff, admins and platform users.
- **FR-004**: System fields of a request (`due_on`, `completed_on`, `export`, `disclosed_on`,
  erasure review and dates, reminder flags) are set only by `clinic_network.gdpr`.
- **FR-005**: Export, erasure review and erasure are whitelisted POST methods for the clinic's
  admin on its address (`export._clinic_for_admin`), on the clinic's own request only.
- **FR-006**: Platform breach notification is a whitelisted POST method for platform roles only.

### Key Entities

See [contracts/gdpr.md](contracts/gdpr.md).

## Success Criteria *(mandatory)*

- **SC-001**: `tests/test_gdpr.py` passes (isolation, request, erasure, breach, processing record,
  retention rule).
- **SC-002**: The full clinic_network suite, classification test included, passes.

## Decisions on spec gaps (proposed; for a person)

- **D1 A breach that spans clinics**: a new `platform` DocType, **Clinic Breach Incident** (with a
  child table of clinics), is the platform's own record; notifying creates one `direct` Breach
  Record per clinic, so each clinic sees only its own. The incident's description is sent to every
  listed clinic: saving refuses text naming a listed clinic (Company or clinic name), and it is
  locked once sent. Alternative: a free-text notice per clinic (more work for the platform, no
  shared text).
- **D2 The 72-hour clock**: runs from when the clinic became aware (`aware_on`): the platform's
  notice for a platform-reported breach, `detected_on` by default for the clinic's own (editable).
  This follows Art. 33(1) for the controller; the platform's own duty as processor (Art. 33(2),
  "without undue delay") is the notice itself.
- **D3 What erasure deletes**: only records with a Link field to the Patient whose DocType has an
  enabled Retention Rule whose period is over, then the Patient if nothing else of theirs is kept.
  Kept, with the reason recorded: DocTypes without a rule (default for health data), carriers
  found through another record (a Contact or Communication may hold other people's data), DocTypes
  a clinical app withholds (`clinic_export_exclude`), and the clinic's accountability records (the
  request itself, Breach Records, the Processing Record, Retention Rules, the audit log, exports).
  Deletion uses the admin's own delete rights (Vital Signs, for example, needs Physician or Nursing
  User) and is permanent (`delete_permanently`, no Deleted Document copy; the record's Versions and
  Comments go in the same savepoint). The request and the audit rows keep pointing at the deleted
  Patient (`ignore_links_on_delete` for Data Subject Request and Clinic Audit Log: otherwise no
  record that was ever read could be deleted), as the record of what was done. The patient's ready
  exports lose their ZIP (marked Expired); erasure waits while one is being prepared.
- **D4 Retention Rule semantics**: a whole number of years, counted from the record's creation or
  from the patient's last record; one enabled rule per DocType per clinic; country is recorded,
  not enforced (rules are set per clinic after the country review, spec 7).
- **D5 Retention Rules and the purge**: the purge does **not** keep records a rule still covers.
  Spec 3.6 makes the 90-day export the clinic's way to meet its retention duty and has the platform
  as processor delete afterwards. The purge "reads" the rules at each Purge notice: an in-app
  alert to the clinic's admins lists the rules still running. B1's code is unchanged.
  Alternative (needs a person and a lifecycle amendment): hold the purge while a rule runs.
- **D6 Suspended clinics**: answering data subjects is a legal duty, so preparing an export needs
  only `export` (allowed while Suspended); erasure needs `write`.
- **D7 Extension of the deadline**: Art. 12(3) allows two more months for complex requests. Not
  modelled: `due_on` is always received + 30 days. Proposed if wanted: an `extended_to` date with a
  reason, at most received + 90 days.
- **D8 Reminders**: once when the request is due within `Clinic GDPR Settings.due_soon_days`
  (default 7), then weekly once overdue; in-app and email to the clinic's admins, primary contact
  and handler; no requester details in the text.
- **D9 Processing Record**: one per clinic, made only by the system (signup listener, daily repair,
  migration patch); the built-in template text is a draft for the platform's DPO and legal review.
- **D10 Rectification, restriction and objection**: tracked (status, handler, response) with no
  automation; the clinic acts on the records by hand.
- **D11 Audit of erasure**: `audit.ACTIONS` has no deletion action and `audit.py` isn't this card's,
  so an erasure is recorded on the request (stored outcome, `erased_on`, Version) rather than in
  Clinic Audit Log. Proposed: add an `erasure` action to the audit log.

## Independent review (2026-12-01) and fixes

A separate review of `e275d87` found H1 (erase never deleted the Patient: the request itself
counted as a kept record), H2 (audit rows blocked deleting any record that was ever read), M1
(clearing `source` unlocked a platform Breach Record), M2 (editing `received_on` reset the due
date), M3 (the request restarted the "Patient's last record" clock), L1 (the patient's export ZIP
outlived the erasure), L2 (Versions removed only by a later job), L3 (no lock on the request), L4
(patient's clinic not re-checked). All fixed with a test each. Not changed: `_refuse_clinic_names`
checks only the clinics listed on the incident (checking every clinic's name would refuse common
words that are some clinic's name).
