# Contract: per-clinic export and purge (`clinic_network.data`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5, 3.6, 7, 11,
12 Phase 2. Builds on [lifecycle](../../002-clinic-account-lifecycle/contracts/lifecycle.md)
and [suspension](../../005-suspension/contracts/suspension.md).

## What a clinic's data is

Read from the scope registry at run time (`clinic_network.data.clinic_doctypes()`), so a DocType
a clinical app declares later is included without a change here:

| Part | Selected by | Export | Purge |
| --- | --- | --- | --- |
| Records | every installed, non-virtual DocType with `scope_of(dt) == "direct"` and a `company` field, `company = <clinic>` | yes | deleted |
| Child rows (`via_parent`) | the table fields of those DocTypes, `parenttype` + `parent` | nested in the parent's JSON, plus a CSV per table field | deleted with the parent |
| Files | `File` rows of the clinic (File is `direct`, stamped from what it's attached to), plus any File attached to a purged record | contents under `files/` | rows deleted; stored file removed unless another clinic's File row uses the same `file_url` |
| References to its records | `framework` rows naming a purged record by DocType and name: every Dynamic Link pair (DocShare, User Permission, Activity Log, View Log, ...) and the Data-field pairs in `purge.DATA_REFERENCES` (Version, Email Queue, Error Log, Notification Log, Milestone, Access Log), with their child rows | no | deleted |
| Its rows in shared records | child rows with `company` = the clinic under records it doesn't own (a global Item's Item Default, a Supplier's Party Account) | no | deleted (they point at its deleted accounts and warehouses) |
| Deleted Document copies | `Deleted Document` of a `direct` DocType whose stored `company` is the clinic | no | deleted, with their references |
| Audit seals | `Clinic Audit Seal` of the clinic (platform scope, hashes only) | no | deleted (decision D5) |
| Users | users whose only clinic membership is this clinic (staff by User Permission, portal clients by `Patient.user_id`), with the unstamped Contact Frappe made for each | no | deleted; the primary contact is disabled and loses its memberships (D3) |
| Export files | `private/clinic_exports/<sha256(company)[:16]>/` | — | deleted |
| Data key | `Clinic Account.wrapped_data_key` | used to decrypt | cleared last |

Never touched: the Company row and other `global` records, `platform` records (Clinic Account,
Clinic Domain, Clinic Lifecycle Event, Clinic Billing *, Clinic Purge Log, Cross Clinic Access
Log), and anything whose `company` is another Company.

## Export

```python
from clinic_network.data import export

export.request_export() -> str                    # whitelisted POST; clinic admin; returns export name
export.download(export: str | None = None)        # whitelisted GET; streams the ZIP
export.export_patient(company, patient) -> str    # Python; callers authorise their actor (C1's DSR)
export.run_export(export: str)                    # the background job (queue "long")
```

- Both whitelisted methods are `clinic_export_methods` (hooks part `data`), so the request gate
  needs only `sign_in` and `export`: Trial, Active, Past due, Suspended and Cancelled clinics
  reach them, Archived clinics don't. `/clinic-export` links to `download` (the first of the
  methods in sort order; a test pins it).
- **Who**: the caller must be a member of `api.current_clinic()` (the request's address, never
  an argument) and hold `Clinic Admin` or be the account's `primary_contact`, and the clinic must
  have `lifecycle.can(company, "export")`. Otherwise `frappe.PermissionError`.
- `request_export()` returns the queued or running clinic export if there is one, else inserts a
  Clinic Data Export (kind `Clinic`, source `Clinic Admin`) and enqueues `run_export` after
  commit. Audit: `export`, "Clinic data export requested".
- `download(export=None)`: the named export, or the clinic's newest Ready clinic export; it must
  belong to the caller's clinic and be Ready. Audit: `export`, "Clinic data export downloaded".
  No ready export: a page "Your export is being prepared" (HTTP 404).
- Cancellation: the `Transition` event to `Cancelled` queues a clinic export (source
  `Cancellation`) inside the transition (undone with it); it has no `expires_on` and is kept until
  purge or reactivation.
- `run_export` runs inside one `api.cross_clinic("clinic data export")` block, reads with
  `frappe.get_all` (no user permissions: the job may run as a member of a Cancelled clinic), and
  marks the export Ready (size, SHA-256, record count, `expires_on` = today + 7) or Failed (error
  class only; the traceback goes to Error Log).
- **ZIP layout** (format 1):

  ```
  manifest.json                      format, company, kind, patient, generated_on, counts per
                                     DocType, files, missing_files, external_files,
                                     undecryptable [{doctype, name, field}], excluded
  records/<DocType>.json             [record with child tables nested under their field name]
  records/<DocType>.csv              the DocType's table columns
  records/<DocType>.<field>.csv      child rows of that table field (parent, parentfield, ...)
  files/<File name>/<file name>      file contents
  summary.pdf                        patient exports only
  ```

- **Patient export** (`kind = Patient`): the Patient; every clinic record with a Link field to
  Patient equal to it; carriers of those records (a clinic record whose Dynamic Link, or whose
  child table's Dynamic Link, or File's `attached_to_*`, names one of them). DocTypes in the
  `clinic_patient_export_exclude` hook are withheld and listed in `manifest.excluded`. The patient
  must belong to `company` (else `frappe.PermissionError`). Audit row carries the patient.
  Records the Patient only points to (its billing Customer, its practitioner) are not included
  (decision D9).
