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
| Files | `File` rows of the clinic (File is `direct`, stamped from what it's attached to), plus any unstamped File attached to one of its records | contents under `files/` (only a path that is one file directly in `private/files` or `public/files`; a file another clinic's row also uses only if its content matches the row's `content_hash`) | rows deleted; stored file removed unless another File row names it by its canonical URL (`files.usage`: one exact-match lookup per batch of files) |
| References to its records | `framework` rows naming a purged record by DocType and name, made during that record's life (a deleted record's name can be another clinic's now): every Dynamic Link pair (DocShare, User Permission, Activity Log, View Log, ...) and the Data-field pairs in `purge.DATA_REFERENCES` (Version, Email Queue, Error Log, Notification Log, Milestone, Access Log, Webhook Request Log), with their child rows | no | deleted |
| Search and passwords | `__global_search` and `__Auth` rows of its records (`frappe.db.delete` skips them) | no | deleted |
| Its rows in shared records | child rows with `company` = the clinic under records it doesn't own (a global Item's Item Default, a Supplier's Party Account) | no | deleted (they point at its deleted accounts and warehouses) |
| Deleted Document copies | `Deleted Document` of a `direct` DocType whose stored `company` is the clinic | no | deleted, with their references |
| Audit trail | the clinic's `Clinic Audit Log` rows (`direct`) and `Clinic Audit Seal`s (platform, hashes only) | the log, yes | **kept** (decision D5): append-only; the chain still verifies |
| Users | users whose only clinic membership is this clinic (staff by User Permission, portal clients by `Patient.user_id`) and whom no other Clinic Account names, with the unstamped Contact Frappe made for each and their own rows (`purge.USER_ROWS`: Activity Log, Access Log, Notification Log, Route History; framework rows naming the user; `__UserSettings`; Files attached to the user, through the purge's file check; the Deleted Document copies User.on_trash makes of their Notification Settings, Custom Sidebar and Dock, found by name before the user goes) | no | deleted; the primary contact is disabled and loses its memberships (D3) |
| Export files | `private/clinic_exports/<sha256(company)[:16]>/` | — | deleted |
| Addresses | the clinic's `Clinic Domain` and `Clinic Domain Claim` rows (platform records, by `company`) | no | claims deleted; its own domains deleted; a name under the platform domain kept, unverified (it resolves to nothing and stays taken); `Clinic Reset Hold`s **kept** (decision D10) |
| Signup | the `Clinic Signup` that made the clinic (platform record, by `company`) | no | **kept**, with `claimed_slug` and the signer's name, email and postal address; `request_ip` cleared (decision D11) |
| Data key | `Clinic Account.wrapped_data_key` | used to decrypt | cleared last |

Never touched: the Company row and other `global` records, `platform` records (Clinic Account,
Clinic Lifecycle Event, Clinic Billing *, Clinic Purge Log, Cross Clinic Access Log, Clinic Reset
Hold), and anything whose `company` is another Company. The exceptions among `platform` records
are the clinic's addresses and the `request_ip` of its Clinic Signup (the rows above).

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
- `run_export` locks the row and runs only a `Queued` export of a clinic that may still export
  (`export.may_export`, read from the database; else Failed `ClinicClosed`). When the ZIP is
  written it checks again, after a commit that ends its read snapshot: a clinic archived
  meanwhile (being purged) gets no ZIP. It commits `Running` with
  `started_on`, then runs inside one `api.cross_clinic("clinic data export")` block, reads with the
  query builder (`data.rows`: no field masking, no user permissions; the job may run as a member
  of a Cancelled clinic), and marks the export Ready (size, SHA-256, record count, `expires_on` =
  today + 7) or Failed (error class only; Error Log gets the class and the stack, no message).
  Temporary CSV files are written beside the export, not in the system temp folder. CSV cells
  starting with `= + - @`, tab or CR get a leading `'`; the JSON keeps the exact value.
- **Lost jobs**: an export `Queued` (by `creation`) or `Running` (by `started_on`) for longer than
  `export.STALE_HOURS` (job timeout + 1 hour) is marked Failed (`LostJob`). `request_export` does
  this for the clinic before looking for a pending export (and locks the Clinic Account row, so
  two requests don't both queue). `check_exports` (daily) does it for every clinic, removes the
  temporary CSVs and `.part` files a killed job left (unless an export of the clinic is running),
  and queues the export again unless an admin asked for it (they ask again); it makes sure every
  Cancelled clinic has a cancellation export Ready or pending. Retries happen only while the
  clinic may export and stop after `MAX_ATTEMPTS` (3) failures of that export; enabled Platform
  Admins get an in-app alert for each failed cancellation export, and once when retries stop.
- `sweep_folders` (daily, its own step) removes what is older than the stale limit only: a purged
  or unknown clinic's folder (names of 16 hex digits only), and a ZIP whose export, read again
  under its row lock, isn't Ready or Running. A job moves its ZIP into place before it marks the
  row Ready, so nothing newer is touched.
- Deleting a Clinic Data Export removes its ZIP (`on_trash`).
- **ZIP layout** (format 1):

  ```
  manifest.json                      format, company, kind, patient, generated_on, counts per
                                     DocType, files, missing_files, external_files,
                                     undecryptable [{doctype, name, field}], excluded,
                                     decrypted_fields {DocType: [field]} (child DocTypes
                                     too; what a restore encrypts again, specs/010)
  records/<DocType>.json             [record with child tables nested under their field name]
  records/<DocType>.csv              the DocType's table columns
  records/<DocType>.<field>.csv      child rows of that table field (parent, parentfield, ...)
  files/<File name>/<file name>      file contents
  summary.pdf                        patient exports only
  ```

- **Patient export** (`kind = Patient`): the Patient; every clinic record with a Link field to
  Patient equal to it; carriers of those records (a clinic record whose Dynamic Link, or whose
  child table's Dynamic Link, or File's `attached_to_*`, names one of them). DocTypes in the
  `clinic_patient_export_exclude` or `clinic_export_exclude` hook are withheld and listed in
  `manifest.excluded`. The patient
  must belong to `company` (else `frappe.PermissionError`). Audit row carries the patient.
  Excluded DocTypes are left out before carriers are looked for, so a File or Comment on a
  withheld record is withheld too. A carrier is exported whole: a Contact or Communication that
  links two patients appears in both patients' exports.
  Records the Patient only points to (its billing Customer, its practitioner) are not included
  (decision D9).
- Expiry (daily): Ready exports past `expires_on`, and cancellation exports of clinics that are no
  longer Cancelled or Archived once 7 days old, lose their file and become `Expired`.

## Purge notices

`doc_events["Clinic Lifecycle Event"]["after_insert"]`: on a `Purge notice` event, enqueue
`clinic_network.data.notices.send_purge_notice(event)` with `enqueue_after_commit=True` (dropped
if the transition rolls back). The job:

- recipients: enabled users who are members of only that clinic and hold `Clinic Admin`, plus the
  account's `primary_contact` if enabled and a member of only that clinic;
- one email (`reference_doctype = "Clinic Lifecycle Event"`, `reference_name = event`) and one
  Notification Log (`type = "Alert"`) per recipient; skipped if an Email Queue row for the event
  exists (idempotent);
- content: clinic name, purge date, days left, `<url_scheme>://<platform subdomain>/clinic-export`
  (`passwords.platform_subdomain`: never the clinic's own domain, which a cancelled clinic lets
  lapse; without one, the notice goes without a link and an Error Log is written); never clinical
  content.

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
   Log: status Running, attempts + 1. The clinic's Queued and Running exports are marked Failed
   (`export.fail_pending`), so none is retried; a job still running drops its ZIP when it ends.
2. Users (D3), first: portal clients are found through `Patient.user_id`, which the next step
   deletes. Committed every `purge.USER_BATCH` (100) users: each deletion is about 40 writes, and
   Frappe caps a transaction's writes.
3. For each clinic DocType except `purge.KEPT` (Clinic Audit Log), in batches of names: Files
   attached to the batch (stored file removed unless still used), framework references naming the
   batch and made since each record's `creation`, its `__global_search` and `__Auth` rows, child
   rows, then the rows. `File` rows of the clinic: stored file removed unless another File row
   resolves to the same path (`data/files.py`).
4. The clinic's child rows in shared records.
5. Deleted Document copies of the clinic's records, and their references made between the
   record's `creation` and its deletion.
6. The remaining User Permissions on the Company; the export folder (checked gone).
7. The clinic's addresses (decision D10; review N4-S3 of PR 19), committed on their own. After
   this step no host resolves to the clinic (`tenancy.clinic_for_host`), and nothing gives it
   one again: `domains.verify_claim` verifies no claim of an Archived clinic, and
   `domains.validate_clinic_domain` refuses a Clinic Domain of an Archived clinic that is created
   verified or becomes verified, and any new one that is not under the platform domain (after
   this step nothing would remove it, and it would keep its domain from every other clinic). An
   unverified address under the platform domain resolves to nothing. The check is the DocType's
   `validate`: specs/003 contract lists the writes that get past it.
   - every `Clinic Domain Claim` of the clinic is deleted **through its controller**, Pending
     ones included (none could verify any more; they would only wait to expire). Deleting a
     Verified claim runs `domains.hold_on_removal`, as any other
     removal does: one TXT lookup, and unless the record is published at that moment the
     domain gets a `Clinic Reset Hold`, which also cancels the unused links already sent to its
     mailboxes (`domains.cancel_held_links`, specs/003). No Deleted Document copy is kept;
   - a verified domain of the clinic's own that has no Verified claim (a Platform Admin verified
     it by hand for the Archived clinic before `validate_clinic_domain` refused that, and
     `domains.ensure_claim` gives such a domain none) is checked the same way, with
     `domains.hold_unless_verifying(domain, company)`: a hold unless the clinic's record is
     published at that moment. Its record was never asked for, so expect a hold;
   - the clinic's own `Clinic Domain`s are deleted: the name is free for the next clinic that
     proves control of it. The Platform Admins get one in-app notice naming them, as at a
     withdrawal: each has an nginx entry and a certificate that a person removes. Until then the
     host still reaches the site, as a host of no clinic;
   - a `Clinic Domain` under the platform domain is kept with `dns_verified` and `is_primary`
     0: the host map holds verified domains only, and `provisioning.slug_available` still finds
     the label taken, so no new clinic gets the address the purged clinic's clients knew;
   - `Clinic Reset Hold`s are never deleted, the clinic's earlier ones included: a hold keeps
     mail to the domain's mailboxes on hold for users of every clinic, and only a Platform Admin
     lifts one;
   - `tenancy.clear_domain_cache()`: the rows are written directly, which runs no hook.

   Why here: after the records, so that a DNS lookup or a hold that fails can't keep the clinic's
   data past its date (the run fails, and the next one has only this step and the next left);
   after the users, so that a new hold's notice counts only the users who remain; before the key
   and the Purged event, so that a clinic recorded as purged has no address. Until this step the
   hosts resolve to an Archived clinic, where nobody can sign in. The step is safe to repeat.
8. The `request_ip` of the clinic's `Clinic Signup` cleared (decision D11), written directly: a
   save would copy the old value into a Version. `wrapped_data_key` cleared (and the in-process
   key cache), then `lifecycle.mark_purged(company, reason with counts)`, in the same transaction; log Done with `audit_rows_kept`. Backups still
   hold the wrapped key and ciphertext until their retention window ends: the purge is complete
   only then.

A failure rolls back the current batch, marks the log Failed (error class), writes the traceback
to Error Log and stops; the next daily run resumes. Deletes use `frappe.db.delete` (no controller
hooks: submitted ledger documents can't be cancelled one by one, and append-only rows refuse
`on_trash`); ERPNext's own company-transactions deletion works the same way.

**Clinic Purge Log** (platform; Platform Admin and System Manager read; no one deletes it):
company, status (Running, Done, Failed), attempts, started_on, finished_on, deleted (JSON:
DocType → count, with `Clinic Domain` and `Clinic Domain Claim` for the addresses), files_deleted,
users_deleted, audit_rows_kept, error. Never record names or values.

## Hooks part `hooks_parts/data.py`

```python
clinic_scope = {"direct": ["Clinic Data Export"], "platform": ["Clinic Purge Log"]}
clinic_export_methods = ["clinic_network.data.export.download", "clinic_network.data.export.request_export"]
doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.data.on_lifecycle_event"},
	"Clinic Purge Log": {"on_trash": "clinic_network.audit.refuse_delete"},
	"Clinic Data Export": {"on_trash": "clinic_network.data.export.on_trash"},
	# (File saves and deletes: clinic_network.file_guard, hooks part file_guard, specs/013)
}
scheduler_events = {"daily": ["clinic_network.data.daily"]}  # expiry, lost jobs, sweep, purge (each on its own)
```

Hooks other apps may declare (their own DocTypes only; constitution III):

- `clinic_export_exclude = ["<DocType>", ...]`: withheld from every export, full and patient, with
  the records pointing at them (author-only content, spec 7; decision D6 is open);
- `clinic_patient_export_exclude = ["<DocType>", ...]`: withheld from patient exports only.

The full export also withholds, whole, rows of any exported DocType whose Dynamic Link (or File's
`attached_to_doctype`), or a Dynamic Link in one of its child rows (a Communication's timeline
links, a Contact's links), names an excluded DocType.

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
