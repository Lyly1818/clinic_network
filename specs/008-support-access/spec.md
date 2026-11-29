# Feature Specification: Support Access Grants

**Feature Branch**: `008-support-access`

**Created**: 2026-11-29

**Status**: Draft

**Input**: Wave 2 task card B3 (`wave2/task-cards.md`): "Platform staff hold no clinic access by
default. A Support Access Grant (company, platform_user, approved_by = a clinic admin of that
company, expires_on, reason) lets that user act on that clinic's address until expiry; requested
by the platform, approved by the clinic. Every request under a grant is logged in Clinic Audit Log
(the clinic can see it); expiry and revocation take effect immediately (no cached session
survives). A grant never gives System Manager or crypto key access, and never covers two clinics
at once."

Source spec sections:

- **3.5** (Platform admin area, "Support access"): "Platform staff hold no clinic User Permission;
  temporary, clinic-approved, logged grants only."
- **5.1** (Owned by `clinic_network`): "Support Access Grant | platform | company, platform\_user,
  approved\_by, expires\_on, reason".
- **7** (Security and compliance, "Platform and support access"): "No standing clinic access;
  approved, time-limited, logged grants." Also 7's risk row "Platform or support staff reach
  clinic data: no standing access; approved, time-limited, logged grants" (section 14).
- **3.2** (resolver: "platform roles sign in only on the platform domain") is the rule this
  feature makes one narrow exception to.

Contract: [contracts/support-access.md](contracts/support-access.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic lets a named platform person in, for a limited time (Priority: P1)

A clinic asks the platform for help with a problem only visible in its own data. A Platform Admin
requests access for one named support person (a dedicated support account), with a reason and an
end time. The clinic's admin sees the request and approves it. Until the end time, that person can
sign in on the clinic's platform subdomain (`<slug>.<platform domain>`, never the clinic's own
domain) and read there as if they were clinic staff with their own roles, limited to that clinic's
records. A grant is read-only: no create, change or delete, no print, export or email.

**Why this priority**: it is the only lawful way for platform staff to see clinic data (spec 7);
without it, support means asking clinics to share screens or passwords.

**Independent Test**: real requests with `Host` headers (Wave 1's end-to-end client): the support
user is refused on the clinic's address before approval, allowed after, and refused again after
expiry or revocation, with the same session cookie.

**Acceptance Scenarios**:

1. **Given** no grant, **When** a platform user signs in on a clinic's address or uses a platform
   session or API key there, **Then** it is refused (Wave 1 behaviour, unchanged).
2. **Given** a pending (requested, not approved) grant, **When** the same is tried, **Then** it is
   refused.
3. **Given** a grant approved by a Clinic Admin of that clinic and not yet expired, **When** the
   support user signs in on that clinic's platform subdomain, **Then** it succeeds, and lists, forms and API
   reads return that clinic's records only.
4. **Given** an approved grant, **When** its end time passes, **Then** the very next request with
   the same session cookie or API key is refused.
5. **Given** an approved grant, **When** the clinic admin (or the platform) revokes it, **Then**
   the very next request is refused.
6. **Given** an approved grant for Clinic A, **When** the support user goes to Clinic B's address,
   **Then** it is refused, and no request on Clinic A's address returns Clinic B's records.
7. **Given** an approved grant, **When** the support user works on the platform's address,
   **Then** it is refused: a support account has no platform access.
8. **Given** an approved grant, **When** the support user signs in, or uses a session, API key or
   password-reset key, on the clinic's own domain, **Then** it is refused: whoever controls that
   domain's DNS could serve it themselves and collect the support person's credentials.
9. **Given** an approved grant, **When** the support user creates, changes or deletes a record
   (through any route, including one that skips permission checks), prints, exports or emails,
   **Then** it is refused and nothing is written; reads, including the desk's POST reads, work.

---

### User Story 2 - The clinic decides, and nobody can approve for it (Priority: P1)

Only an admin of the clinic, on one of the clinic's addresses, can approve a grant for that clinic.
Nobody else can make a grant look approved: not the platform, not the support person, not an admin
of another clinic, not an ordinary staff member.

**Why this priority**: an approval anyone can forge is no control at all (spec 3.5 "clinic-approved").

**Acceptance Scenarios**:

1. **Given** a pending grant for Clinic A, **When** a Clinic B admin calls approve on Clinic B's
   address, **Then** it is refused and the grant stays pending.
2. **Given** a pending grant, **When** a Clinic A staff member without Clinic Admin calls approve,
   **Then** it is refused.
3. **Given** a pending grant, **When** a Platform Admin (or the support user) saves it with
   `status = Approved` and `approved_by = <a Clinic A admin>` through REST, the form, or a new
   insert, **Then** it is refused or the values are ignored, and the grant gives no access.
4. **Given** a grant row changed directly in the database to Approved (bypassing every
   controller), **When** the support user uses it, **Then** it gives no access: the approval is
   signed with a key the database doesn't hold.
5. **Given** an approved grant whose approver later stops being a Clinic Admin of that clinic (or
   is disabled), **When** the support user uses it, **Then** it gives no access.
6. **Given** a grant revoked by the clinic, **When** the database row is set back to Approved,
   **Then** it gives no access: the revocation is in the clinic's sealed audit log.

---

### User Story 3 - The clinic sees everything done under a grant (Priority: P1)

Every request the support user makes on the clinic's address under a grant (including refused
ones, and the sign-in) is written to that clinic's Clinic Audit Log with the user, IP, time, the
grant, the request's method and path, the records it names and the patient it concerns. Each step
of the grant (requested, approved, ended) is written there too. The clinic's admin reads a grant's
activity with `grant_activity()`; its auditors read the rows like any other audit row.

