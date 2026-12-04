# Contract: suspension and banners (`clinic_network.suspension`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.6 and 12
(Phase 2: "A failed payment moves the clinic through Past due to Suspended, with export still
available"). Builds on [the lifecycle contract](../../002-clinic-account-lifecycle/contracts/lifecycle.md):
`lifecycle.can()` answers, this module enforces.

## Who is restricted

| Actor (`tenancy.access()`) | Clinic checked | Restricted? |
| --- | --- | --- |
| Clinic member (staff or portal client), kind `clinic` | their clinic | yes |
| Guest, platform role, member of several clinics (kinds `nobody` / `platform`) | the record's `company`, when it is a clinic | yes, for writes (they rarely reach one: Wave 1 already refuses them) |
| Administrator, System Manager outside clinics, `api.cross_clinic(...)`, scheduler jobs run as Administrator (kind `all`) | — | no |
| Recurring documents the scheduler creates for a clinic: Frappe's Auto Repeat (`create_documents`) and ERPNext's Subscription (`process`) | the reference document's `company` (Auto Repeat; else its own), the Subscription's `company`, else the default company (as ERPNext invoices) | yes: nothing is created, submitted, emailed or invoiced while the clinic can't `write` (specs/030) |
| Anyone acting on a Company without a Clinic Account | — | no (`lifecycle.can()` is True) |

Enforcement only ever adds refusals to Wave 1's; it never allows what Wave 1 refuses. Its
refusals raise `suspension.ClinicLifecycleError` (a `frappe.PermissionError`), with a message
that names the clinic's state, never another clinic's data.

## Paths per capability

| Capability | Where it is enforced | Paths covered |
| --- | --- | --- |
| `sign_in` | `on_login` (`check_login`) and `auth_hooks` (`check_request`) | password login, every later request on a session cookie, API key/secret, OAuth bearer token |
| `read` | `auth_hooks` request gate; `has_permission["*"]` and `permission_query_conditions["*"]` for `direct` and `via_parent` DocTypes | Desk, REST (`/api/resource`, `/api/v2/document`), whitelisted methods, private files, print, report views |
| `write` | three layers: (1) `has_permission["*"]` denies write ptypes (`create`, `amend`, `import`, `write`, `submit`, `cancel`, `delete`) on `direct` records, so every upstream method that checks permission before writing is refused, whatever route or dispatcher reached it; (2) `doc_events["*"]` (`before_insert`, `validate`, `before_cancel`, `before_update_after_submit`, `on_trash`, `before_rename`, and an `on_update` / `on_cancel` / `on_update_after_submit` backstop for `ignore_validate`) catch writes made with `ignore_permissions`; (3) the request gate needs `write` for upstream methods that write without document hooks (`WRITES_WITHOUT_HOOKS`; document methods in `WRITE_DOC_METHODS` on every v1/v2 route), for dispatchers whose target needs it (`DISPATCHER_ARGS`: the mapper, tree view and search), and for all of Frappe Flow (`frappe.flow.*`) | form save, REST insert/update/delete, rename, submit/cancel, bulk edit, Data Import (the import and each row), file upload, comments, assignments, tags, Marley's status buttons |
| `create_appointments` | as `write`, for a new Patient Appointment or any DocType a `clinic_modules` entry lists in `appointment_doctypes` | Desk, REST, portal booking, Marley's helpers |
| `export` | request gate (`EXPORT_METHODS`, `/printview`, the export task's methods); `has_permission` for `print` / `export` | report export, Data Export, print view, PDF download, the export task's download |
| `sign_started_notes` | `doc_events` as `write`, when a clinical app's `clinic_write_capability` hook says the write is a signing | update of an existing record only (never an insert) |

A write needs exactly one capability (`required_capability(doc, ptype)`):

1. inserting a row a read leaves behind (Clinic Audit Log, Prepared Report), or updating the
   acting user's own Contact (Frappe syncs it when they edit their profile): none. Changing or
   deleting those rows, or deleting the Contact, still needs `write`;
2. a `clinic_write_capability` hook for the DocType returns a capability: that one, which must be
   `write`, `create_appointments` or `sign_started_notes` (anything else raises `ValueError`;
   `sign_started_notes` on an insert is treated as `write`);
3. a new appointment DocType record: `create_appointments`;
4. otherwise: `write`.

Exports that read records (print, report export, Data Export) need `read` **and** `export`. The
export task's own download (`clinic_export_methods`) needs `export` only, so a Cancelled clinic
can still fetch its export.

## MCP (`/api/v2/mcp`) and Frappe Flow

Frappe 16 serves an MCP endpoint, on by default (`System Settings.enable_mcp`). Its tools
(`call_method`, `call_document_method`) swap in their own method and arguments only after
`auth_hooks` have run, so neither this request gate nor Wave 1's argument guard
(`tenancy.check_arguments`) nor its unsafe-query replacement (`search.replace_unsafe_query`)
sees what they call. `tenancy.check_request` therefore refuses `/api/v2/mcp` (every HTTP method,
batches included) to every access class except `all` (Administrator, System Manager outside
clinics), in every status: clinic members, closed-out users and platform staff. Reopening it for
anyone is a person's decision. This closes the Wave 1 gap on `main` for both guards. As defence in
depth, `frappe.desk.search.search_link` / `search_widget` are wrapped
(`override_whitelisted_methods`, `clinic_network.search`) so an unsafe `query` is replaced on any
route, MCP's `call_method` included. `TestDispatchRoutes` pins
Frappe's API routes and `frappe.app` dispatch, so a new route fails CI until it is reviewed.

Frappe Flow is the same kind of interface: its agent tools (`frappe.flow.tools.builtins._call_api`
/ `_run_action`) call any whitelisted method or document action the model picks, with arguments
it chooses, after `auth_hooks`. It is closed the same way, to everyone but access class `all`, in
every status (the user's decision; platform staff included, after review):
the `/flow` pages, every `frappe.flow.*` method (v1, v2, `cmd`), and the module functions and
document methods of Flow's DocTypes (`tenancy.AGENT_PATHS`, `AGENT_MODULES`,
`is_agent_interface_request()`).

Closing Flow's requests isn't enough on its own: Flow runs an agent's tools through its daemon's
callback (`frappe.flow.daemon.callback.callback`), a Guest-allowed request that switches to the
session's owner before each tool, and a Flow Trigger can start a run with no request at all (a
schedule or document event, as its `run_as`). No request check sees either. So Flow is closed at
four more points, all in `tenancy`:

| Where | What |
| --- | --- |
| `refuse_agent_records` (`doc_events["*"]` `before_insert` / `validate`, any DocType of module "Flow") | only access class `all` may create or change Flow records, on every route (`savedocs`, `frappe.client.insert` / `save`, REST, a trigger firing as its `run_as`); an enabled Flow Trigger may not run as anyone else, and a Flow Session may not be owned by anyone else; switching a trigger off stays possible |
| `check_agent_callback` (start of `check_request`, before its Guest return) | the callback is refused for a session whose owner isn't `all`, which stops runs already in flight |
| `validate_user_roles` / `validate_user_permission` | the Flow User role only for `all` (Administrator, or System Manager outside clinics), new users included; a Flow User can't be given a clinic |
| patch `v2_0.close_flow_to_restricted_users` | existing data: switches off enabled triggers that would run as such a user, fails their sessions' open runs, takes the role away |

On a site that hosts clinics this also closes Flow's guest chats (Guest is access class `nobody`
there). Whether Flow Session transcripts are clinic data is a classification question for Wave 1.

