# Feature Specification: Provisioning and subdomains (Wave 2, batch A1)

**Feature Branch**: `003-provisioning`

**Created**: 2026-11-28

**Status**: Draft

**Input**: task card A1 in `wave2/task-cards.md` ("Provisioning and subdomains").

Source spec sections: 3.1 (Clinic Account, Clinic Domain, providers, locations, `is_virtual`),
3.5 (Signup and provisioning), 5.1 (Clinic Account, Clinic Domain, Healthcare Service Unit
`is_virtual`), 12 Phase 2 ("A new clinic signs up and works on its platform subdomain with no
manual steps; adding its own domain needs only the clinic's DNS change").

Builds on: Wave 1 (`specs/001-clinic-isolation-core`) and the lifecycle contract
(`specs/002-clinic-account-lifecycle/contracts/lifecycle.md`). Contract of this feature:
[contracts/provisioning.md](contracts/provisioning.md).

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic signs up and works on its platform subdomain with no manual step (Priority: P1)

A person who runs a clinic opens the platform's signup page, enters the clinic's name, the
address it wants (`<slug>.<platform domain>`), their name and email, and optionally the
clinic's street address. They confirm their email address through a link. A background job then
creates the clinic: Company, Clinic Account (Trial), primary domain, first location, first
practitioner, clinic admin user and data key. They receive a link on their clinic's address to
set a password, and use the clinic there.

**Why this priority**: self-service provisioning is what makes $25 per clinic per month viable
(spec 14, "keep provisioning and support self-service").

**Independent Test**: real HTTP requests with `Host` headers: sign up on the platform host,
confirm, run the job, set the password through the emailed link on `<slug>.<platform domain>`,
sign in there, and read the clinic's own practitioner but not another clinic's.

**Acceptance Scenarios**:

1. **Given** the signup page on the platform host, **When** a guest submits valid details,
   **Then** a pending signup is recorded, a confirmation link is emailed, and no Company, Clinic
   Account, domain or user exists yet.
2. **Given** a pending signup, **When** its link is confirmed, **Then** the slug and Company name
   are claimed and the provisioning job is queued once.
3. **Given** a confirmed signup, **When** the job runs, **Then** it creates, in this order, the
   Company, the Clinic Account through the lifecycle (Trial, source `Signup`, reason naming the
   signup), the primary Clinic Domain `<slug>.<platform domain>` (verified, TLS Active: the
   wildcard covers it), the first location (a Healthcare Service Unit group with its Address, or
   a Virtual one with `is_virtual` when no address was given), the first practitioner, and the
   clinic admin user with clinic roles and a Company User Permission. No user of the clinic
   exists before its Clinic Account.
4. **Given** the provisioned clinic, **When** its data key is used, **Then** values encrypt and
   decrypt for it and fail for another clinic.
5. **Given** the admin's activation link, **When** it is used on the clinic's address (even days
   after the email), **Then** it is burned and the admin lands on the set-password page; setting
   the password signs them in there. They can't sign in on the platform host or another clinic's
   address. The link is refused, with one answer, once used or expired, on another host, for a
   disabled or former staff user, or once a password is set.
6. **Given** the new admin, **When** they list practitioners, **Then** they see their clinic's
   only; they never hold System Manager.

---

### User Story 2 - The public signup surface can't be abused (Priority: P1)

Signup is the one place where an unauthenticated stranger causes records and emails to be
created. It must not reveal who has an account, must not let anyone take over an existing
Company, slug or domain, and must not be usable to flood a mailbox or the database.

**Why this priority**: the signup endpoint is reachable by anyone on the internet.

**Independent Test**: call signup and confirmation as Guest with existing emails, reserved and
taken slugs, existing Company names, wrong and expired tokens, and over the rate limit.

**Acceptance Scenarios**:

1. **Given** an email that already belongs to a user, **When** someone signs up with it,
   **Then** the response is identical to a new email's, no signup is recorded, and the address
   receives a notice (not a confirmation link).
2. **Given** a reserved slug (`www`, `admin`, `api`, ...), a malformed one, or one already used
   by a clinic or claimed by a confirmed signup, **When** someone signs up with it, **Then** it is
   refused as "not available".
3. **Given** a clinic name equal to an existing Company (a clinic's or the platform's own),
   **When** the signup is provisioned, **Then** a new Company with a distinct name is created and
   the existing Company is untouched (never adopted).
4. **Given** more than the allowed signups from one IP, or emails to one address in a day,
   **When** more arrive, **Then** the endpoint answers 429 (IP), or sends nothing more (address)
   with the same response.
5. **Given** a wrong, reused or expired token, **When** it is confirmed, **Then** the same
   "invalid or expired" error is returned and nothing is queued.
6. **Given** two signups for the same slug, **When** both are confirmed, **Then** only the first
   claims it; the second is refused.
7. **Given** a clinic's host, **When** a guest opens the signup page or calls the endpoint there,
   **Then** it is refused: signup exists only on the platform host.

---

### User Story 3 - A failed provisioning leaves no half-clinic and is reported (Priority: P1)

**Why this priority**: a half-made clinic could be billed (billing listens to the Signup
event), reached on its address or leave a user without a clinic.

**Independent Test**: make one step of the job fail; check that nothing it created survives, the
signup is Failed, an Error Log names it, and each Platform Admin gets a notification; retry and
check it completes. Run the job twice and check nothing is duplicated.

**Acceptance Scenarios**:

1. **Given** a job whose step fails, **When** it ends, **Then** its Company, Clinic Account (and
   lifecycle event, and anything a Signup listener did), domain, location, practitioner, user and
   emails are rolled back; the signup is Failed with the error; Platform Admins are notified.
2. **Given** a Failed signup, **When** a Platform Admin retries it, **Then** the job runs again
   from the start and completes.
3. **Given** a Provisioned signup, **When** the job runs again (duplicate queue entry, retry),
   **Then** nothing changes.
4. **Given** a worker that dies mid-job, **When** the job is queued again, **Then** it starts
   from a clean state (the database rolled the attempt back) and completes.

---

### User Story 4 - A clinic adds its own domain with only a DNS change (Priority: P2)

A clinic admin adds `www.their-clinic.example`, gets a TXT record to publish, and the platform
verifies it, requests a certificate through the TLS adapter and, once TLS is active, makes it
the clinic's primary domain.

**Independent Test**: add a domain as a clinic admin, check it with a fake DNS resolver that has
no record, another clinic's token, and the right token; a fake TLS issuer.

**Acceptance Scenarios**:

1. **Given** a clinic admin on their clinic, **When** they add a domain, **Then** an unverified
   Clinic Domain of their clinic is created and they get the TXT name and value to publish.
2. **Given** an unverified domain, **When** its TXT record is missing or holds another clinic's
   token, **Then** it stays unverified and doesn't resolve to the clinic.
3. **Given** the right TXT record, **When** it is checked (by the admin or the hourly job),
   **Then** `dns_verified` is set, the host resolves to the clinic, and a certificate is requested
   after commit; when the issuer reports Active, `tls_status` is Active and the domain becomes
   primary.
4. **Given** a domain another clinic has verified, a platform subdomain, the platform domain
   itself, an IP address or a malformed host, **When** a clinic admin adds it, **Then** it is
   refused. A domain another clinic only claimed (pending) can still be claimed: the first clinic
   to verify it gets it (changed after the security review: a pending claim used to block others).
5. **Given** clinic staff without the Clinic Admin role, another clinic's admin, a platform user
   or a guest, **When** they add, list, check or remove a clinic's domains, **Then** they are
   refused or see only their own clinic's.
6. **Given** an unverified claim older than the claim window (7 days), **When** the hourly job
   runs, **Then** it is removed; a clinic holds at most 5 pending claims.
7. **Given** a verified custom domain whose TXT record is gone, **When** 3 daily re-checks over at
   least 72 hours fail, **Then** the domain is withdrawn, the platform subdomain is primary again
   and the clinic's admins are told.

### Edge Cases

- Platform domain not configured or signup switched off: signup is refused with a neutral message.
- A Clinic Domain whose company is changed after insert: refused.
- A reserved label under the platform domain (`www.<platform domain>`) as a Clinic Domain:
  refused for everyone, Platform Admin included.
- The platform domain itself as a Clinic Domain: refused (it would turn the platform host into a
  clinic).
- Unconfirmed signups expire after `verification_hours`; expired and unconfirmed signups are
  deleted after 30 days (data minimisation).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: A guest signup page and endpoint exist on the platform host only; clinic hosts
  refuse them.
- **FR-002**: Signup is off by default and open only for listed countries. It is rate-limited per
  IP, IPv6 per /64 (endpoint: 5 per hour; confirmation: 10 per hour), per email address (3 emails
  per day) and platform-wide (10 new clinics per hour, 50 per day; beyond that, signups are held for
  a Platform Admin), has a challenge hook point, and answers identically whatever the email's state.
- **FR-003**: Confirmation is by a single-use random token (only its SHA-256 is stored) that
  expires after `verification_hours` (default 24).
- **FR-004**: Slugs: 3–40 characters, `a-z`, `0-9` and inner hyphens, no `xn--` or `--`, not
  reserved (built-in list plus settings), unique across clinic domains and claimed signups.
- **FR-005**: The job creates Company, Clinic Account (through the lifecycle, Trial, source
  `Signup`, `flags.lifecycle_reason`), primary verified platform subdomain, first location (HSU
  group with Address, or Virtual), first practitioner, clinic admin user (roles `Clinic Admin`,
  `Healthcare Administrator`; never System Manager) with a Company User Permission and default
  Company, and emails a single-use activation link on the clinic's address (valid `activation_days`,
  default 7; only its hash is stored) that hands over to Frappe's set-password page. The data key is
  created by the Clinic Account itself (`crypto.new_wrapped_key`).
