# Feature Specification: Password reset on the clinic's address, and no user probing through links

**Feature Branch**: `012-user-link-fixes`

**Created**: 2026-11-28

**Status**: Draft

**Input**: Two Wave 1 gaps found by the independent security review of PR #5 (`003-provisioning`),
outside that PR's scope: "Forgot Password doesn't work for clinic members" and "Link-to-User
validation lets a clinic admin probe whether users exist in other clinics".

Source spec sections: 3.2 (clinic resolver: clinic members sign in only on their clinic's
address), 3.4 (isolation enforcement), 7 (session security; clinic isolation), 11 (isolation
tests). No change to `clinic_network.api`.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic member can reset a forgotten password (Priority: P1)

A clinic's staff member or portal client who forgot their password uses Forgot Password. The email
they get links to their own clinic's address, and setting a new password there signs them in.

**Why this priority**: without it, a clinic member who forgets their password is locked out for
good. Frappe builds the link with `get_url(..., allow_header_override=False)`, which is the site
name (the platform host). On the platform host `update_password` signs the user in, `on_login`
refuses clinic members there, the request rolls back, and the password is never saved.

**Independent Test**: request a reset for a member of Clinic A from any host; the link's host is
Clinic A's platform subdomain (`<slug>.<platform domain>`); POST the key and a new password there
through `frappe.app`; the new password works.

**Acceptance Scenarios**:

1. **Given** a member (staff or portal client) of Clinic A, **When** a reset link is built for
   them (Forgot Password on any host, the welcome email, an expired password at sign-in, an
   invitation), **Then** the link points to Clinic A's platform subdomain, over https (outside
   developer mode), never to a domain the clinic controls itself.
2. **Given** that link, **When** the member sets a new password on Clinic A's host, **Then** it is
   saved and they are signed in.
3. **Given** the same key, **When** it is used on Clinic B's host or the platform host, **Then**
   the answer is the one for an invalid link (HTTP 410), the password is unchanged, the key still
   works on Clinic A's host, and no sessions are logged out.
4. **Given** a platform user or Administrator, **When** a reset link is built, **Then** it is
   upstream's link (the site's address), unchanged.
5. **Given** any email address, existing or not, in any clinic or none, **When** Forgot Password
   is used, **Then** the response is upstream's single generic message.

---

### User Story 2 - A clinic can't learn which users exist in other clinics (Priority: P1)

A clinic member who can write a record with a Link-to-User field (Clinical Note `user`, Shift
Handover `handed_over_to`, ToDo `allocated_to`, ...) can only name users of their own clinic.
Naming anyone else, whether that user exists in another clinic or doesn't exist at all, gets one
generic answer.

**Why this priority**: Frappe validates links before any document event runs, and its answer
("Could not find User x") differs from a successful save, so any writable Link-to-User field is
an oracle for "does this email have an account on the platform". PR #5 closes it for Healthcare
Practitioner `user_id` only.

**Independent Test**: as Clinic A's staff, insert a Clinical Note naming (a) Clinic B's staff,
(b) a nonexistent email, (c) Clinic A's staff. (a) and (b) fail with the same error type and
message; (c) succeeds.

**Acceptance Scenarios**:

1. **Given** a clinic member, **When** they create or save any record (any scope, child rows and
   Dynamic Links to User included) with a Link-to-User value that names a user of another clinic,
   a platform user, or nobody, **Then** it is refused with one `PermissionError` and one message,
   before Frappe's link validation.
2. **Given** a clinic member, **When** the value names a staff member or portal client of their
   own clinic, **Then** the write proceeds as before.
3. **Given** a record saved before this change that holds a foreign user (for example
   `Administrator`), **When** a clinic member saves it without changing that field, **Then** it
   proceeds.
4. **Given** a platform user, Administrator, a background job or `cross_clinic`, **Then** behaviour
   is upstream's.
5. **Given** every DocType that has a Link-to-User field (from metadata, child tables included)
   and that the clinic staff roles can create, **When** the probe is run on it, **Then** it is
   refused: a new DocType or Custom Field is covered without a list to update.

### Edge Cases

- A member of two clinics or a user with no clinic on a clinic site: `tenancy.access` gives
  `nobody`, so their writes are refused by Wave 1's hooks before this check matters.
- Server code that saves with `ignore_permissions=True` skips permission hooks, and Frappe
  validates links before `before_validate`; no app hook runs earlier there. Four upstream endpoints
  do that with a user taken from the request: Assign To (`frappe.desk.form.assign_to.add`,
  `add_multiple`) and Share (`frappe.share.add`, `set_permission`). Before this change they
  answered 403 "Clinic records can be shared only within the clinic" for another clinic's user and
  417 "Could not find" for a missing one. Each gets an override that checks the named users with
  the same rule and answer, then calls upstream unchanged. Other `ignore_permissions` saves take
  their users from code, not from the requester.
- A clinic with no verified platform subdomain, or a site with no platform domain configured: the
  reset link stays upstream's (it fails closed; no key is sent to a host the clinic controls).
- A clinic's own domain (verified, TLS Active, even primary) never receives a reset link: whoever
  controls its DNS could point it at their own server and collect every key (review of #11, R2).
- A save naming another clinic's `company`, or of another clinic's record: the user values are
  checked against the member's own clinic, and "unchanged" counts only on a record the member can
  read, so neither the other clinic's members nor its stored values show (review of #11, R1).

## Requirements *(mandatory)*

- **FR-001**: Every reset link built for a member of exactly one clinic uses that clinic's verified
  platform subdomain `<slug>.<platform domain>` (platform domain: Clinic Provisioning Settings once
  installed, else site config `clinic_platform_domain`), never a clinic's own domain and never the
  request's Host header; https unless the site is in developer mode (or Provisioning's
  `url_scheme`). A user with no clinic yet and no platform or superuser role (Marley's "Invite as
  User" builds the welcome link before it sets `Patient.user_id`) gets the request's clinic, only
  when a signed-in user (not a guest) makes the request; otherwise upstream's link.
- **FR-002**: `update_password` with a key refuses, before changing anything, a key whose user may
  not sign in on the request's host (`tenancy` sign-in rules), with upstream's invalid-link answer.
- **FR-003**: Forgot Password's response and status are identical for every input.
- **FR-004**: For a clinic member acting as themselves, a create, write or submit permission check
  refuses any new or changed Link-to-User value (fields, child-table fields, Dynamic Links whose
  type is User) that isn't a member of the member's own clinic (never the record's `company`,
  which a payload can name), with one message. A value counts as unchanged only on a stored
  record the member can read.
- **FR-005**: The check runs inside `has_permission`, which Frappe calls before `_validate_links`.
- **FR-006**: Assign To and Share endpoints apply FR-004's rule to the users they are given, before
  upstream runs, with the same answer. Share never passes request `flags` upstream (they would
  skip the share permission check); removing a share needs no user check.

## Success Criteria

- **SC-001**: The two-clinic tests above pass end to end through `frappe.app` with Host headers.
- **SC-002**: The metadata-driven probe covers every affected DocType; Marley's Clinical Note,
  Intake Output Entry, Medication Administration, Nursing Care Plan and Shift Handover are among
  them.
- **SC-003**: The full clinic_network suite, ruff, import-linter and Semgrep pass.
