# Implementation Plan: Password reset on the clinic's address, and no user probing through links

**Branch**: `012-user-link-fixes` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

## Summary

Two internal modules, each with its own hooks part so no other feature's part is edited:

- `clinic_network/passwords.py` + `hooks_parts/passwords.py`
  - `extend_doctype_class["User"] = ClinicUserMixin`: overrides `User._reset_password`, the one
    place Frappe builds every set-password link (Forgot Password, welcome email, expired password
    at sign-in, user invitations). It calls `super()` without sending, swaps the host for the
    clinic's platform subdomain (`clinic_reset_link`, `platform_subdomain`), then sends the mail
    itself. Never a clinic's own domain: its DNS is the clinic's, so whoever controls it could
    collect the keys. Scheme: provisioning's `url_scheme`, else https. A user with no clinic yet and no platform role
    gets the request's clinic when a signed-in user asks (Marley's "Invite as User" creates the
    portal user, and builds its welcome link, before it sets `Patient.user_id`); never a guest. Upstream's
    `reset_password` endpoint is untouched, so its rate limit and generic answer stay as they are.
  - `override_whitelisted_methods["frappe.core.doctype.user.user.update_password"]`: when a key
    is given, looks the key's user up and, if they may not sign in on this host
    (`tenancy.sign_in_refusal`), answers 410 with upstream's invalid-link text before upstream
    changes the password, clears sessions or touches the redirect cache. Otherwise it calls
    upstream's `update_password` unchanged. On the right host nothing else is needed: `login_as`
    then passes `on_login`.
- `clinic_network/user_links.py` + `hooks_parts/user_links.py`
  - `has_permission["*"]`: Frappe runs permission hooks in `Document.insert`/`_save` right before
    `_validate_links`, and no document event runs earlier, so this is the only generic hook that
    can answer before "Could not find User". For a clinic member acting as themselves, on
    `create`/`write`/`submit`, every Link-to-User value (from `meta.get_link_fields()` of the
    DocType and of its child tables, plus Dynamic Links set to `User`) must be a member of the
    member's own clinic, or equal to a stored value of that field on a record the member can read.
    Otherwise one `PermissionError`. Not `doc.company`: this hook runs before
    `scope.has_permission` (Frappe calls permission hooks in reverse), so a payload naming another
    clinic would learn its members, and "unchanged" on its record would show what it holds.
  - `override_whitelisted_methods` for `frappe.desk.form.assign_to.add` / `add_multiple` and
    `frappe.share.add` / `set_permission`: they insert the ToDo / DocShare with
    `ignore_permissions=True`, so the hook above never sees the user; each checks the users it is
    given (`check_users`, same rule and answer) and then calls upstream unchanged. `share.add`
    drops a request's `flags` (upstream hands `**kwargs` to `add_docshare(flags=...)`, where
    `ignore_share_permission` skips the share permission check).

Why not the alternatives:

- `doc_events` on User `validate_reset_password` runs too late in `update_password` (after the
  password is written) and can't change the link.
- Overriding `reset_password` would mean copying its rate limit and generic answer, and would miss
  the welcome email, the expired-password link and invitations.
- Setting `frappe.local.conf.host_name` around the call would also change every other URL built
  in the request and depends on how the site config object is shared.
- Putting the link check into `scope.has_permission` would mix it into the read path; a separate
  hook is simpler and Frappe runs all `has_permission` hooks for writes (any denial wins).

## Coordination with PR #5 (`003-provisioning`, merged first: 495ddbf)

- This change reuses PR #5's helpers: `domains.platform_domain()`, `domains.platform_label()` and
  `domains.settings().url_scheme`. It doesn't use `domains._platform_subdomain`, which falls back
  to any verified domain (a clinic's own included) for a clinic set up by hand;
  `passwords.platform_subdomain(company)` is the strict version, available to PR #14 (resent
  activation link).
- PR #5's activation keeps working: `provisioning.activate` parses the key out of
  `user._reset_password()` and returns a relative `/update-password` on the clinic host it is
  called on.
- PR #5's practitioner `user_id` guard stays; it is stricter (staff only, not portal clients) and
  both run. Both raise through `user_links.refuse()` (one message): the generic guard runs first
  for clinic members, so two texts would tell a member which guard refused. That is the one line
  this change makes in `provisioning.py`.

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: none new

**Testing**: `tests/test_passwords.py` (link host per user kind; update on the right and wrong
hosts through `frappe.app`; generic Forgot Password answer) and `tests/test_user_links.py` (probe
from Clinic A for Clinic B's user, a nonexistent user and Clinic A's user; unchanged foreign
value; child rows; Dynamic Link; platform user unaffected; metadata enumeration of every
affected DocType)

**Constraints**: `clinic_network.api`, `scope.py`, `classification.py` and other features' hooks
parts unchanged; `tenancy.py` gains one public helper.

## Constitution Check

- No upstream edits; extension order respected (`extend_doctype_class` for the link, one
  `override_whitelisted_methods` that delegates to upstream for the early refusal).
- No raw SQL, no `ignore_permissions`, no clinical app named.
- Tests written first and seen failing.
