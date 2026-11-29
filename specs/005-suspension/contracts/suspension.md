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
| Anyone acting on a Company without a Clinic Account | — | no (`lifecycle.can()` is True) |

Enforcement only ever adds refusals to Wave 1's; it never allows what Wave 1 refuses. Its
refusals raise `suspension.ClinicLifecycleError` (a `frappe.PermissionError`), with a message
that names the clinic's state, never another clinic's data.

## Paths per capability

| Capability | Where it is enforced | Paths covered |
| --- | --- | --- |
| `sign_in` | `on_login` (`check_login`) and `auth_hooks` (`check_request`) | password login, every later request on a session cookie, API key/secret, OAuth bearer token |
| `read` | `auth_hooks` request gate; `has_permission["*"]` and `permission_query_conditions["*"]` for `direct` and `via_parent` DocTypes | Desk, REST (`/api/resource`, `/api/v2/document`), whitelisted methods, private files, print, report views |
| `write` | `doc_events["*"]` on `direct` DocTypes: `before_insert`, `validate` (existing records), `before_submit`, `before_cancel`, `before_update_after_submit`, `on_trash`, `before_rename`; `has_permission` for write ptypes; the request gate for upstream methods that write without document hooks (`WRITES_WITHOUT_HOOKS`, and document methods in `WRITE_DOC_METHODS` called through `run_doc_method` or `/api/v2/document/.../method/...`) | form save, REST insert/update/delete, rename, submit/cancel, bulk edit, Data Import (the import and each row), file upload, comments, assignments, tags, Marley's status buttons |
| `create_appointments` | as `write`, for a new Patient Appointment or any DocType a `clinic_modules` entry lists in `appointment_doctypes` | Desk, REST, portal booking, Marley's helpers |
| `export` | request gate (`EXPORT_METHODS`, `/printview`, the export task's methods); `has_permission` for `print` / `export` | report export, Data Export, print view, PDF download, the export task's download |
| `sign_started_notes` | `doc_events` as `write`, when a clinical app's `clinic_write_capability` hook says the write is a signing | update of an existing record only (never an insert) |

A write needs exactly one capability (`required_capability(doc, ptype)`):

1. the record is a side effect of reading (Clinic Audit Log rows, Prepared Report) or the acting
   user's own Contact (Frappe syncs it when they edit their profile): none;
2. a `clinic_write_capability` hook for the DocType returns a capability: that one, which must be
   `write`, `create_appointments` or `sign_started_notes` (anything else raises `ValueError`;
   `sign_started_notes` on an insert is treated as `write`);
3. a new appointment DocType record: `create_appointments`;
4. otherwise: `write`.

Exports that read records (print, report export, Data Export) need `read` **and** `export`. The
export task's own download (`clinic_export_methods`) needs `export` only, so a Cancelled clinic
can still fetch its export.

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

`ptype` is `create`, `write`, `submit`, `cancel` or `delete`. A `clinic_write_capability`
function returning `None` falls through to the rules above. Example for "sign a note that was
started before suspension": return `"sign_started_notes"` when the record exists, its saved
status is Draft and the only change is to Signed (plus the signature fields); a Suspended clinic
then signs it, and every other change to it still needs `write`. The function decides what a
started note is; enforcement only guarantees it is an update.

## Banners (`suspension.banner()`, `boot_session`)

`clinic_network.suspension.banner()` (whitelisted, GET, guest allowed) and `bootinfo.clinic_banner`
take the company from `api.current_clinic()` only; no argument can name a company.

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
  Whitelisted Marley methods that do are listed in `WRITES_WITHOUT_HOOKS` and need `write` at the
  request gate; a test scans Marley's whitelisted methods so a new one fails CI until reviewed.
  Server-side calls inside other upstream code (not a request) aren't covered.
- Document hooks don't run for `frappe.delete_doc(..., ignore_on_trash=True)` or a `db_update()`
  called directly; no member-reachable upstream path does either today.
- The scan covers Marley. ERPNext and Frappe whitelisted methods that write with `db.set_value`
  (for example Frappe's like and tag toggles, which touch only `_liked_by` / `_user_tags`) aren't
  gated; extending the scan to them is a follow-up.
- A clinical app's signing may itself write other clinic records (a medical-record row): its
  `clinic_write_capability` function must classify those DocTypes too, or the signing is refused.
- Scheduled jobs run as Administrator and aren't restricted (appointment reminders for existing
  bookings keep going).
