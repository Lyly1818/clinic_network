# Research: Clinic Isolation Core (Wave 1)

All findings were checked against the pinned sources (Frappe v16.61.0, ERPNext v16.61.0, Marley
v16.9.0). File references are to those repositories.

## R1. Where to resolve the clinic and where to enforce membership

- **Decision**: Resolve the request host to a clinic in `before_request`; enforce that the
  authenticated user belongs to that clinic in an `auth_hooks` handler (every request) and refuse
  mismatched interactive logins in `on_login`.
- **Rationale**: `frappe/app.py` runs `init_request` (cookie session loaded, then `before_request`
  hooks) and only then `validate_auth()`, which handles API keys and OAuth and finally calls every
  `auth_hooks` entry (`frappe/auth.py:641-664, 762`). So `before_request` can't see token users, but
  `auth_hooks` sees every authenticated user, whatever the method. `LoginManager.post_login` runs
  `on_login` *before* `make_session` (`auth.py:174-180`), while `on_session_creation` runs after
  the session exists; refusing in `on_login` means a refused login never gets a session or cookie.
- **Found in implementation**: `/api/method/login` is processed while Frappe builds the request
  (`HTTPRequest()` in `init_request`), *before* `before_request` hooks run, so `on_login` can't use
  the clinic resolved by `before_request`; it resolves the host itself. End-to-end tests with real
  `Host` headers caught this.
- **Alternatives**: `on_session_creation` only (source spec 10.4): misses API keys and OAuth, and
  runs after the session is stored. Checking in `before_request`: runs before token auth.

## R2. Which clinic a user belongs to

- **Decision**: A user's clinics are the Companies in their `User Permission` rows
  (`allow = "Company"`) plus the companies of Patients whose `user_id` is the user (portal
  clients). Exactly one clinic → the user is a *clinic member*, restricted to it. More than one →
  refused everywhere (each person has one account per clinic). None → not a clinic member.
- **Rationale**: Company User Permissions are the source spec's layer 1 (3.4) and already make
  Frappe filter link fields, lists and reports by Company. Marley's portal binding is
  `Patient.user_id` (`patient.json`: Read Only, options User); the source spec's `portal_user`
  (5.1) would duplicate it, which constitution principle VI rules out.
- **Alternatives**: a custom "clinic" field on User: duplicates User Permissions and bypasses the
  framework's own filtering.

**Amended after the Marley regression run**: a clinic is a Company *with a Clinic Account*. Only
permissions on such Companies make a user a clinic member, and the site-level rules (mandatory
Patient clinic, immutability, link and share checks, private files, fail-closed access) act only
on clinic records and only on sites that host clinics. ERPNext creates Company User Permissions
for any Employee with a user (`employee.py` `update_user_permissions`), and Marley's own suite
creates patients with no clinic; without this scoping, `clinic_network` changed upstream
behaviour on sites and Companies that aren't clinics.

## R3. Access classes (who is filtered how)

| Who | Clinic data (`direct`) | Platform data | Unclassified |
| --- | --- | --- | --- |
| `Administrator` | all | all | all |
| Clinic member | own clinic only | none | none |
| Non-member holding a Platform role | none (source spec 4.2) | yes (by role) | none |
| `System Manager` with no clinic (installation superuser) | all | by role | by role |
| Any other non-member, on a site that hosts clinics | none | none | none |
| Anyone, on a site that hosts no clinics | upstream behaviour | | |

- **Rationale**: fail closed on clinic sites (review finding 10): a user who is neither a member
  nor a superuser sees no clinic data in any context, including jobs and the console. A site with
  no clinics keeps upstream behaviour, so Marley's and ERPNext's own suites run unchanged (SC-007).
- **User records**: clinic members see only their own clinic's staff and portal clients, and
  themselves (review finding 2).
- **Consequence**: a `System Manager` with no clinic is an installation superuser, equivalent to
  `Administrator`. Platform staff therefore get Platform roles only, never `System Manager`.
- **Clinic members never hold `System Manager`** (enforced on User and User Permission). On a
  shared site that role can write Server Scripts, edit DocType permissions and site settings, and
  read framework records (User, User Permission, Version, Error Log, Deleted Document) for every
  clinic. Clinic administration gets its own role in Wave 2 (provisioning).
- **Current clinic**: `api.current_clinic()` returns the request's clinic; outside a request it
  returns the acting user's clinic if they are a clinic member, else `None`.

