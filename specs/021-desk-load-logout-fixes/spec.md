# Feature Specification: Desk form load and sign-out on a clinic's address

**Feature Branch**: `021-desk-load-logout-fixes`

**Created**: 2026-11-29

**Status**: Draft

**Input**: Two bugs on main found while testing PR #13 (support access): "desk form load returns 500
for clinic users" and "logout on a clinic host is refused".

Source spec sections: 3.2 (clinic resolver: sign-in checks on the clinic's address), 3.4 (isolation
enforcement: `has_permission`; comments carry their record's Company), 11 (isolation tests). No
change to `clinic_network.api`.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Clinic staff open a record's form (Priority: P1)

A staff member of Clinic A opens one of A's patients in the desk. The form loads with the record's
comments; another clinic's record is still refused.

**Why this priority**: the desk's form load (`frappe.desk.form.load.getdoc`) returned 500 for every
clinic member on any record with comments, so the desk was unusable for those records. Frappe asks
whether the user may read each kind of comment on the record with a plain-dict probe
(`frappe._dict`, not a saved document; `get_document_comments`). `scope.has_permission` reached
`doc.is_new()` for it, which a plain dict doesn't have.

**Acceptance Scenarios**:

1. **Given** a comment on A's patient (company A), **When** A's staff load the form on A's
   address, **Then** it returns 200 with that comment, and no comment of Clinic B's.
2. **Given** B's patient, **When** A's staff load its form, **Then** it is refused (403).
3. **Given** a comment probe for A's patient, **Then** A's staff may read; for B's patient, a
   probe naming another clinic, a probe that isn't a Comment's, one with no reference, or one on a
   shared or unclassified record, they may not; and a probe never answers yes to a write.
4. **Given** a record every clinic reads (`global`, such as a Medical Department) with comments,
   files and assignments from Clinic A and Clinic B, **When** A's staff load its form (`getdoc` or
   `get_docinfo`), **Then** they see A's comments and none of B's comments, files, assignments or
   people.

### User Story 2 - Clinic members sign out on their clinic's address (Priority: P1)

A staff member signed in on Clinic A's address signs out (`/api/method/logout`, or v2's
`/api/v2/method/logout`). The response is 200 and the session ends.

**Why this priority**: sign-out returned 401 ("This account does not belong to this clinic") and
rolled back, so the session stayed alive. `LoginManager.logout` signs the request in as Guest,
which runs `on_login`; `tenancy.check_login` refused Guest as a non-member.

**Acceptance Scenarios**:

1. **Given** a session on A's address, **When** the user signs out by either route, **Then** 200,
   and the same cookie is signed out (401).
2. **Given** A's session on B's address, **When** it signs out there, **Then** 403, as for any
   request; the session still works on A's address.

## Requirements *(mandatory)*

- **FR-001**: `scope.has_permission` MUST answer a plain-dict probe (anything that isn't a
  `Document`) yes only for a Comment probe, for reading (read, select, report), whose own company is
  unset or the user's clinic, on a `direct` record of the user's clinic. Anything else, no: Frappe
  reads the comment rows with `frappe.get_all`, which nothing filters by company. Saved documents are
  answered as before.
- **FR-003**: On a record that isn't a clinic record, the desk's form load (`getdoc`,
  `get_docinfo`, `get_communications`, `get_filtered_attachments`, the docinfo `savedocs`, `cancel`
  and `discard` send back, and the activity timeline) MUST give a clinic user only rows stamped with
  their clinic (comments and comment logs, files, communications, assignments) and leave out
  everything with no company to check (shares, view logs, versions, milestones, tags, hook-supplied
  timeline content); the people shown come only from what is left.
- **FR-004**: A clinic user MUST NOT join the realtime room of a record that isn't a clinic record:
  Frappe publishes every new comment and email on a record there in full, whichever clinic wrote it.
- **FR-002**: `tenancy.check_login` MUST not refuse Guest (the sign-in Frappe makes while signing
  out); every other sign-in is checked as before.

## Success Criteria *(mandatory)*

- **SC-001**: The scenarios above pass as real requests with `Host` headers
  (`tests/test_tenancy.py`, `TestDeskAndSignOutEndToEnd`), and fail without the fixes.
- **SC-002**: The full app suite stays green.
