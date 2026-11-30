# Implementation Plan: Clinic staff invites

**Branch**: `011-staff-invites` | **Spec**: [spec.md](spec.md) | **Contract**: [contracts/staff.md](contracts/staff.md)

## Summary

A clinic admin calls `clinic_network.staff.invite` on their clinic's host. The invite is a
Clinic Staff Invite of that clinic; for an email with no account it carries a hashed single-use
token, emailed as provisioning's activation link on the clinic's platform subdomain. Using the
link creates the user (allowlisted roles, one Company User Permission) and hands over to Frappe's
set-password page. Admins change roles and deactivate members through the same module; each
change writes a Clinic Audit Log row in its own transaction.

## Technical context

Frappe/ERPNext v16.61.0, Marley v16.9.0, Python 3.14, MariaDB 11.8. No new dependency.

## Constitution check

- I Upstream untouched: no upstream edit; Frappe's set-password page. Sessions end through
  `clinic_network.sessions.end_sessions` (specs/022), inside the transaction.
- II Isolated by default: the clinic always comes from `api.current_clinic()`; Clinic Staff Invite
  is `direct` (declared in `hooks_parts/staff.py`); another clinic's member or invite is "not
  found"; one Company User Permission per user (Wave 1's `validate_user_permission` still guards
  it).
- III One public interface: `clinic_network.api` unchanged.
- IV Explicit spans: no raw SQL. `ignore_permissions` only where `staff.py` writes a User, Has Role,
  User Permission, invite or audit row on behalf of a checked clinic admin or a guest holding a
  valid token (each with `# nosemgrep` and its reason, as `provisioning.py` does). No
  `cross_clinic`: nothing spans clinics.
- V Test first: `tests/test_staff.py` (unit and real requests) is written before `staff.py`.
- VI Least invasive: a new DocType, hooks in `hooks_parts/staff.py`.

## Design decisions

1. **Nothing exists until acceptance; the invite never reveals an account.** A user created at
   invite time would make an existing email answer differently (it can't be created) and leave
   half-users behind for invites nobody accepts. With the invite as its own record, every email
   gets the same response and the same pending row; an existing account's address gets a notice
   instead of a link (as signup does for existing emails, specs/003 US2 AC1). Rejected
   alternative: refuse existing emails with one generic message; that tells any clinic admin
   which addresses have an account somewhere on the platform, the leak specs/012 closed for
   Link-to-User fields.
2. **One activation mechanism.** The token, page, endpoint, rate limit and refusal text are
   provisioning's. `provisioning.activate` hands a token that matches no signup to
   `staff.accept` (a 3-line change in `provisioning.py`, outside the card's file list: see the PR's
   "Decisions for you"). The invite stores its own hash because the signup row belongs to the
   first admin.
3. **Allowlist checked against permissions, not only names.** A fixed list plus the
   `clinic_staff_roles` hook (so a clinical app can offer its roles without clinic_network naming
   it), filtered at every use by what the role can do: no automatic, superuser, platform or Flow
   role, and no role with any DocPerm or Custom DocPerm on the account and permission DocTypes.
   A Custom DocPerm added later takes effect at the next invite or role change.
4. **Deactivation = disabled user + sessions ended + a request check.** Frappe refuses a disabled
   user's sign-in, API key and OAuth token, and logs them out when they're disabled in a request.
   `staff.deactivate` also ends sessions explicitly, inside its transaction (outside a request
   there is no login manager), and an `auth_hooks` check refuses any request of a disabled clinic member, which
   closes the race with a session resumed while the change commits. The User Permission stays,
   so the person remains the clinic's former staff and the address can't become another
   clinic's member (spec 3.2: one account per clinic).
5. **Audit rows written in the change's transaction** (`audit.write_entries`, not the queue): an
   invite that rolls back leaves no row, and a committed change always has one. New action
   `staff` on Clinic Audit Log (a 1-line change to `audit.py` and the DocType's options, outside
   the card's file list).
6. **Lifecycle.** Adding access (invite, resend, role change, acceptance) needs `write`; removing it
   (deactivate, revoke) doesn't, so a Suspended clinic can still remove a leaver. Revoking uses
   `db_set` because suspension's backstop refuses saving a Suspended clinic's records. Known side
   effect: saving the deactivated User makes Frappe queue its contact sync after commit, as the
   admin; suspension refuses that Contact write, so in a Suspended clinic the job fails and is
   logged after the deactivation has committed (no effect on access).
7. **Last admin.** A clinic always keeps one active Clinic Admin; an admin can't deactivate
   themselves.

## Files

- `clinic_network/staff.py` (new), `clinic_network/hooks_parts/staff.py` (new)
- `clinic_network/clinic_network/doctype/clinic_staff_invite/` (new)
- `clinic_network/tests/test_staff.py` (new)
- `clinic_network/provisioning.py`: `activate` delegates unknown tokens to `staff.accept` (3 lines)
- `clinic_network/audit.py`, `clinic_network/clinic_network/doctype/clinic_audit_log/clinic_audit_log.json`:
  action `staff`
- `specs/011-staff-invites/`