## R4. Generic enforcement hooks

- **Decision**: One wildcard `permission_query_conditions["*"]` and one wildcard
  `has_permission["*"]`, both dispatching on the scope registry.
- **Rationale**: Frappe v16 merges `hooks[doctype] + hooks["*"]` in `DatabaseQuery.get_permission_query_conditions`
  (`model/db_query.py:1180-1185`), in the query builder (`database/query.py:1698-1706`) and in
  `has_controller_permissions` (`permissions.py:491-492`). Conditions are ANDed with match
  conditions. `has_permission` returns `True` for `Administrator` before hooks run
  (`permissions.py:108`); list conditions are still computed for Administrator, so the hook
  returns `""` for unrestricted users.
- **Child tables** (`via_parent`): `get_list(child, parent_doctype=...)` checks the parent's
  permission and then applies the *child's* query conditions (`db_query.py:626-645`). The hook
  therefore restricts child rows to parents of the user's clinic for every direct parent doctype
  that uses the table.
- **Alternatives**: per-doctype hook dicts (source spec 10.1): need regenerating whenever the
  registry changes and miss new doctypes, which breaks "secure by default".

## R5. Leak paths outside the permission hooks (found in research)

| Path | Frappe behaviour | Decision |
| --- | --- | --- |
| Document sharing | `has_permission` grants access if the doc is shared even after a controller hook denies (`permissions.py` `false_if_not_shared`); lists OR shared names after hook conditions (`db_query.py:1107`) | Validate `DocShare`: a `direct` record can be shared only with a user of its clinic |
| Link fields | Link validation checks existence without permissions, so the API accepts a Clinic B patient on a Clinic A record | Validate that every Link / Dynamic Link to a `direct` doctype points to the record's own clinic |
| Files, Comments, Communications, ToDos, Versions | List conditions are per *doctype* (e.g. `file.py:1156`, `comment.py:154`), not per document: a clinic user can list another clinic's file names and comment text | Classify as `direct`; a `company` Custom Field is stamped from the referenced record (source spec 3.4: "Files, comments, communications … carry their record's Company") |
| Global search | Re-checks `frappe.has_permission` per result (`utils/global_search.py:538`) | Covered by the wildcard `has_permission` |
| Query and Script reports | Run arbitrary SQL; every entry point (`run`, `get_script`, export, prepared reports, auto-email, agent tools) passes through `get_report_doc` → `Report.is_permitted()` (`desk/query_report.py:30-59`) | Extend `Report` with a mixin (`extend_doctype_class`, `model/document.py:205-233`, mixins first in MRO) whose `is_permitted` denies clinic members any Query/Script report not on the safe list (`clinic_safe_reports` hook). Report Builder reports use `get_list` and stay allowed |
| Print, PDF, export, report view, link search, group-by counts | All go through `has_permission` or `get_list` | Covered |
| Public files | `/files/...` is served without permission checks | Files attached to `direct` records are forced private, through a `File` mixin: File's own `before_insert` writes the content before any `doc_events` hook runs |
| Upstream search queries | `standard_queries` replace link search; Marley's `get_practitioner_list` uses `frappe.get_all` (no permissions) and listed every clinic's practitioners (caught by the isolation suite) | Register a wrapper (Frappe uses the last entry; clinic_network installs last) that runs the upstream query and keeps rows the user's `get_list` returns; a contract test fails if an upstream app adds an unwrapped one |
| Whitelisted API methods | Marley alone whitelists 203 methods; some read a caller-named record with `get_all` or SQL | The per-request auth hook refuses a clinic member's request whose arguments name another clinic's record (`patient`, `practitioner`, `appointment`, `doctype`+`name` pairs, ...) |

## R6. Classification of ~1,000 installed DocTypes

Counts in the pinned apps (non-virtual): frappe 175 other / 35 single / 119 child; erpnext 118 with
`company`, 130 other, 31 single, 254 child; healthcare 29 with `company`, 56 other, 2 single, 48
child.

- **Decision**: Rules for unambiguous cases, explicit lists for everything else:
  1. explicit entry in any app's `clinic_scope` wins;
  2. child tables → `via_parent`;
  3. single (settings) DocTypes → `global`;
  4. a standard `company` Link field → `direct`;
  5. DocTypes of the `frappe` app → `framework` (the framework itself), except the
     reference-carrying ones listed as `direct` (R5);
  6. anything else (ERPNext and Marley DocTypes without `company`, DocTypes of apps installed
     later, custom DocTypes) must be listed explicitly; otherwise it is unclassified and blocked.