**Acceptance Scenarios**:

1. **Given** an approved grant, **When** the support user signs in and makes requests, **Then** one
   Clinic Audit Log row per request (and one for the sign-in) is recorded for that clinic, naming
   the grant.
2. **Given** a request under a grant that fails or is rolled back, **When** the audit trail is
   read, **Then** the row is there (it is written outside the request's transaction).
3. **Given** Clinic A's audit rows for a grant, **When** Clinic B's auditor lists audit rows,
   **Then** none of A's rows appear (Wave 1 isolation).
4. **Given** a request that names a record (`getdoc?doctype=Patient&name=…`, `/api/resource/…`),
   **When** its row is read, **Then** it names the record and sets the patient; another clinic's
   record is shown as `(another clinic)`, without its name.
5. **Given** a grant of Clinic A, **When** Clinic A's admin calls `grant_activity`, **Then** they
   see its steps and requests; Clinic B's admin, A's other staff and the support user are refused.

---

### User Story 4 - A grant can never become more than one clinic's staff access (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a user holding Platform Admin, Platform Billing, Clinic Admin or System Manager, or
   not holding Platform Support, **When** a grant is requested for them, **Then** it is refused;
   **Given** a grant approved earlier, **When** its user is later given one of those roles,
   **Then** the grant gives no access. So under a grant, no platform method (lifecycle, domains,
   provisioning) and no clinic-admin method (billing portal, domains, grants) is available.
2. **Given** an approved grant, **When** the support user tries to read Clinic Account (the
   wrapped data key), Clinic Domain, Support Access Grant or any other platform record on the
   clinic's address, **Then** it is refused.
3. **Given** a user with a live (approved, unexpired) grant for Clinic A, **When** a grant for
   Clinic B is approved, **Then** it is refused; and if two live grants for different clinics
   exist anyway, **Then** neither gives access.
4. **Given** a clinic member (staff or portal client), **When** a grant is requested for them,
   **Then** it is refused: grants are for platform staff only.
5. **Given** a grant on a Suspended, Cancelled or Archived clinic, **When** the support user works
   there, **Then** the clinic's lifecycle limits apply to them exactly as to its staff.
6. **Given** an approved grant, **When** the support user asks to join a realtime room, **Then**
   it is refused: a record's room carries its comments and emails, and a socket keeps receiving
   them after the grant ends.

### Edge Cases

- A grant requested with an end time in the past, or further away than the maximum (72 hours):
  refused.
- A grant approved after its end time: refused.
- Background jobs the support user queues on the clinic's address run outside a request, where
  no grant applies: they see no clinic data (fail closed). Prepared reports therefore don't
  complete under a grant (contract, known limits).
- `has_permission(doc, user=<support user>)` called by someone else's request (an assignment, a
  realtime fan-out): the grant applies only to the support user's own requests, so they never look
  like clinic staff to other users' code.
- Sharing a clinic record with the support user: refused (Wave 1's share rule counts only real
  membership).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Without an active grant, platform users MUST keep exactly Wave 1's access (no clinic
  data; refused on clinic addresses), and a support account has none at all.
- **FR-002**: A grant MUST be requested only by a Platform Admin (or System Manager), for one
  support account, one clinic, a reason, and an end time at most 72 hours ahead; one pending
  request per clinic and person, 20 requests an hour per requester. The support account MUST be an
  enabled System User holding `Platform Support` and none of Platform Admin, Platform Billing,
  Clinic Admin, System Manager, and belong to no clinic.
- **FR-003**: A grant MUST be approved, denied or revoked only through `clinic_network.support_access`;
  any other save (form, REST, data import, new insert with approval fields) MUST be refused, and
  deletion MUST be refused (the grant is evidence).