- Expiry (daily): Ready exports past `expires_on`, and cancellation exports of clinics that are no
  longer Cancelled or Archived once 7 days old, lose their file and become `Expired`.

## Purge notices

`doc_events["Clinic Lifecycle Event"]["after_insert"]`: on a `Purge notice` event, enqueue
`clinic_network.data.notices.send_purge_notice(event)` with `enqueue_after_commit=True` (dropped
if the transition rolls back). The job:

- recipients: enabled users who are members of only that clinic and hold `Clinic Admin`, plus the
  account's `primary_contact` if enabled;
- one email (`reference_doctype = "Clinic Lifecycle Event"`, `reference_name = event`) and one
  Notification Log (`type = "Alert"`) per recipient; skipped if an Email Queue row for the event
  exists (idempotent);
- content: clinic name, purge date, days left, `https://<primary domain>/clinic-export`; never
  clinical content.

## Purge

```python
from clinic_network.data import purge

purge.daily()              # scheduler: enqueue run(company) for each Archived, unpurged clinic
                           #   with purge_allowed (job id "clinic_purge::<company>", deduplicated)
purge.run(company) -> str | None   # the job; returns the Clinic Purge Log name, None if not allowed
```

Order (each batch of 500 records committed on its own, so a crash loses at most one batch and a
rerun carries on; the whole run is one `api.cross_clinic("purge of a cancelled clinic")` block):

1. `purge_allowed(company)` or stop, recording nothing. Open (or resume) the clinic's Clinic Purge
   Log: status Running, attempts + 1.
2. Users (D3), first: portal clients are found through `Patient.user_id`, which the next step
   deletes.
3. For each clinic DocType, in batches of names: Files attached to the batch (stored file removed
   unless still used), framework references naming the batch, child rows, then the rows.
   `File` rows of the clinic: stored file removed unless another File row uses the same URL.
4. The clinic's child rows in shared records.
5. Deleted Document copies of the clinic's records, and their references.
6. The remaining User Permissions on the Company; Clinic Audit Seals; the export folder.
7. `wrapped_data_key` cleared (and the in-process key cache), then `lifecycle.mark_purged(company,
   reason with counts)`, in the same transaction; log Done.

A failure rolls back the current batch, marks the log Failed (error class), writes the traceback
to Error Log and stops; the next daily run resumes. Deletes use `frappe.db.delete` (no controller
hooks: submitted ledger documents can't be cancelled one by one, and append-only rows refuse
`on_trash`); ERPNext's own company-transactions deletion works the same way.

**Clinic Purge Log** (platform; Platform Admin and System Manager read; no one deletes it):
company, status (Running, Done, Failed), attempts, started_on, finished_on, deleted (JSON:
DocType → count), files_deleted, users_deleted, error. Never record names or values.

## Hooks part `hooks_parts/data.py`

```python
clinic_scope = {"direct": ["Clinic Data Export"], "platform": ["Clinic Purge Log"]}
clinic_export_methods = ["clinic_network.data.export.download", "clinic_network.data.export.request_export"]
doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.data.on_lifecycle_event"},
	"Clinic Purge Log": {"on_trash": "clinic_network.audit.refuse_delete"},
}
scheduler_events = {"daily": ["clinic_network.data.daily"]}  # expiry, then purge
```

Hooks other apps may declare: `clinic_patient_export_exclude = ["<DocType>", ...]` (their own
DocTypes only; constitution III).

## Early purge at the clinic's written request (designed, not built)

Deferred (decision 2026-11-29): not built for now. Kept here as the design to start from if it is
picked up later.

The clinic is the controller and may instruct the processor to delete sooner than 90 days. Today
the lifecycle forbids it: Cancelled → Archived and `purge_allowed` need `purge_due_on` reached
and the 7-day notice aged 7 days, "whoever asks". Proposed design (needs a person's approval and a
lifecycle contract amendment):

1. **Request**: a Clinic Admin of a Cancelled clinic submits, on `/clinic-export`, a written
   request (a signed letter uploaded as a private file, plus a typed statement that the clinic has
   downloaded its export and that no legal retention duty requires the platform to keep the data).
   It creates a **Clinic Early Purge Request** (platform scope): company, requested_by, letter,
   statement, status (Requested, Confirmed, Approved, Withdrawn, Done), confirmed_by,
   approved_by, purge_on. Only Cancelled clinics; never Suspended or Active.
2. **Confirmation by a second person**: an email to the account's primary contact (if different
   from the requester, else to another Clinic Admin) with a one-time link; status Confirmed.
3. **Platform approval**: a Platform Admin checks the letter and that a full export was
   downloaded after cancellation (Clinic Audit Log `export` row), then approves.
4. **Lifecycle change** (amendment, `lifecycle.py` is not this card's): `lifecycle.shorten_export_window(company,
   request, reason)` sets `purge_due_on` = approval + 7 days, records a `Purge notice` (7 days)
   now and the normal 30-day notice is skipped. `purge_allowed` then becomes True after the 7
   days; the existing purge job does the rest. Platform Admin only, source `Clinic`, reason naming
   the request.
5. **Cooling off**: during the 7 days the clinic can withdraw (status Withdrawn), which restores
   the original `purge_due_on` (never earlier than it would have been).

Tests it would need: refused without each of the three steps; refused for a non-Cancelled clinic;
withdrawal restores the date; the purge still waits 7 days after approval.
