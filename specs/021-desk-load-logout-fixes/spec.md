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
3. **Given** a comment probe for A's patient, **Then** A's staff may read; for B's patient they may
   not; and a probe never answers yes to a write.

### User Story 2 - Clinic members sign out on their clinic's address (Priority: P1)

A staff member signed in on Clinic A's address signs out (`/api/method/logout`, or v2's
`/api/v2/method/logout`). The response is 200 and the session ends.

**Why this priority**: sign-out returned 401 ("This account does not belong to this clinic") and
rolled back, so the session stayed alive. `LoginManager.logout` signs the request in as Guest,
which runs `on_login`; `tenancy.check_login` refused Guest as a non-member.

**Acceptance Scenarios**:

1. **Given** a session on A's address, **When** the user signs out by either route, **Then** 200,
   and the same cookie no longer belongs to the user.

## Requirements *(mandatory)*

- **FR-001**: `scope.has_permission` MUST answer a plain-dict probe (anything that isn't a
  `BaseDocument`) for the record it refers to (`reference_doctype`, `reference_name`): for reading
  only (read, select, report); for a `direct` record only when it is the user's clinic's; with no
  reference, no. Saved documents are answered as before.
- **FR-002**: `tenancy.check_login` MUST not refuse Guest (the sign-in Frappe makes while signing
  out); every other sign-in is checked as before.

## Success Criteria *(mandatory)*

- **SC-001**: The scenarios above pass as real requests with `Host` headers
  (`tests/test_tenancy.py`, `TestDeskAndSignOutEndToEnd`), and fail without the fixes.
- **SC-002**: The full app suite stays green.
