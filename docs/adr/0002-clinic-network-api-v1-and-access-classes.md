# ADR-002: `clinic_network.api` v1, access classes and generic isolation

- **Status**: Proposed (Wave 1, `001-clinic-isolation-core`); accept or amend in PR review
- **Date**: 2026-11-28
- **Context documents**: [spec](../spec.md) sections 3 and 10; ADR-001 (spec section 13);
  [feature spec](../../specs/001-clinic-isolation-core/spec.md),
  [research](../../specs/001-clinic-isolation-core/research.md)

## Context

ADR-001 put every clinic in one site as one Company and made `clinic_network` responsible for
isolation. Wave 1 had to turn that into mechanisms that hold on Frappe v16.61.0, ERPNext v16.61.0
and Marley v16.9.0, and publish the interface clinical apps build on.

## Decisions

1. **Public interface v1** is exactly the functions in
   [contracts/api.md](../../specs/001-clinic-isolation-core/contracts/api.md): `current_clinic`,
   `assert_same_clinic`, `encrypt`, `decrypt`, `log_access`, `registered_modules`, `cross_clinic`,
   `same_clinic_query`, `same_clinic_has_permission`, `ClinicDecryptionError`. Removing or changing
   any of them is a major version.
2. **A clinic is a Company with a Clinic Account.** Isolation rules act on clinic records and on
   sites that host clinics; elsewhere upstream behaviour is unchanged (Marley's suite: 706 tests
   with and without clinic_network).
3. **Access classes** decide filtering: `Administrator` and non-member superusers see everything;
   a clinic member (exactly one Company User Permission, or a portal client of one clinic's
   Patient) sees only their clinic; a Platform role without superuser roles sees platform data and
   no clinic data; every other user on a clinic site (guests, members of several clinics, users
   with no clinic) sees neither: fail closed.
4. **Clinic members never hold `System Manager`.** On a shared site that role controls code (Server
   Scripts), permissions and settings for every clinic. Clinic administration gets its own role in
   Wave 2.
5. **Generic enforcement** through one wildcard `permission_query_conditions` and `has_permission`
   driven by the scope registry, plus wildcard `doc_events` that stamp `company`, keep links and
   shares inside one clinic and make the stamp immutable. Unclassified DocTypes are closed to
   clinic members.
6. **Raw-SQL escape hatches upstream are closed at their choke points**: a `Report` mixin hides
   unverified Query/Script reports from clinic members (`clinic_safe_reports` opts a report back
   in); unsafe upstream search queries are replaced wherever they're reachable (standard query,
   named in a search request, called directly); the per-request auth hook refuses API calls whose
   arguments, including `company` and `filters`, name another clinic's record. Marley's
   `get_leave_from` (SQL injection) is replaced; the fix should go upstream.
7. **Global (shared reference) data is read-only for clinic members**, as the source spec says
   ("write for platform admins").

## Consequences

- Clinics can't create shared masters (Items, Lab Test Templates, Medical Departments, Appointment
  Types); the platform curates them. Revisit per DocType if clinics need their own.
- Upstream Query/Script reports are unavailable to clinic staff until each is verified and listed
  in `clinic_safe_reports` with an isolation test.
- Settings singles (for example Healthcare Settings) are shared by every clinic.
- The argument guard covers the common parameter names, not every possible one; endpoints that
  take a record under another name still rely on their own permission checks. Upstream endpoints
  are reviewed as clinics adopt them.
