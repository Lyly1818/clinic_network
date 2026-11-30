# Contract: Support access grants (`clinic_network.support_access`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5 (Support
access), 5.1 (Support Access Grant), 7 (Platform and support access). Feature spec:
[../spec.md](../spec.md).

## The record: Support Access Grant (scope `platform`)

| Field | Set by | Notes |
| --- | --- | --- |
| `company` | `request_grant` | the one clinic the grant covers; immutable |
| `platform_user` | `request_grant` | the support account; immutable |
| `reason` | `request_grant` | required; shown to the clinic |
| `roles` | `request_grant` | the support account's roles then (newline-separated, sorted, less `Platform Support` and Frappe's automatic roles); shown to the clinic; signed |
| `expires_on` | `request_grant` | end time (Datetime, seconds); `now < expires_on ≤ now + 72 h`; immutable |
| `status` | the module | `Pending` → `Approved` / `Denied`; `Approved` → `Revoked` / `Expired`; `Pending` → `Expired` |
| `requested_by`, `requested_on` | `request_grant` | the session user, server time |
| `approved_by`, `approved_on` | `approve` | the clinic admin, server time |
| `ended_by`, `ended_on` | `deny`, `revoke`, `expire` | who ended it (empty for expiry) |
| `signature` | `approve` | HMAC-SHA256 over a canonical JSON of name, company, platform_user, approved_by, approved_on, expires_on, roles; key `crypto.derived_key("support-access-grant:v2")` |

- Only this module writes the record (`flags.from_support_access`); any other insert or save is
  refused with `frappe.PermissionError`, for every user including Administrator. Delete is always
  refused. DocType permissions: read/report for Platform Admin and System Manager; no create
  (`in_create`), so the form can't make one.
- Clinic members can't read the DocType (platform scope); clinic admins use `clinic_grants()` and
  `grant_activity()`.

## Whitelisted functions

Errors are `frappe.PermissionError` (403) or `frappe.ValidationError` (417).

| Function | Method | Who | Address |
| --- | --- | --- | --- |
| `request_grant(company, platform_user, reason, expires_on)` | POST | Platform Admin, System Manager; 20 an hour per user | platform |
| `approve(grant)` | POST | Clinic Admin member of the grant's clinic, not the platform user | that clinic's (any of its addresses) |
| `deny(grant)` | POST | same as approve | that clinic's |
| `revoke(grant)` | POST | the clinic's admin (clinic address), Platform Admin / System Manager (platform address), or the grant's own support user (under the grant) | |
| `clinic_grants()` | GET | Clinic Admin member | that clinic's; the clinic is `api.current_clinic()` |
| `grant_activity(grant, start=0)` | GET | Clinic Admin member, for a grant of that clinic | that clinic's |

- `request_grant` refuses a second pending request for the same clinic and person.
- `approve` refuses a grant whose support account's roles differ from those recorded at the
  request. It clears the account's sessions, and when the account holds a grant that ran out but
  isn't marked yet, also its API key (below).
- `approve` refuses a grant that isn't Pending, has expired, whose clinic can't sign in
  (`lifecycle.can(company, "sign_in")`), or whose platform user already holds a live grant
  (Approved, not expired) for any clinic. It re-checks the platform user's eligibility.
- `clinic_grants()` returns, newest first: `name, platform_user, reason, status, requested_by,
  requested_on, expires_on, approved_by, approved_on, ended_by, ended_on, roles` (status `Expired`
  computed when the end time has passed).
- `grant_activity()` returns the grant's Clinic Audit Log rows (its steps and every request made
  under it), oldest first, 500 at a time from `start`: `timestamp, user, ip, reason, patient`.
  Another clinic's grant, or a missing one, is refused alike.
- An hourly job `support_access.expire_grants` sets past-due Pending and Approved grants to
  `Expired`. Enforcement doesn't depend on it.

## Eligibility

