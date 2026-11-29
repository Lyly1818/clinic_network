# Contract: Support access grants (`clinic_network.support_access`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.5 (Support
access), 5.1 (Support Access Grant), 7 (Platform and support access). Feature spec:
[../spec.md](../spec.md).

## The record: Support Access Grant (scope `platform`)

| Field | Set by | Notes |
| --- | --- | --- |
| `company` | `request_grant` | the one clinic the grant covers; immutable |
| `platform_user` | `request_grant` | the support person; immutable |
| `reason` | `request_grant` | required; shown to the clinic |
| `expires_on` | `request_grant` | end time (Datetime, seconds); `now < expires_on ≤ now + 72 h`; immutable |
| `status` | the module | `Pending` → `Approved` / `Denied`; `Approved` → `Revoked` / `Expired`; `Pending` → `Expired` |
| `requested_by`, `requested_on` | `request_grant` | the session user, server time |
| `approved_by`, `approved_on` | `approve` | the clinic admin, server time |
| `ended_by`, `ended_on` | `deny`, `revoke`, `expire` | who ended it (empty for expiry) |
| `signature` | `approve` | HMAC-SHA256 over the approval, key `crypto.derived_key("support-access-grant:v1")` |

- Only this module writes the record (`flags.from_support_access`); any other insert or save is
  refused with `frappe.PermissionError`, for every user including Administrator. Delete is always
  refused. DocType permissions: read/report for Platform Admin and System Manager; no create
  (`in_create`), so the form can't make one.
- Clinic members can't read the DocType (platform scope); clinic admins use `clinic_grants()`.

## Whitelisted functions

All are POST except `clinic_grants` (GET). Errors are `frappe.PermissionError` (403) or
`frappe.ValidationError` (417).

| Function | Who | Address |
| --- | --- | --- |
| `request_grant(company, platform_user, reason, expires_on)` | Platform Admin, System Manager | platform |
| `approve(grant)` | Clinic Admin member of the grant's clinic, not the platform user | that clinic's |
| `deny(grant)` | same as approve | that clinic's |
| `revoke(grant)` | the clinic's admin (clinic address), Platform Admin / System Manager (platform address), or the grant's own platform user (any address it may use) | |
| `clinic_grants()` | Clinic Admin member | that clinic's; the clinic is `api.current_clinic()` |

- `approve` refuses a grant that isn't Pending, has expired, or whose platform user already holds
  a live grant (Approved, not expired) for any clinic. It re-checks the platform user's
  eligibility.
- `clinic_grants()` returns, newest first: `name, platform_user, reason, status, requested_on,
  expires_on, approved_by, approved_on, ended_by, ended_on` (status `Expired` computed when the
  end time has passed).
- An hourly job `support_access.expire_grants` sets past-due Pending and Approved grants to
  `Expired`. Enforcement doesn't depend on it.

## Eligibility

- **Platform user**: enabled; holds a platform role (`tenancy.PLATFORM_ROLES`); holds no superuser
  role (`System Manager`, `Administrator`) and isn't Administrator or Guest; belongs to no clinic
  (`tenancy.user_clinics` empty).
- **Approver**: enabled; `tenancy.user_clinics(approver) == {company}` (real membership, not a
  grant); holds `Clinic Admin`; isn't the platform user.

## `granted_clinic(user, clinic) -> str | None`

`clinic` if `user` holds a grant that is active for it right now, else None. Active means, all of:

1. exactly one grant of `user` is `Approved` with `expires_on > now`, and it is for `clinic`
   (two live grants, for any clinics, give nothing);
2. `approved_on ≤ now`, and its signature verifies;
3. `clinic` is a clinic (has a Clinic Account);
4. the platform user and the approver are eligible (above), checked now.

The answer is cached on `frappe.local` for the current request only (and dropped when a grant
changes), so a revocation or expiry applies from the next request.

## The change in `tenancy.py` (security review by a person)

Two guarded calls, nothing else:

- `access(user)`: for a user with no clinic membership, **when `user` is the session user and the
  code runs in a request whose host is a clinic**, `granted_clinic(user, request_clinic())` makes
  the access class `CLINIC` for that clinic. Before the superuser/platform role checks; jobs,
  scheduler, console and other users' permission checks never see a grant.
- `_refusal(user, clinic)`: a clinic address doesn't refuse a non-member whose
  `granted_clinic(user, clinic) == clinic`. This is what lets the support user sign in on (and use
  a session or API key on) the clinic's address.

Everything else follows from access class `CLINIC`: Wave 1's query conditions and `has_permission`
(only that clinic's records; no platform records, so no Clinic Account, wrapped key or grant),
`check_arguments`, the search wrappers, and the suspension gate (the clinic's lifecycle limits).
`user_clinics()` is unchanged, so shares, User lists, billing's and provisioning's clinic-admin
checks and B4's invites never count a grant as membership.

## Audit (hooks_parts/support_access.py)

- `auth_hooks`: `support_access.log_request`. It also runs on a login request once the sign-in
  has succeeded, so the sign-in is the `POST /api/method/login` row. When the user's grant is
  active on the request's clinic, a Clinic Audit Log row is queued (`audit.write_entries`, not
  after commit, so a failed or rolled-back request keeps its row):
  `company`, `user`, `ip`, `action = "cross_clinic"`, `reference_doctype = "Support Access Grant"`,
  `reference_name = <grant>`, `reason = "Support access: <METHOD> <path>[ cmd=<cmd>]"`, `timestamp`.
- `auth_hooks` run in part order (`support_access` before `suspension` and `tenancy`), so requests
  that a later check refuses are logged too.

## Known limits

- **Background jobs** the support user queues (prepared reports, bulk actions) run outside a
  request, where no grant applies, so they fail closed.
- **Realtime rooms** joined while a grant was active keep receiving `doc_update` pings (doctype,
  name, modified) until the socket reconnects. The per-user list updates are computed for other
  users' permission, where no grant applies.
- **Encrypted fields**: a clinical app that decrypts a field for whoever may read the record will
  decrypt it for the support user too. The grant never exposes key material (Clinic Account is
  platform scope).
- **Audit action**: `cross_clinic` until a dedicated `support_access` action is added to Clinic
  Audit Log (outside this card).