- ERPNext/Marley DocTypes without `company` were classified by reading their fields: those linking
  to a patient, practitioner, customer or another `direct` record hold clinic data → `direct`
  with a `company` Custom Field; master and reference data → `global`.
- **Rationale**: Rules 2–5 can't misclassify (the framework, settings and child tables have one
  meaning), so explicit review effort goes where judgement is needed, and an upstream update that
  adds a DocType without `company` still fails the classification test.
- **Alternatives**: listing all ~1,000 DocTypes by hand: unreviewable; "default to global":
  silently shares new upstream data.

## R7. Company stamping and inference

- **Decision**: On insert of a `direct` record: keep an explicit `company`; else infer it from the
  record's links to `direct` records (all must agree); else use `current_clinic()`; else the user's
  default Company (system contexts). Refuse if the result differs from the request/user clinic for
  a clinic member. Block any later change.
- **Rationale**: inference makes records created by upstream background code (as Administrator,
  e.g. Patient Medical Record from an encounter) land in the right clinic; the default-company
  fallback keeps Marley's single-company behaviour and its test suite unchanged.

## R8. Custom Fields

- **Decision**: Declare `company` and other custom fields in code and apply them with
  `frappe.custom.doctype.custom_field.custom_field.create_custom_fields(..., update=True)` from
  `after_install` and `after_migrate`, owned by module "Clinic Network".
- **Rationale**: the same mechanism ERPNext uses for regional fields; idempotent, reviewable in a
  diff, and it covers the registry-driven list (a field per `direct` DocType lacking `company`),
  which an exported fixture can't express. Fixtures stay the mechanism for UI customisation done
  in Desk.

## R9. Per-clinic encryption

- **Decision**: AES-256-GCM (`cryptography`, already a Frappe dependency). A 32-byte data key per
  clinic, generated when the Clinic Account is created and stored wrapped by the master key
  (`CLINIC_MASTER_KEY` environment variable, else `clinic_master_key` in site config, base64), with
  the Company name as associated data. Values are `enc:v1:` + base64(nonce ‖ ciphertext), again
  with the Company as associated data, so a value moved to another clinic fails authentication.

## R10. Audit log and tamper evidence

**Amended after review finding 5**: the chain is HMAC-SHA256 under a key derived from the master
key (never in the database), seals are chained to each other, and each committed seal's head is
appended to an anchor file outside the database (`clinic_audit_anchor_path`, default the site's
`logs/clinic_audit_anchor.jsonl`; point it at append-only storage in production). Removing the
latest seal with its rows is caught against the anchor. The anchor is written after commit, so a
rolled-back seal isn't mistaken for a removed one. Clinic Auditor (clinic role) reads its own
clinic's trail.

- **Decision**: `api.log_access` enqueues rows (`frappe.enqueue`, short queue; synchronous in
  tests) so reads don't wait on writes. Rows are append-only: DocType permissions grant create and
  read only, the controller refuses updates and deletes, and the wildcard `has_permission` denies
  write/delete to everyone but `Administrator`. A daily job seals each clinic's new rows into a
  SHA-256 hash chain (`chain_hash = sha256(previous_chain_hash ‖ row_digest)`, position in
  `chain_index`) and records the chain head and row count in a Clinic Audit Seal; the integrity check recomputes the chain and
  compares the head and count, so edits, insertions and deletions (including of the last row) are
  detected.

## R11. Tests and fixtures

- `frappe.tests.IntegrationTestCase` and the `set_user` context manager
  (`tests/classes/context_managers.py:49`). `before_tests` hooks run per app (`testing/environment.py:191`),
  so clinic_network's suite builds its own two-clinic fixture: two Companies, a Clinic Account and
  verified Clinic Domain each, staff users with a Company User Permission, a practitioner, a
  service unit and patients per clinic. Marley's own test factories show the minimum fields.
- **Non-MH regression (SC-007)**: a CI job runs Marley's own suite with clinic_network installed.

## R12. Local development

- Docker bench (`devbench/` beside the repos) mirroring CI: Python 3.14, Node 24, MariaDB 11.8,
  pinned upstream, clinic_network soft-linked from the checkout.