- **Support account** (`eligible_support_user`): enabled System User; holds `Platform Support`;
  otherwise holds only roles from the allow-list `SUPPORT_CLINIC_ROLES` (Physician, Nursing User,
  Healthcare Administrator, Sales User; Frappe's automatic roles aside), so never a platform,
  superuser, Clinic Admin, Clinic Auditor, Website Manager or Script Manager role; isn't
  Administrator or Guest; belongs to no clinic (`tenancy.user_clinics` empty). `Platform Support` is not a platform role: outside a grant its holder has access class
  `nobody` and can't sign in anywhere. It is created on install and migrate
  (`support_access.ensure_role`) and has no DocType permissions of its own; the account's other
  roles (Physician, say) decide what it may do inside the clinic.
- **Approver**: enabled; `tenancy.user_clinics(approver) == {company}` (real membership, not a
  grant); holds `Clinic Admin`; isn't the platform user.

## `granted_clinic(user, clinic) -> str | None`

`clinic` if `user` holds a grant that is active for it in this request, else None. Active means,
all of:

1. the code runs in a request whose host is the clinic's **platform subdomain**
   (`passwords.platform_subdomain(clinic)`), never its own domain;
2. exactly one grant of `user` is `Approved` with `expires_on > now`, and it is for `clinic`
   (two live grants, for any clinics, give nothing);
3. `approved_on ≤ now`, `ended_on` is empty, and its signature verifies;
4. `clinic` is a clinic (has a Clinic Account) that can sign in (`lifecycle.can`);
5. the platform user and the approver are eligible (above), checked now, and the platform user's
   roles are a subset of the grant's signed `roles` (a role gained since the approval ends it);
6. the clinic's audit log records no end of the grant (`Support access ended: …`), so a database
   edit that sets a revoked grant back to Approved gives nothing.

The answer is cached on `frappe.local` for the current request only (and dropped when a grant,
User or User Permission changes), so a revocation or expiry applies from the next request.

## The change in `tenancy.py` (security review by a person)

Two guarded calls, nothing else:

- `access(user)`: for a user with no clinic membership, **when `user` is the session user and the
  code runs in a request whose host is a clinic**, `granted_clinic(user, request_clinic())` makes
  the access class `CLINIC` for that clinic. Before the superuser/platform role checks; jobs,
  scheduler, console and other users' permission checks never see a grant.
- `_refusal(user, clinic)`: a clinic address doesn't refuse a non-member whose
  `granted_clinic(user, clinic) == clinic`. This is what lets the support user sign in on (and use
  a session or API key on) the clinic's platform subdomain. `passwords.update_password` uses the
  same rule (`sign_in_refusal`), so a support account's reset key works only there, and only while
  its grant is live.

Everything else follows from access class `CLINIC`: Wave 1's query conditions and `has_permission`
(only that clinic's records; no platform records, so no Clinic Account, wrapped key or grant),
`check_arguments`, the search wrappers, and the suspension gate (the clinic's lifecycle limits).
`user_clinics()` is unchanged, so shares, User lists, billing's, domains' and provisioning's
clinic-admin checks and B4's invites never count a grant as membership. Platform methods check
platform roles (`frappe.only_for`), which a support account never holds.

## Audit (hooks_parts/support_access.py)

- `auth_hooks`: `support_access.log_request`. It also runs on a login request once the sign-in
  has succeeded, so the sign-in is the `POST /api/method/login` row. When the user's grant is
  active on the request's clinic, a Clinic Audit Log row is queued (`audit.write_entries`, not
  after commit, so a failed or rolled-back request keeps its row):
  `company`, `user`, `ip`, `action = "cross_clinic"`, `reference_doctype = "Support Access Grant"`,
  `reference_name = <grant>`, `patient`, `timestamp` and
  `reason = "Support access: <METHOD> <path>[ cmd=<cmd>][ records: <doctype>/<name>, ...]"`.
  - The records (at most 50, then `(and N more)`) are the document route's (`/api/resource/<doctype>/<name>`) and those
    `tenancy.named_records` finds in the arguments; raw arguments are never logged. Another
    clinic's record is shown as `<doctype>/(another clinic)` (the request is refused, and the name
    is that clinic's data).
  - `patient` is the clinic's Patient the request names, directly or through a named record's
    `patient` field.
- A list, report or search call's row also names the DocType it asks for (`doctype=` or `dt=`,
  when it is a DocType) and its argument names, never their values: `... doctype=Patient
  args=doctype,fields,filters`.
- Each step of a grant is a row once it commits (`enqueue_after_commit`), by the user who took it:
  `Support access requested: for <user> until <end>. <reason>`, `Support access approved: …`,
  `Support access ended: Denied | Revoked | Expired`.
- `auth_hooks` run in part order (`support_access` before `suspension` and `tenancy`), so requests
  that a later check refuses are logged too. If a row can't be queued, the request is refused.
- **Realtime**: under a grant, `frappe.realtime.*` methods (the realtime server's room check) are
  refused after the row is queued, so the support user's socket never joins a document or list
  room. Upstream publishes `docinfo_update` with a comment's or email's full content to a
  record's room, and a socket in it would keep receiving those after the grant ends, unlogged.

## Read-only (decided by the user, 2026-11-29)

Under a grant the support user only reads. After the request's row is queued, `log_request`:

- refuses **print and export** by route: the `/printview` and `/printpreview` pages, and any
  method whose name contains `print`, `pdf`, `export` or `download` (Frappe lets whoever may read
  a record print it, and exports check only the role table, so neither is a permission check a
  hook can refuse). The names checked are what Frappe will run: `cmd`; the method the API route
  resolves to, matched with Frappe's own URL map (so `/api/v2/method/<doctype>/<method>` gives the
  controller's method, and a document name may contain "/"); a document method that a dispatcher
  (`run_doc_method`, `runserverobj`, under either name) or v1's `run_method` names; and their
  overrides. `zip` (file archives) counts as export. 403.
- runs the rest of the request in a **read-only transaction** (`frappe.db.read_only()`, with
  `frappe.flags.read_only`, as Frappe's maintenance mode does); `end_read_only` (`after_request`)
  ends it. The database refuses every write, including writes made with `ignore_permissions`,
  `db.set_value` and explicit commits. Only `login`, `logout`, `web_logout` and this module's
  `revoke` may write.

`has_permission["*"]` (`support_access.has_permission`) refuses, under a grant, every permission
type except `read`, `select` and `report`: create, write, delete, submit, cancel, amend, share,
email, print, export, import. A refused write is 403 from that check, or 503 ("This runs in a
read-only transaction") when the database refuses it first (a save locks its row before it
checks). Either way nothing is written. Reads work, including the desk's POST reads.

## Sign-ins end with the grant

When an Approved grant ends (revoked, or expired by the hourly job), the support account's
sessions are ended and its API key is removed, so
neither is valid again under a later grant; the platform issues a new key for the next one. An
ending grant leaves them alone when the account already holds a later live grant.

`approve` clears the account's sessions (a sign-in that passed its check just before the last
grant ended survives that clear-out), and, when the account holds a grant that ran out but isn't
marked yet, also removes its API key. It doesn't mark that grant: the hourly job does, logged as
the system (`Administrator`) in that grant's own clinic's log, so one clinic's admin never appears
in another clinic's log.

All of this happens in the caller's transaction (`clinic_network.sessions.end_sessions`), never
through `frappe.sessions.clear_sessions`, whose `delete_session` commits after each session: a
failure later in `approve`, `revoke` or the expiry job rolls back the grant's change, its audit
step, the session deletes and the key removal (`api_key` and the stored `api_secret`) together.
The cached sessions are dropped at once and again after the commit, by row and by user (a session
can be cached with no row). The sessions known by their rows are dropped first, on their own; the
scan for the others (one per call, 1,000 keys per round trip) is a separate best-effort step, so a
scan that fails or times out never leaves a known session cached (Frappe trusts the cache first). A
cache that can't be reached is logged, not raised: deleting the rows is what ends the sessions. The
same holds for any other failure in the cache step, in the transaction and after the commit (since
specs/003's switch of domain withdrawals to this helper): `approve`, `revoke` and a staff
deactivation commit and the failure is logged at `error` level, instead of failing the action. Such
a failure would be a code bug, not an outage; the cost is a cached session that outlives its row
until the after-commit pass or its expiry. When the support user ends their own grant, their request doesn't write
its session back after the response, and its cookies are cleared. `approve` registers its audit
step before the session clear-out, so the step's after-commit callback runs first.

## Known limits

- **Background jobs** the support user queues (prepared reports, bulk actions) run outside a
  request, where no grant applies, so they fail closed.
- **No realtime** under a grant: forms and lists don't refresh live; the support user reloads.
- **Session length**: Frappe skips its session update under read-only, so a support session isn't
  extended by activity; it ends a fixed time after sign-in (the site's session expiry).
- **Read-only**: writes Frappe defers past the request (`deferred_insert`, such as error logs) still
  land; they are Frappe's own records, not the clinic's. Reading many records through the API is
  still reading: every request is logged. Attachments (`/private/files/`) can be opened, as a read.
- **Encrypted fields**: a clinical app that decrypts a field for whoever may read the record will
  decrypt it for the support user too. The grant never exposes key material (Clinic Account is
  platform scope).
- **Audit action**: `cross_clinic` until a dedicated `support_access` action is added to Clinic
  Audit Log (outside this card).
- **Revocation and the database**: a database writer could still delete the audit row that ends a
  grant. Once the row is sealed (the nightly seal), the clinic's seal chain (`audit.verify_chain`)
  shows the deletion; before that, nothing does, but `ended_on` on the grant still ends it.
- **The end-row check** (point 6) queries the clinic's audit log on each request under a grant,
  filtered by `company` and `timestamp` (both indexed) and `reference_name` (not indexed: the
  Clinic Audit Log DocType is outside this card).
