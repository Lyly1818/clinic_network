# Data Model: Clinic Isolation Core (Wave 1)

Module: **Clinic Network**. Scope column refers to the scope registry (spec FR-006).

## New DocTypes

### Clinic Account — scope `platform`

| Field | Type | Rules |
| --- | --- | --- |
| clinic_name | Data | required |
| company | Link Company | required, unique, read-only after insert |
| status | Select: Trial, Active, Past due, Suspended, Cancelled, Archived | default Trial; transitions are Wave 2 |
| customer | Link Customer | billing customer (Wave 2) |
| primary_contact | Link User | |
| wrapped_data_key | Small Text | hidden, read-only; set on insert by crypto (R9); never exported |
| created_on | Datetime | default now |

Naming: by `company`. Permissions: Platform Admin and System Manager, create/read/write, no
delete (the account holds the wrapped data key; deleting is refused). A clinic is a Company with a
Clinic Account. The Company of a clinic can't be renamed (its name is bound into ciphertext).

### Clinic Domain — scope `platform`

| Field | Type | Rules |
| --- | --- | --- |
| domain | Data | required, unique; stored lowercase without scheme or port |
| company | Link Company | required |
| is_primary | Check | at most one primary per company |
| dns_verified | Check | only verified domains resolve (FR-001) |
| tls_status | Select: Pending, Active, Failed | default Pending |

Naming: by `domain`. On update/trash: clear the domain cache (FR-005).

### Clinic Audit Log — scope `direct`, append-only

| Field | Type |
| --- | --- |
| company | Link Company |
| user | Link User |
| ip | Data |
| reference_doctype | Link DocType |
| reference_name | Dynamic Link |
| patient | Link Patient |
| action | Select: read, print, export, api_read, cross_clinic |
| reason | Small Text |
| timestamp | Datetime |
| chain_hash | Data (read-only; set by the daily seal) |
| chain_index | Int (read-only; position in the clinic's chain, 0 = not sealed yet) |
| sealed_on | Date (read-only) |

No edits or deletes (controller + permissions). Indexed on (company, timestamp). Readable by
System Manager and by the clinic role Clinic Auditor (own clinic's rows only).

### Clinic Audit Seal — scope `platform`, append-only

| Field | Type |
| --- | --- |
| company | Link Company |
| seal_date | Date |
| head_hash | Data |
| row_count | Int (cumulative sealed rows for the clinic) |
| last_log | Link Clinic Audit Log |
| previous_seal_hash | Data (the previous seal's seal_hash) |
| seal_hash | Data (HMAC over previous_seal_hash, company, head_hash, row_count) |

One row per clinic per sealing run.

### Cross Clinic Access Log — scope `platform`, append-only

| Field | Type |
| --- | --- |
| user | Link User |
| reason | Small Text (required) |
| function | Data (calling module.function) |
| timestamp | Datetime |

## Custom Fields on upstream DocTypes

| DocType | Field | Rules |
| --- | --- | --- |
| Patient, Healthcare Practitioner, and every other `direct` DocType without a standard `company` | `company` Link Company | stamped on insert (R7); read-only after insert; mandatory where upstream code always runs in a clinic context (Patient, Healthcare Practitioner), optional on reference carriers |
| File, Comment, Communication, ToDo, Version and the other reference carriers classified `direct` | `company` Link Company | stamped from the referenced record (R5) |

## Scope registry

| Scope | Meaning | Clinic member | Platform role (non-member) |
| --- | --- | --- | --- |
| direct | has `company` | rows of own clinic | none |
| via_parent | child table | rows whose parent is visible | none for direct parents |
| global | shared reference data | read; write by role | by role |
| platform | platform-only | none | by role |
| framework | Frappe internals | Frappe defaults | Frappe defaults |
| (unclassified) | | none | none |

Resolution order (research R6): explicit `clinic_scope` entry → child table → single → standard
`company` field → `frappe` app DocType → unclassified.

## Validation rules (from the spec)

- `company` set on insert, never changed (FR-011, FR-012).
- Links and Dynamic Links from a `direct` record to `direct` records stay within its clinic.
- A `direct` record can be shared only with users of its clinic.
- Files attached to `direct` records are private.
- Audit and cross-clinic rows can't be modified or deleted (FR-022).
