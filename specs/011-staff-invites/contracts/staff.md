# Contract: clinic staff invites (`clinic_network.staff`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.1, 3.2, 3.4, 4.2,
7; ADR-002 §3-4. Feature spec: [../spec.md](../spec.md).

## Endpoints (clinic admin, on their clinic's host)

All take the clinic from `api.current_clinic()` and require the `Clinic Admin` role and
membership of exactly that clinic (`tenancy.user_clinics(user) == {clinic}`); anyone else gets
`frappe.PermissionError` ("Only the clinic's administrator can manage its staff."). Another
clinic's member or invite, a portal patient, or a name that doesn't exist is "not found"
(`frappe.DoesNotExistError`, one text per kind of record).

| Method | HTTP | Needs `write` | Returns |
| --- | --- | --- | --- |
| `clinic_network.staff.assignable_roles()` | GET | | `list[str]` |
| `clinic_network.staff.list_staff()` | GET | | `{"staff": [...], "invites": [...]}` |
| `clinic_network.staff.invite(email, first_name, roles, last_name=None)` | POST | ✓ | invite row |
| `clinic_network.staff.resend_invite(invite)` | POST | ✓ | invite row |
| `clinic_network.staff.revoke_invite(invite)` | POST | | `None` |
| `clinic_network.staff.set_roles(user, roles)` | POST | ✓ | `list[str]` (the member's assignable roles) |
| `clinic_network.staff.deactivate(user)` | POST | | `None` |

- `roles`: a list or a JSON list of role names; at least one; each must be assignable (below),
  else `frappe.ValidationError` naming the role.
- **Needs `write`**: `lifecycle.can(clinic, "write")`, else `frappe.PermissionError` ("The clinic
  can't change its staff in its current status."). Deactivation and revocation only remove
  access, so a Suspended clinic can still do them (the suspension gate lets them through: they
  need `read`). A Cancelled clinic reaches neither (the gate allows only the export).
- **Invite row**: `{"name", "email", "first_name", "last_name", "roles", "status", "expires_on",
  "invited_by"}`. The same shape and values whatever the email's state.
- **Staff row**: `{"user", "full_name", "enabled", "roles"}`: users with a Company User Permission
  for the clinic; `roles` are their roles other than automatic ones.

### `invite`

1. Email lower-cased and validated as one whole address (`frappe.ValidationError` otherwise): no
   `,`, `;` or space, and `EMAIL_MATCH_PATTERN.fullmatch`. Frappe's `validate_email_address` alone
   accepts a comma-separated list and checks only the start of each address.
2. Rate limit: 20 per clinic per hour (`frappe.RateLimitExceededError`, HTTP 429).
3. A pending invite of this clinic for this email is updated (new roles and names, new token, new
   expiry; the old link stops working); otherwise a new one is inserted.
4. If the email has **no account** (no User whose name or email it is): an activation link is
   emailed. If it **has one** (any clinic's staff or patient, a platform user, Administrator's
   address, this clinic's own staff): no token is stored and the address gets a notice saying it
   already has an account and the clinic should invite another address. Either way the response
   and the listed invite are the same.
   If the address is on a **held clinic domain** (`passwords.held_domain`: a clinic domain that
   stopped verifying or was withdrawn, `domains.suspect_domains`; specs/003), nothing is sent, no
   link and no notice: the domain may have changed hands, and its mail with it. (`domains.hold_mail`
   would take the address off the queued email, but keep the email, link included, as an error in
   the Email Queue; nothing is queued at all.) No token is stored,
   and a token stored before the hold is cleared (also past the cap in 5), so the link sent then
   stays refused once the domain verifies again; the admin invites again to send a new one. The
   response, the listed invite (`Pending`, a new expiry as for any send) and the audit row are the
   same as for any other address, and the send is counted as in 5, so past the cap it looks like
   any other address too.
5. At most 3 invite emails (links or notices) per clinic and address per day, and 10 per address
   across clinics (so another clinic can't use up this clinic's). The cap is checked before the
   token changes: past it nothing is sent, the link already sent keeps working, and the response is
   the same. Both counters are counted in one Redis script (`staff._count`): one more on each, or
   on neither if either would pass its limit, so two sends at the same moment can't both take the
   last place and a refused send uses up neither. The script also leaves an expiry on each counter,
   so a counter can't come back from an expiry without one and stop resetting. The hourly invite
   limit is counted the same way; refused attempts don't count towards it.
   `resend_invite` sends the same way (3-5): a new link, the notice, or nothing.
6. If the roles include Clinic Admin, the clinic's primary contact gets an in-app alert.

### `set_roles(user, roles)`

Replaces the member's assignable roles with `roles`; roles outside the assignable set that they
hold are kept. Refused if it would leave the clinic without an active Clinic Admin (checked under a
lock on the Clinic Account row, with a locking read of the admins), for a member with a Role
Profile (Frappe resets their roles from it on save), and for removing Clinic Admin from the
clinic's primary contact (it holds the clinic's billing; only the platform moves it). Removing
Clinic Admin revokes the pending invites that member sent, each with an audit row. Granting or
removing Clinic Admin alerts the primary contact.

### `deactivate(user)`

Sets `enabled = 0`, clears `reset_password_key` (a reset link sent earlier can't set a password)
and the API key and secret, removes every share of the member's User document except Frappe's
self-share, ends every session of the user and revokes the pending invites they sent, each with an
audit row. Sessions end inside the deactivation's transaction (`clinic_network.sessions.end_sessions`:
the Sessions rows are deleted and the cached sessions dropped now and again after the commit), not
with Frappe's `clear_sessions`, which commits after each session it deletes: a failure later in the
deactivation rolls all of it back, sessions included. They end before the User is saved: in a
request, Frappe's own sign-out on disable (`User.check_enable_disable` → `login_manager.logout` →
`clear_sessions`) then finds none, so it deletes and commits nothing. The User
Permission and roles stay (the account remains the clinic's former staff). Refused for oneself,
for the clinic's primary contact, and for the clinic's last active Clinic Admin (under the Clinic
Account lock, as in `set_roles`). Deactivating a Clinic Admin alerts the primary contact. Already
disabled: no-op (no audit row).

Holders of platform, superuser or Platform Support roles (specs/008) are never treated as the
clinic's staff or admins by these endpoints ("not found"; not counted as a remaining admin), and
those roles are never assignable, even when a `clinic_staff_roles` hook names them. A support
user's live grant makes them access class `clinic` for their own requests, but never a staff
member (no Company User Permission), so every endpoint refuses them.

## Assignable roles

`staff.assignable_roles()` = (`ASSIGNABLE_ROLES` ∪ roles named by the `clinic_staff_roles` hook)
minus every role that:

- doesn't exist or is disabled;
- is automatic (`Guest`, `All`, `Desk User`, `Administrator`), superuser (`System Manager`), a
  platform role (`tenancy.PLATFORM_ROLES`), `Platform Support` (specs/008) or Flow's role;
- has any DocPerm or Custom DocPerm row on a `PROTECTED_DOCTYPES` DocType: `User`,
  `User Permission`, `Role`, `Role Profile`, `Module Profile`, `Has Role`, `DocPerm`,
  `Custom DocPerm`, `Custom Role`, `User Group`, `User Type`.

`ASSIGNABLE_ROLES` = `Clinic Admin`, `Healthcare Administrator`, `Physician`, `Nursing User`,
`Laboratory User`, `LabTest Approver`, `Accounts User`, `Clinic Auditor`.

```python
# hooks of a clinical app: roles its clinic admins may give through this endpoint
clinic_staff_roles = ["Some Clinical Role"]
```

The check runs at every invite, role change and acceptance, so a permission added to a role later
(a Custom DocPerm) stops it being assignable from then on.

## Accepting (guest, the clinic's platform subdomain): provisioning's activation link

The emailed link is `<scheme>://<clinic's platform subdomain>/clinic-activate?token=<token>` (host from `provisioning._activation_host`), the
page provisioning serves. Its button posts to `clinic_network.provisioning.activate` (rate limit
10 per hour per IP or IPv6 /64, shared with clinic activations). A token that matches no signup is
handed to `staff.accept(token)`:

- Token: `secrets.token_urlsafe(32)`, only its SHA-256 stored (`Clinic Staff Invite.token_hash`),
  valid `activation_days` (Clinic Provisioning Settings, default 7), single use.
- Refused, with "This link is invalid or has expired." and without burning the token: unknown,
  used, revoked, superseded or expired token; a request host that isn't the clinic's verified platform subdomain (`provisioning._on_platform_subdomain`: not another clinic's, the platform's, or the clinic's own domain); a
  clinic that can't `write`; an email that has an account by now; an email on a held clinic
  domain (`passwords.held_domain`, specs/003); a role no longer assignable; a
  sender who is no longer an active Clinic Admin of the clinic (deactivated, demoted or disabled,
  also outside this module). The token is compared again under the invite's row lock.
- Locks, in the same order as `deactivate` and `set_roles`: the clinic's Clinic Account row first,
  then the invite row, then the locking read of the admins. Without the clinic lock first, an
  acceptance (invite row, then the admins' User rows) and a deactivation (the admin's User row, then
  their invites) running at the same moment would deadlock, and MariaDB would roll one back.
- On success, in one transaction: the User (System User, the invited roles, no welcome email), its
  Company User Permission (`apply_to_all_doctypes`, `is_default`) and default Company; the invite
  is `Accepted` (token cleared, `user`, `accepted_on`); an audit row. Returns
  `/update-password?key=<key>` (a fresh Frappe reset key, so Frappe's 20-minute window starts at
  the click).

## Audit

One Clinic Audit Log row per change, written in the change's transaction (it commits or rolls
back with it): `action = "staff"`, `company` = the clinic, `user` = the actor (Guest for an
acceptance), `reference_doctype` / `reference_name` = the User or the Clinic Staff Invite, `reason`
= what changed:

| Change | reference | reason |
| --- | --- | --- |
| invite / resend | Clinic Staff Invite | `Invited <masked email> as <roles>` / `Invite to <masked email> sent again as <roles>` |
| accept | User | `Invitation accepted by <user> as <roles>` |
| revoke | Clinic Staff Invite | `Invite to <masked email> revoked` (`: its sender <user> was deactivated` / `is no longer a Clinic Admin` when it went with its sender) |
| role change | User | `Roles of <user>: <old> -> <new>` |
| deactivate | User | `Deactivated <user>` |
| job refused (`check_job`) | User | `Background job <method> of a deactivated account refused` (queued, not in a change's transaction: `user` = the member) |

Invitee addresses are masked in audit rows (`i***@example.org`): an invite that is never accepted
is deleted 30 days after it ends, while the audit row stays for ever.

## A member's own User document (`doc_events`)

- `staff.validate_user_share` (DocShare `validate`): a clinic member's User document is shared only
  with that member (Frappe's self-share on every save); any other share of it, or a share with
  everyone, is refused unless the actor is unrestricted. A share gives write on `enabled` and the
  password, which a colleague could use to undo a deactivation.
- `staff.guard_member_account` (User `before_validate`): on a clinic member's account, only the
  member or an unrestricted user sets the password (`new_password`, as `change_password` does), and
  only an unrestricted user changes `enabled` from 0 to 1.

## Requests of disabled members (`auth_hooks`)

`staff.check_request`: an authenticated request (cookie, API key, OAuth) by a clinic member whose
User is disabled is refused (`frappe.AuthenticationError`). Frappe itself refuses a disabled user's
API key (`validate_api_key_secret` filters on `enabled`) and OAuth token (`validate_oauth` →
`verify_request` → `OAuthWebRequestValidator.validate_bearer_token`, which checks `enabled`), and
logs them out when they are disabled in a request. This check closes what that leaves: a session
resumed while the deactivation was committing, a deactivation outside a request.

`staff.check_job` (`before_job`): a background job queued by a clinic member who is disabled by the
time it runs (bulk update, data import, prepared report) is refused; Frappe's `execute_job` runs it
as them without checking `enabled`. The audit writers (`audit.write_entries`,
`audit.write_cross_clinic_log`) still run, so the member's last requests are audited. Frappe calls
`before_job` outside `execute_job`'s `try`, so a refusal leaves no Error Log row and only shows as
failed in RQ: before refusing, `check_job` queues a Clinic Audit Log row for the member's clinic
(action `staff`, the job's method name, never its arguments).

**Known limit** (traced, not tested): a realtime socket opened before deactivation stays in the
`doc:` rooms it had joined until it disconnects: Frappe's realtime server checks the session when a
socket connects and when it joins a room, not afterwards. It keeps receiving Frappe's update
notices for those documents (document name and time of change); it can't join new rooms or fetch
anything, since its session is gone.

## Daily job: `staff.expire_invites`

Pending invites past `expires_on` → `Expired` (token cleared). Expired and Revoked invites are
deleted 30 days after they last changed.
