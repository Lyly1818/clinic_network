# Implementation Plan: Clinic members hold no platform role (review M1)

**Branch**: `029-platform-role-members` | **Spec**: [spec.md](spec.md)

## Approach

Two layers, both in `tenancy.py`, the module that owns membership and access classes:

1. **Membership guards** (root cause): the guards that already refuse System Manager and Flow User
   to clinic members also refuse `PLATFORM_STAFF_ROLES` (Platform Admin, Platform Billing,
   Platform Support), in both directions (role given to a member; membership given to a role
   holder) and for portal logins.
2. **Action guard** (defence in depth): `only_platform(roles)` wraps `frappe.only_for` with an
   access-class check, so a role alone never opens a platform action to someone the permission
   hooks treat as a clinic's. All six `only_for` calls in the app move to it; a test fails if one
   of them goes back to bare `only_for`.

A Platform Admin can't hold a support grant (`support_access.eligible_support_user`) and is kept
off clinic hosts (`tenancy._refusal`), so platform actions are reached from the platform host only.

## Files

- `clinic_network/tenancy.py`: `SUPPORT_ROLE`, `PLATFORM_STAFF_ROLES`, `only_platform`, guards.
- `clinic_network/lifecycle.py`, `provisioning.py`, `domains.py`: `only_for` → `only_platform`.
- `clinic_network/support_access.py`: `SUPPORT_ROLE = tenancy.SUPPORT_ROLE`.
- `clinic_network/tests/test_platform_roles.py`: new.

No hooks, schema, fixtures or patches change.