- **FR-004**: Approval MUST come from a user who is a member of the grant's clinic (Company User
  Permission), holds Clinic Admin, is not the grant's platform user, and calls on the clinic's own
  address (`api.current_clinic()`, never an argument).
- **FR-005**: An approval MUST be signed (HMAC with a key derived from the master key, held outside
  the database); a grant whose signature doesn't verify gives no access.
- **FR-006**: A grant MUST give access only while, re-checked on every request with no cache that
  outlives the request: status Approved, approved_on ≤ now < expires_on, signature valid, approver
  still an enabled Clinic Admin member of that clinic, platform user still eligible (FR-002), the
  request on that clinic's platform subdomain, no end recorded (on the grant or in the clinic's
  audit log), the clinic able to sign in (lifecycle), and no live grant for another clinic.
- **FR-007**: Under a grant, the support user MUST have access class `clinic` for that clinic, for
  their own requests on that clinic's address only, so every Wave 1 isolation rule and every
  lifecycle (suspension) rule applies to them as to clinic staff. Their roles are their own; the
  grant adds none, and under a grant they only read (FR-014).
- **FR-008**: Every request (and sign-in) under a grant MUST write a Clinic Audit Log row for the
  clinic, outside the request's transaction, naming the records the request names
  (`tenancy.named_records`, never raw arguments) and the patient where it can be derived. Each
  step of the grant MUST write a row once it commits.
- **FR-009**: Revocation MUST be possible by the clinic's admin (clinic address), a Platform Admin
  (platform address) or the support user themself; it takes effect on the next request.
- **FR-010**: The clinic's admin MUST be able to list its clinic's grants (a field allow-list) and
  read each grant's activity (`grant_activity`), and nothing else of the DocType or the audit log.
- **FR-011**: Only `tenancy.access()` and `tenancy._refusal()` change in `tenancy.py`, each by one
  guarded call (security review by a person, card B3). `lifecycle.py`, `scope.py`, `audit.py`,
  `crypto.py` and `clinic_network.api` MUST NOT change.
- **FR-012**: A grant MUST apply only on the clinic's platform subdomain
  (`passwords.platform_subdomain`), for sign-in, requests and password-reset keys alike.
- **FR-013**: Under a grant, `frappe.realtime.*` methods MUST be refused (no realtime rooms).
- **FR-015**: A support account MUST hold only `Platform Support` and roles from an allow-list of
  clinic working roles (review, 2026-11-29). Its roles MUST be recorded on the grant at request,
  shown to the approving admin, signed, and re-checked on every request: a role gained since
  approval ends the grant.
- **FR-016**: When an Approved grant ends, the support account's sessions and API key MUST end too.
- **FR-014**: A grant MUST be read-only (decided by the user, 2026-11-29). Under a grant:
  - every request except signing in or out and ending the grant MUST run in a read-only database
    transaction, so no write lands, whatever route made it;
  - permission types other than read, select and report MUST be refused;
  - print and export MUST be refused (the print pages, and methods whose name says print, pdf,
    export or download), and email MUST be refused.

### Key Entities

- **Support Access Grant** (scope `platform`): company, platform_user, reason, expires_on, status
  (Pending, Approved, Denied, Revoked, Expired), requested_by, requested_on, approved_by,
  approved_on, ended_by, ended_on, signature.

## Success Criteria *(mandatory)*

- **SC-001**: The seven cases of the card (no grant, pending, approved, expired, revoked, wrong
  clinic, forged approval) pass as real HTTP requests with `Host` headers.
- **SC-002**: A revoked or expired grant's existing session cookie and API key are refused on the
  first request after the change.
- **SC-003**: Every request under a grant has its Clinic Audit Log row, readable by the clinic's
  Clinic Auditor and, per grant, by its Clinic Admin.
- **SC-004**: The full app suite, Wave 1 isolation suite and Marley regression stay green.

## Assumptions and spec gaps filled (listed in the PR under "Decisions for you")

- "Clinic admin" is the `Clinic Admin` role (as billing and provisioning use it) plus membership.
- The end time is proposed by the platform at request and approved as is; maximum 72 hours.
- The support user acts with their own Frappe roles, for reading only; the grant opens the clinic
  boundary only.
- Grants are read-only: no delete, print, email or export. **Decided by the user (2026-11-29).**
- Support users are dedicated accounts (`Platform Support`, no platform or Clinic Admin role), the
  review's R2. **Decided by the user (2026-11-29).**
- Grants work only on the platform subdomain (review R1). **Decided by the user (2026-11-29).**
- Audit rows use the existing `cross_clinic` action with `reference_doctype = Support Access Grant`
  (a new action value would edit `audit.py` and the Clinic Audit Log DocType, outside the card).
- No UI and no notification in this PR: endpoints only.
