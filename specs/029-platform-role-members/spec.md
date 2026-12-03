# Feature Specification: Clinic members hold no platform role; platform actions need platform access

**Feature Branch**: `029-platform-role-members`

**Created**: 2026-12-01

**Status**: Draft

**Input**: Wave 2 automated isolation review (`reviews/wave2-isolation-review.md`, 2026-12-01),
finding **M1**: "A clinic member can also hold a platform role, and then cancel any other clinic."

Source spec sections: 3.2 (clinic resolver: platform roles sign in only on the platform domain;
staff hold their clinic's User Permission), 3.5 (platform admin area: platform roles only; support
access: platform staff hold no clinic User Permission), 3.6 (subscription lifecycle), 11
(isolation tests). ADR-002 (access classes: `clinic`, `platform`, `all`, `nobody`). No change to
`clinic_network.api`.

## Problem

`tenancy.validate_user_permission` and `validate_user_roles` refused a clinic member only the
superuser roles (System Manager) and Frappe Flow's role. A System Manager could give a member of
Clinic A `Platform Admin`. That member kept `access() == ("clinic", A)`, so every permission hook
treated them as Clinic A's, but `frappe.only_for(("Platform Admin", "System Manager"))` passed:
`lifecycle.change_status(company=B, status="Cancelled", ...)` cancelled Clinic B (its 90-day path
to purge starts). The same role check alone guarded `provisioning.retry`, `release_held`,
`resend_activation`, `release` and `domains.set_tls_status`.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A clinic member can't be given a platform role (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a member (staff or portal client) of Clinic A, **When** anyone (System Manager
   included) gives them Platform Admin, Platform Billing or Platform Support, **Then** the save is
   refused and the role isn't held.
2. **Given** a user holding one of those roles, **When** a Company User Permission for a clinic is
   created for them, **Then** it is refused.
3. **Given** a user holding one of those roles, **When** they are linked to a Patient as its portal
   login (`Patient.user_id`), **Then** it is refused.

### User Story 2 - Platform actions need platform access, not only the role (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a member of Clinic A holding Platform Admin anyway (a row written past the guards, or
   left from before them), **When** they call `lifecycle.change_status` for Clinic B, **Then** it is
   refused with `PermissionError` and Clinic B's status is unchanged.
2. **Given** the same member, **When** they call `provisioning.retry`, `release_held`,
   `resend_activation`, `release` or `domains.set_tls_status`, **Then** each is refused with
   `PermissionError` before it reads or changes anything.
3. **Given** a platform user (access class `platform`) or an unrestricted user (`all`), **When**
   they call these actions, **Then** behaviour is unchanged.

## Requirements *(mandatory)*

- **FR-001**: `tenancy.PLATFORM_STAFF_ROLES` = `PLATFORM_ROLES` + `Platform Support`. A clinic
  member never holds one: `validate_user_roles` (User validate), `validate_user_permission` (User
  Permission validate) and `validate_patient_portal_user` (Patient) refuse it.
- **FR-002**: `tenancy.only_platform(roles)`: `frappe.only_for(roles)` and access class `platform`
  or `all`, else `PermissionError`. Every whitelisted platform-only action uses it instead of
  `frappe.only_for` (today: `lifecycle.change_status`, `provisioning.retry`, `release_held`,
  `resend_activation`, `release`, `domains.set_tls_status`).
- **FR-003**: `support_access.SUPPORT_ROLE` is `tenancy.SUPPORT_ROLE` (one name for the role).

## Independent review of PR #49 (`reviews/pr49-platform-role-members-review-512c9d1.md`)

Approved; its Lows are fixed here:

- **L1.** A member holding a platform role anyway is stopped at the six actions only, not
  everywhere: platform alerts went to every Platform Admin role holder. `tenancy.platform_staff`
  keeps only recipients acting as platform staff (access class `platform` or `all`);
  `domains.notify_platform_admins` and the export failure alert use it. Other code that trusts the
  role alone (`staff._platform_or_superuser`) refuses rather than discloses.
- **L2.** A User rename-merge moves the old account's links without any validate hook. On a site
  that hosts clinics, a clinic member's account is never merged (User `before_rename`,
  `tenancy.refuse_member_merge`); deactivate it instead.
- **L3.** Semgrep rule `clinic-only-for-outside-tenancy`: `frappe.only_for` only inside
  `tenancy.only_platform`. `gdpr.notify_breach` uses `only_platform` instead of its deny-list.
- **L4.** `plan.md` no longer describes a Platform Admin under a support grant (it can't hold one).

## Out of scope

- A patch for members who already hold a platform role: none exist on any deployment yet (no clinic
  is live). The second layer (FR-002) stops them at the platform actions and L1's fix keeps
  platform alerts from them; nothing else does. See "Decisions" in the PR.