## Cancelled and Archived

- Archived (`sign_in` false): login refused (`AuthenticationError`, 401), and any existing
  session, API key or token is refused on its next request.
- Cancelled (`sign_in` and `export` only): a signed-in member reaches only
  `REACHABLE_WITHOUT_READ` (login, logout, `frappe.auth.get_logged_user`, the banner) and the export
  task's methods. Any other page request is redirected to `/clinic-export`, which shows the days
  left before purge and the download link (staff) or a neutral message (patients); any other API
  call is refused (403).

## Hooks other apps and features declare

```python
# a clinical app's hooks.py (names its own functions only; constitution III)
clinic_modules = [{
	"name": "...", "label": "...", "is_active": "app.routing.clinic_uses_app",
	"appointment_doctypes": ["Therapy Session Booking"],  # new ones need create_appointments
}]
clinic_write_capability = {
	# fn(doc, ptype) -> "sign_started_notes" | "write" | "create_appointments" | None
	"Progress Note": "app.notes.write_capability",
}

# the export task (B1), in hooks_parts/data.py
clinic_export_methods = ["clinic_network.data.export.download"]  # whitelisted, GET; checks its own user
```

**For B1:** a member of a Cancelled clinic gets `1=0` from `query_conditions` and `False` from
`has_permission` on every clinic record. The export job must read as a system user (a job
enqueued as Administrator) or inside `api.cross_clinic(reason)`, never as the member, or it
exports nothing. Its download method only streams the finished file.

