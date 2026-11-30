# Feature Specification: Clinic staff invites (Wave 2, batch B4)

**Feature Branch**: `011-staff-invites`

**Created**: 2026-11-29

**Status**: Draft

**Input**: task card B4 in `wave2/task-cards.md` ("Clinic staff invites", a gap found in the A1
review: provisioning creates the first clinic admin, and nothing lets that admin add colleagues
without rights on the User DocType).

Source spec sections: 3.1 (clinics, providers), 3.2 (`on_session_creation`: staff hold a Company
User Permission for that clinic; "a provider who works at two clinics has two users"), 3.4 layer 1
(Company User Permissions for every staff user), 4.2 (roles: front desk, billers and
non-mental-health providers keep Marley's and ERPNext's standard roles; platform roles hold no
clinic data access), 7 (Platform and support access, audit), ADR-002 §3 and §4 (access classes;
clinic members never hold System Manager; clinic administration gets its own role).

Builds on: Wave 1 (`specs/001-clinic-isolation-core`), the lifecycle contract
(`specs/002-clinic-account-lifecycle/contracts/lifecycle.md`, `lifecycle.can(company, "write")`)
and provisioning's activation link (`specs/003-provisioning/contracts/provisioning.md`,
"Activation"). Contract of this feature: [contracts/staff.md](contracts/staff.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic admin invites a colleague, who joins that clinic only (Priority: P1)

The clinic admin, signed in on their clinic's address, enters a colleague's name, email and
roles. The colleague receives a single-use link on the clinic's platform subdomain, sets a
password there and works in that clinic, and only there.

**Why this priority**: without it every clinic is a one-person clinic, or a platform operator
has to create users by hand (with System Manager rights over every clinic).

**Independent Test**: real requests with `Host` headers: the admin invites through the endpoint
on the clinic's host, the invitee opens the emailed link, sets a password, signs in on the clinic,
and is refused on another clinic's host and on the platform host.

**Acceptance Scenarios**:

1. **Given** a clinic admin on their clinic's host, **When** they invite a new email with roles
   from the allowlist, **Then** a pending invite of their clinic is recorded, an activation link on
   the clinic's platform subdomain is emailed, and no user exists yet.
2. **Given** the link, **When** the invitee uses it on the clinic's platform subdomain, **Then** the token is
   burned, a user is created with exactly the invited roles and exactly one Company User
   Permission (the clinic), and the invitee lands on Frappe's set-password page; setting the
   password signs them in on that clinic.
3. **Given** the new member, **When** they sign in on another clinic's host or the platform host,
   **Then** they are refused (Wave 1 rule, unchanged).
4. **Given** a used, expired, revoked or superseded link, one used on any other host (another clinic's, the platform's, or the clinic's own domain), one whose
   email got an account meanwhile, or one of a clinic that can't `write` any more, **When** it is
   used, **Then** it is refused with provisioning's one answer ("This link is invalid or has
   expired.") and nothing changes.
5. **Given** a pending invite, **When** the admin invites the same email again, **Then** the
   pending invite gets the new roles and a new link; the old link stops working.
6. **Given** a pending invite, **When** the admin revokes it, **Then** its link stops working.

---

### User Story 2 - An invite can't grant platform power or reveal other accounts (Priority: P1)

**Why this priority**: the endpoint creates users and gives roles on a site shared by every
clinic; System Manager or rights on User there would control every clinic (ADR-002 §4), and an
endpoint that answers differently per email would let any clinic admin probe who has an account
anywhere on the platform (the leak specs/012 closed for Link-to-User fields).

**Independent Test**: invite with each forbidden role and each kind of existing account; call
the endpoints as a non-admin, another clinic's admin, a platform user and a guest.

**Acceptance Scenarios**:

1. **Given** a role outside the allowlist, System Manager, a platform role, an automatic role, or
   an allowlisted role that a DocPerm or Custom DocPerm gives any right on User (or on the other
   account and permission DocTypes), **When** an admin invites with it or gives it to staff,
   **Then** it is refused and nothing is recorded. A role a clinical app adds through the
   `clinic_staff_roles` hook is subject to the same checks.
2. **Given** an email that already has an account (another clinic's staff, a portal patient of any
   clinic, a platform user, Administrator's address, or this clinic's own staff), **When** an admin
   invites it, **Then** the response is identical to a new email's and a pending invite is listed
   the same way, but no link is sent: the address receives one generic notice instead, and no
   membership is created or changed.
3. **Given** staff without the Clinic Admin role, an admin of another clinic, a platform user or a
   guest, **When** they call the staff endpoints on a clinic's host, **Then** they are refused; an
   admin never sees or changes another clinic's staff or invites ("not found").
4. **Given** more invites than the per-clinic hourly limit, or invite emails to one address beyond
   the daily cap, **When** more are sent, **Then** the endpoint answers 429 (clinic) or sends
   nothing more (address) with the same response.
5. **Given** an email on a clinic domain that stopped verifying or was withdrawn (specs/003: it may
   have changed hands), **When** an admin invites it or sends the invite again, **Then** nothing
   is sent to it (no link, no notice) and no token is kept, and the response, the listed invite
   and the audit row are the same as for any other address.

---

### User Story 3 - Deactivating staff removes access at once, and every change is audited (Priority: P1)

**Why this priority**: a person who leaves must lose access to patient records immediately, and
the clinic must be able to show who gave whom access and when.

**Independent Test**: a staff member signed in with a session cookie and an API key; the admin
deactivates them; the next request with either credential is refused. Each invite, acceptance,
role change, revocation and deactivation has a Clinic Audit Log row of the clinic.

**Acceptance Scenarios**:

1. **Given** an active staff member with open sessions and an API key, **When** an admin
   deactivates them, **Then** their sessions end, their next request with the cookie or the key is
   refused, and they can't sign in again.
2. **Given** the clinic's last active Clinic Admin, **When** an admin deactivates them or removes
   their Clinic Admin role, **Then** it is refused. An admin can't deactivate themselves.
3. **Given** a staff member, **When** an admin changes their roles, **Then** only allowlisted roles
   change; roles outside the allowlist they already hold (given by a clinical app) are kept.
4. **Given** any invite, acceptance, role change, revocation or deactivation, **When** it commits,
   **Then** one Clinic Audit Log row (action `staff`) of that clinic records who did it, on whom
   and what changed; a change that rolls back leaves no row.

---

### User Story 4 - The lifecycle decides what a clinic may change (Priority: P2)

**Acceptance Scenarios**:

1. **Given** a clinic for which `lifecycle.can(company, "write")` is False (Suspended),
   **When** its admin invites, resends or changes roles, or an invitee accepts, **Then** it is
   refused.
2. **Given** a Suspended clinic, **When** its admin deactivates staff or revokes an invite,
   **Then** it works: removing access is never blocked.

### Edge Cases

- A clinic without a platform subdomain (set up by hand): invites are refused; the link is never
  sent on a clinic's own domain (whoever controls its DNS would receive the token).
- An email with upper case or spaces: normalised to lower case; malformed emails are refused
  with a field error.
- Two clinics invite the same new email: the first link used creates the account; the other is
  then refused ("invalid or expired"): one membership per user.
- Expired and revoked invites are deleted 30 days later (data minimisation); accepted ones stay
  as the record of who invited whom.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Whitelisted endpoints in `clinic_network.staff` take the clinic from
  `api.current_clinic()`, never from an argument, and require the `Clinic Admin` role and
  membership of exactly that clinic.
- **FR-002**: Assignable roles are a fixed allowlist (`staff.ASSIGNABLE_ROLES`) plus roles named
  by the `clinic_staff_roles` hook; a role is assignable only if it exists, isn't automatic,
  superuser, platform or Flow, and no DocPerm or Custom DocPerm gives it a right on
  `staff.PROTECTED_DOCTYPES` (User, User Permission, Role, ...). Checked at every invite, role
  change and acceptance.
- **FR-003**: Nothing is created for an invite until it is accepted. The invite answers the same
  for every email; an email with an account anywhere gets a notice and no link.
- **FR-004**: The activation link is provisioning's: same page (`/clinic-activate`), endpoint
  (`clinic_network.provisioning.activate`), token format (256 bits, SHA-256 stored), validity
  (`activation_days`), rate limit and refusal text. It is sent on the clinic's platform subdomain
  only.
- **FR-005**: Acceptance creates the user with the invited roles, one Company User Permission
  (all DocTypes, default) and the default Company, then hands over to Frappe's set-password page.
- **FR-006**: Deactivation disables the user, ends all their sessions and clears their reset key;
  every authenticated request and every queued background job of a disabled clinic member is
  refused (`auth_hooks`, `before_job`), whatever the credential.
- **FR-007**: A clinic keeps at least one active Clinic Admin (checked under a lock on its Clinic
  Account row). An invite works only while its sender is an active Clinic Admin of the clinic;
  deactivating a member or removing their Clinic Admin revokes the invites they sent.
- **FR-008**: Invite, resend, accept, role change, revocation and deactivation each write one
  Clinic Audit Log row (action `staff`) in the same transaction as the change.
- **FR-009**: Invite, resend, role change and acceptance require `lifecycle.can(company, "write")`;
  deactivation and revocation don't.
- **FR-010**: Rate limits: 20 invites per clinic per hour; 3 invite emails per address per day.

### Key Entities

- **Clinic Staff Invite** (new, `direct`): one invitation of one email to one clinic, its roles,
  status and hashed token.
- Uses: User, Has Role, User Permission, Clinic Account, Clinic Domain, Clinic Audit Log.

## Success Criteria *(mandatory)*

- **SC-001**: The end-to-end test invites, accepts, sets the password and signs in on the clinic's
  host, refused elsewhere, with no step outside the API.
- **SC-002**: Every refusal case of US2 and US3 has a test that fails without its guard.
- **SC-003**: After deactivation, the member's cookie and API key are refused on the next request.
- **SC-004**: The full app suite, ruff, import-linter and Semgrep pass.

## Assumptions

- **Deviation from the card's wording, on purpose:** the card says an email that already belongs to
  an account is "refused with one generic message". Here such an invite gets exactly the same
  answer as a new email, and the address receives a generic notice instead of a link; no membership
  is created. A visible refusal, even a generic one, would tell any clinic admin which addresses
  have an account somewhere on the platform (plan, decision 1; PR "Decisions for you" 1).
- The clinic's primary contact (Clinic Account) holds its billing; these endpoints never demote or
  deactivate it, and it is told of every change of the clinic's administrators.

- "Clinic staff" means a user with a Company User Permission for the clinic. Portal patients are
  linked through `Patient.user_id` and are never staff.
- A deactivated member keeps their User Permission: the account stays the clinic's former staff
  and can't join another clinic (spec 3.2: one account per clinic). Reactivation is out of scope.
- Desk UI is out of scope: the whitelisted methods are the interface, as for domains (A1).

## Out of scope

- Reactivating a deactivated member; transferring a member to another clinic (they get a new
  account there).
- Granting the clinical app's roles automatically (that app does it from the practitioner record).
- Linking an invited user to a Healthcare Practitioner (a clinic admin does it on the practitioner,
  where provisioning's `user_id` guard applies).