- **FR-006**: The Clinic Account is inserted before any user of the clinic exists.
- **FR-007**: The job is one transaction, and any commit during it (upstream DDL) aborts it: on
  failure everything is rolled back, the signup is Failed, an Error Log is written and Platform
  Admins are notified. Rerunning is safe; lost jobs are queued again hourly.
- **FR-008**: Provisioning knows nothing about billing.
- **FR-009**: Clinic admins add, list, check and remove their own clinic's custom domains through
  whitelisted methods that take the clinic from `api.current_clinic()`, never from an argument.
- **FR-010**: Custom domains are verified by a TXT record `_clinic-verify.<domain>` holding a
  token derived from the master key, the clinic and the domain (nothing stored, differs per
  clinic).
- **FR-011**: TLS for custom domains goes through the `clinic_tls_issuer` hook (an adapter); the
  default issuer asks a person to run the bench commands (spec 3.1) and leaves TLS Pending.
- **FR-012**: A domain can't be held by two clinics, can't change clinic, and unverified claims
  expire.

### Key Entities

- **Clinic Signup** (new, platform): one signup request and its provisioning state.
- **Clinic Provisioning Settings** (new single, platform): platform domain, URL scheme, signup
  switch, open countries, confirmation hours, extra reserved slugs, brand names, default country,
  domain claim days, new-clinic caps.
- **Clinic Domain Claim** (new, platform): a clinic's pending or verified claim on its own domain.
- **Healthcare Service Unit.is_virtual** (new Custom Field): a Virtual location.
- **Clinic Admin** (new role): clinic administration without System Manager (ADR-002 §4).
- Uses: Clinic Account, Clinic Domain, Company, User, User Permission, Healthcare Practitioner,
  Healthcare Service Unit, Address.

## Success Criteria *(mandatory)*

- **SC-001**: The end-to-end test signs up, confirms, provisions, sets the password and signs in
  on the new subdomain with no step outside the API (spec 12 Phase 2).
- **SC-002**: Every abuse case of User Story 2 has a test that fails without the guard.
- **SC-003**: A forced failure leaves zero rows of the clinic (Company, Clinic Account, event,
  domain, user, practitioner).
- **SC-004**: The full app suite, ruff, import-linter and Semgrep pass.

## Out of scope

- Billing (A2 listens to the `Signup` lifecycle event), suspension enforcement (A3).
- Redirecting the platform subdomain to a verified custom domain (spec 3.1): a request-path
  change; listed for a person in the PR.
- Desk UI for custom domains (the whitelisted methods are the interface for now).
- Blocking the deactivation of a clinic's last practitioner (spec 3.1).