`ptype` is `create`, `write`, `submit`, `cancel` or `delete`. A `clinic_write_capability`
function returning `None` falls through to the rules above. Example for "sign a note that was
started before suspension": return `"sign_started_notes"` when the record exists, its saved
status is Draft and the only change is to Signed (plus the signature fields); a Suspended clinic
then signs it, and every other change to it still needs `write`. The function decides what a
started note is; enforcement only guarantees it is an update.

## Banners (`suspension.banner()`)

`clinic_network.suspension.banner()` (whitelisted, GET, guest allowed) takes the company from
`api.current_clinic()` only; no argument can name a company. Desk (`clinic_banner.js`) and the
portal (`clinic_notice.js`) fetch it on every load. It is not put in boot: Frappe caches bootinfo
per user, so a boot banner would show a frozen "days left", or a stale state after a payment.

| Status | Clinic staff (Desk) | Portal client or visitor on the clinic's address |
| --- | --- | --- |
| Trial, Active | none | none |
| Past due | `billing`: payment failed, N days before suspension (`grace_ends_on`) | none (billing isn't the patient's business) |
| Suspended | `suspended`: what still works, what is paused | `notice`: neutral, "online booking and changes are unavailable; contact the clinic" |
| Cancelled | `cancelled`: N days before deletion (`purge_due_on`), export link (on `/clinic-export`, as Desk is unreachable) | `notice` |
| Archived | (can't sign in) | `notice` |

Payload: `{"kind", "status", "message", "days_left", "date"}` or `None`. Staff of another clinic,
platform users and anyone on the platform address get `None`.

## Known limits (reviewed, not enforced here)

- Upstream code that writes with `frappe.db.set_value`, `db_set` or SQL fires no document hooks.
  Whitelisted Frappe, ERPNext and Marley functions and document methods that do are listed in
  `WRITES_WITHOUT_HOOKS` / `WRITE_DOC_METHODS` and need `write` at the request gate; a few that
  change only the acting user's own state (password, theme, notifications read, tours) are in
  `REVIEWED_NOT_CLINIC_WRITES`. A test scans the three apps so a new one fails CI until reviewed.
  **The list fails open**: the scan is a heuristic on each method's own body (direct
  `db.set_value` / `db_set` / `db.delete` / `db.bulk_update` / `db_update`, status updates through
  `set_status(update=True)` or `.update_status(...)`, and SQL `update` / `delete` / `insert`). A
  method that writes through some other helper isn't found and isn't gated. Server-side calls
  inside other upstream code (not a request) aren't covered either.
- Prepared (background) reports: the job runs as the member who queued it. Inside that job only
  (`frappe.local.job.method` is Frappe's `generate_report`, set by the worker, never by a request)
  its Prepared Report row, the result File attached to it and the "Attachment" comment Frappe
  adds for that File may be written; a member still can't
  change or delete a Prepared Report otherwise.
- A Suspended member can't change their profile photo (it's a File, which is clinic data).
- Document hooks don't run for `frappe.delete_doc(..., ignore_on_trash=True)` or a `db_update()`
  called directly; no member-reachable upstream path does either today.
- A clinical app's signing may itself write other clinic records (a medical-record row): its
  `clinic_write_capability` function must classify those DocTypes too, or the signing is refused.
- Scheduled jobs run as Administrator and aren't restricted (appointment reminders for existing
  bookings keep going).
  Except recurring documents (Auto Repeat, Subscription; see "Who is restricted") and
  auto-emailed Process Statements Of Accounts: while the clinic can't `write`, each run is skipped
  and nothing is disabled (specs/030-suspension-recurring). An Auto Repeat's schedule moves on as
  if it had run, so nothing is backfilled. A Subscription resumes where it stopped: a period whose
  invoice fell due during the suspension is invoiced on reactivation if it ended less than one
  billing cycle earlier (ERPNext's `can_generate_new_invoice`); after a longer gap the period
  restarts from that day. A statement is simply not sent while the clinic can't `write`: in
  ERPNext's `send_auto_email` job, recognised behind Frappe's `run_scheduled_job` wrapper by its
  Scheduled Job Type (`suspension.job_method`). A member's POST to it needs `write`
  at the request gate (`WRITES_WITHOUT_HOOKS`); platform staff calling it outside a job are not
  restricted.
