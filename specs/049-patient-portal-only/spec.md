# Patients are portal-only

- Wave / app: Wave 6, first part (test launch v0.1) / `clinic_network`; task 20 of `task-queue.md`
- Spec sections: 3.2 (portal users are linked to a Patient of their clinic), 4.4 ("portal users ...
  see only portal-safe DocTypes through dedicated endpoints"), 9 (portal users get no generic access),
  7 (session security). Was the Later item "Invited patients get desk access" (found fixing #47).
- Depends on: specs/027-user-enumeration (Patient "Invite as User"), merged.
- Decided by a person 2026-12-06: patients get no desk access, only the client side.

## The problem (Frappe v16.61.0, ERPNext v16, Marley v16.9.0)

Marley's Healthcare domain lists Patient in `restricted_roles`, and `Domain.setup_roles` creates
the role with Role's default, `desk_access` 1. Frappe sets a User's type from its roles
(`User.set_system_user`: System User if any role has desk access), so every login made by Patient
"Invite as User", or given the Patient role, is a System User with a desk login. Upstream behaves the
same. ERPNext turns desk access off for its own portal roles (`erpnext/setup/install.py:update_roles`,
Customer and Supplier); Marley doesn't for Patient.

## The change

- `clinic_network/patient_portal.py`, `make_patient_role_portal_only()`:
  - sets the Patient role's `desk_access` to 0, as ERPNext does for Customer and Supplier;
  - re-types each System User holding the Patient role the way Frappe decides it (`set_system_user`,
    in memory only): a login whose roles all lack desk access (only portal roles: Patient, Customer,
    Supplier, ...) becomes a Website User. Only the type is written, not the whole User (review of
    #82, L2: a save runs every User hook as Administrator), and the login is signed out everywhere,
    as Frappe's `User.on_update` does when the type changes;
  - leaves alone a login that also holds a desk role (staff who are also someone's patient); one
    Error Log ("Patient role: staff kept as System Users") says how many and how to list them,
    naming nobody (review L4), so a person decides; Administrator is never counted (enabling
    Marley's domain gives it every restricted role);
  - refuses to turn desk access back on for the Patient role, and gives a re-created Patient role
    none (Role `validate`, review L1);
  - leaves users of a custom (non-standard) User Type alone: their type isn't set from roles.
- Runs from `after_install` (hooks part `patient_portal`; installing an app marks its patches as
  applied without running them) and from patch `v2_0.patient_role_portal_only` for existing sites.
- No change to `clinic_network.api`, permissions or tenancy rules: a Website User still signs in
  only through the checks it has today (`tenancy.check_login`, spec 3.2).

## Acceptance criteria

- [x] The Patient role has `desk_access` 0 on a new site (`after_install`) and after the patch.
- [x] A new login with the Patient role (directly, or by Patient "Invite as User") is a Website User.
- [x] The patch makes existing System-User logins whose roles are all portal roles Website Users,
      enabled or not, keeping their roles.
- [x] Staff who also hold the Patient role stay System Users with their roles, and are counted in one
      Error Log that names nobody; portal-only logins and Administrator are not counted.
- [x] Moved logins are signed out; staff are not. Nothing but the type changes on a moved login.
- [x] Desk access can't be turned back on for the Patient role; a re-created role gets none.
- [x] Running it again changes nothing.
- [x] `tests/test_user_enumeration.py` and specs/027 expect "Website User".

Tests: `clinic_network/tests/test_patient_portal_only.py`,
`clinic_network/tests/test_user_enumeration.py::TestPatientInvite`.

## May touch

- `clinic_network/patient_portal.py`, `clinic_network/hooks_parts/patient_portal.py`,
  `clinic_network/patches/v2_0/patient_role_portal_only.py`, `clinic_network/patches.txt` (one line)
- `clinic_network/tests/test_patient_portal_only.py`, `clinic_network/tests/test_user_enumeration.py`
- `specs/049-patient-portal-only/`, `specs/027-user-enumeration/spec.md`

## Must not touch

- `hooks.py` (use `hooks_parts/patient_portal.py`), other features' parts, upstream apps,
  `clinic_network.api`.

## When done

- Remove this task's dev bench: `docker compose -p lumen-049 down -v`. Keep the shared images and
  other tasks' stacks.
