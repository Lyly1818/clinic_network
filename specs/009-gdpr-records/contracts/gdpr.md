# Contract: GDPR records per clinic (`clinic_network.gdpr`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 5.1, 7, 11, 12
Phase 2. Builds on [export-purge](../../006-export-purge/contracts/export-purge.md) and
[lifecycle](../../002-clinic-account-lifecycle/contracts/lifecycle.md). Decisions D1–D11 are in
[spec.md](../spec.md).

## DocTypes

| DocType | Scope | Who | Key fields |
| --- | --- | --- | --- |
| Data Subject Request | direct | Clinic Admin create/write; Clinic Auditor read; no delete | requester, requester_email, patient, right (Access, Rectification, Erasure, Restriction, Portability, Objection), details, received_on, due_on, status (Open, In Progress, Completed, Refused), handled_by, response, completed_on, export, disclosed_on, erasure_review, erasure_reviewed_on, erased_on |
| Breach Record | direct | as above | source (Clinic, Platform), incident, detected_on, aware_on, clinic_notified_on, description, data_affected, people_affected, people_description, status, authority_deadline, authority_notification (To be assessed, Required, Not required), authority_notified_on, authority_reference, not_required_reason, people_notified_on, actions, consequences, recommendations, unauthorised_party (specs/037) |
| Processing Record | direct | Clinic Admin write (no create); Clinic Auditor read | company (unique), template_version, last_reviewed_on, controller, dpo_contact, purposes, data_subjects, personal_data, recipients, processors, transfers, retention, security_measures |
| Retention Rule | direct | Clinic Admin create/write; Clinic Auditor read | document_type, retention_years, counted_from (Record created, Patient's last record), country, legal_basis, notes, disabled |
| Clinic GDPR Settings | platform (single) | Platform Admin, System Manager | template_version, due_soon_days, the Processing Record fields as template |
| Clinic Breach Incident | platform | Platform Admin, System Manager | title, detected_on, status (Open, Notified, Closed), data_affected, description, actions, clinics (table: company, people_affected, notified_on, breach_record) |

Requests, Breach Records, Processing Records and incidents refuse `on_trash` (`audit.refuse_delete`);
the purge removes the clinic's with its other records (`frappe.db.delete`, no hooks).

## Rules enforced on save

- **Data Subject Request**: the system fields (`due_on`, `completed_on`, `export`, `disclosed_on`,
  `erasure_review`, `erasure_reviewed_on`, `erased_on`, reminder flags) keep their stored value
  whatever a client sends. `due_on` = `received_on` + 30 days; `received_on` not in the future and
  not changed after insert (an overdue request can't be made current again);
  `handled_by` a member of this clinic only; Completed or Refused needs `response` and sets
  `completed_on`; Completed with an export needs it Ready and sets `disclosed_on` (+ audit row).
- **Breach Record**: a new record is `Clinic`-sourced unless made by `notify_breach`; `source` and
  `incident` never change after insert; on a record stored as `Platform` `source, incident, detected_on, aware_on, clinic_notified_on, description`
  don't change; `aware_on` defaults to the notice (Platform) or `detected_on` (Clinic);
  `authority_deadline` = `aware_on` + the country profile's `authority_notice_hours` (72 h without
  a profile; specs/037-za-country), recomputed on every save until the record is closed or the
  authority notified; "Not required" needs `not_required_reason`; Closed with
  "Required" needs `authority_notified_on`; `detected_on` not in the future.
- **Processing Record**: inserted only by `ensure_processing_record`; `template_version` kept.
- **Retention Rule**: `document_type` in `data.clinic_doctypes()`; years ≥ 0; one enabled rule per
  (clinic, DocType).
- **Clinic Breach Incident**: each listed company has a Clinic Account, listed once; `notified_on`
  and `breach_record` set only by `notify_breach`; a notified clinic stays listed with its company;
  the description can't change once a clinic was notified; title, description, data affected and
  actions must not contain any listed clinic's Company or clinic name.

## Functions

```python
from clinic_network import gdpr

gdpr.request_export(request) -> str          # whitelisted POST; clinic admin on its address
gdpr.review_erasure(request) -> list[dict]   # whitelisted POST; clinic admin; needs `write`
gdpr.erase(request) -> list[dict]            # whitelisted POST; clinic admin; needs `write`
gdpr.notify_breach(incident) -> list[str]    # whitelisted POST; Platform Admin / System Manager
gdpr.breach_notice(record, audience) -> str  # whitelisted; read permission on the record (037)
gdpr.erasure_plan(company, patient) -> list[dict]
gdpr.ensure_processing_record(company) -> str | None
gdpr.on_lifecycle_event(event)               # doc_events: Clinic Lifecycle Event after_insert
gdpr.daily()                                 # scheduler
```

- **Who (clinic methods)**: `export._clinic_for_admin()` — a member of `api.current_clinic()`
  only, with Clinic Admin or as the account's primary contact, the clinic able to `export`. The
  request must be of that clinic (else `PermissionError`, same message as not found). Erasure also
  needs `lifecycle.can(company, "write")`.
- **request_export**: Access or Portability, a patient, not closed. Locks the request; returns the
  linked export if Queued, Running or Ready; else `export.export_patient(company, patient)`, sets
  `export` and moves Open → In Progress, audit `export` "Data subject request (<right>): patient
  export <name> requested".
- **erasure_plan**: the patient's records are B1's patient selection
  (`export._Builder(company, CLINIC)._patient_selection`). Per DocType: `total`, `kept`,
  `erasable`, `reason`, `keep_until`, `carriers`. Order of reasons: accountability DocTypes
  (`gdpr.ACCOUNTABILITY`) kept; records found only through another record (carriers) kept; no
  enabled rule → kept; else per record `add_years(anchor, years) > today` → kept, else erasable
  (anchor: the record's `creation`, or the newest `creation` among the patient's records outside
  `ACCOUNTABILITY`, so the request itself doesn't restart the clock). DocTypes
  withheld by `clinic_export_exclude` are listed as kept. The Patient is erasable only if no other
  non-accountability row keeps a record and its own rule allows.
- **review_erasure** stores the plan (without record names) in `erasure_review` and
  `erasure_reviewed_on`. Both lock the request and check the patient is the clinic's. **erase**
  refuses while an export of the patient is Queued or Running; computes the plan again; deletes the
  erasable records (Patient last, only if no non-accountability row keeps a record) one by one in
  a savepoint with `frappe.delete_doc(..., delete_permanently=True)` as the admin, with their
  Versions and Comments in the same savepoint; a failure keeps the record and appends "not deleted
  (<ErrorClass>): <why>" to the reason; if anything was erased, the ZIPs of the patient's Ready
  exports are removed and those exports marked Expired; stores the outcome (`erased` per row) and
  `erased_on`. Never touches another clinic's records
  (every selection filters on the clinic).
- **notify_breach**: platform roles only and not a clinic member; locks the incident; for each
  row without `breach_record` (skipping purged clinics), inside
  `api.cross_clinic("breach notification to an affected clinic")`, inserts the clinic's Breach
  Record (source Platform, `clinic_notified_on` = `aware_on` = now, description plus the
  platform's actions) and tells the clinic: email and Notification Log to `notices.recipients`
  (Clinic Admins of that clinic only, primary contact) and the Information Officer
  (specs/037), naming the country's regulator and hours. Sets the row's `breach_record` and
  `notified_on`; incident Open → Notified. Idempotent.
- **ensure_processing_record**: if the clinic has none, inserts one from `template()`
  (Clinic GDPR Settings, else `DEFAULT_TEMPLATE`), `{clinic_name}` replaced by plain string
  replacement, inside `api.cross_clinic`.
- **on_lifecycle_event**: Transition with no `from_status` (signup) → `ensure_processing_record`;
  Purge notice → in-app alert listing the clinic's enabled rules. Each in a savepoint; a failure is
  logged, never raised (except `TransactionLost`).
- **daily**: reminders (due soon once, overdue every 7 days; Notification Log and email to the
  clinic's recipients and the handler if still a member of only that clinic), then
  `ensure_processing_record` for every clinic not Archived or purged.

## Hooks part `hooks_parts/gdpr.py`

```python
clinic_scope = {
	"direct": ["Data Subject Request", "Breach Record", "Processing Record", "Retention Rule"],
	"platform": ["Clinic GDPR Settings", "Clinic Breach Incident"],
}
doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.gdpr.on_lifecycle_event"},
	"Data Subject Request": {"on_trash": "clinic_network.audit.refuse_delete"},
	"Breach Record": {"on_trash": "clinic_network.audit.refuse_delete"},
	"Processing Record": {"on_trash": "clinic_network.audit.refuse_delete"},
	"Clinic Breach Incident": {"on_trash": "clinic_network.audit.refuse_delete"},
}
ignore_links_on_delete = ["Data Subject Request", "Clinic Audit Log"]
scheduler_events = {"daily": ["clinic_network.gdpr.daily"]}
```

Patch: `clinic_network.patches.v2_0.gdpr_processing_records` (a Processing Record for every
existing live clinic).
