# Implementation Plan: Desk form load and sign-out on a clinic's address

**Spec**: [spec.md](spec.md)

## Changes (both need a person's security review: permissions and tenancy)

1. `scope.has_permission`: a doc that isn't a `BaseDocument` goes to `_probe_allowed(probe, ptype,
   clinic)` before the company check. It allows only read, select and report; a `direct` reference
   must belong to the clinic (`company_of`); a non-`direct` reference is allowed, since the rows are
   still filtered by company (`query_conditions`); no reference, no.
2. `tenancy.check_login`: returns early for Guest. Signing in as Guest gives nothing (Guest is
   refused everywhere a clinic or platform check applies), and `LoginManager.logout` always does it.

## Not changed

Other `has_permission["*"]` hooks (suspension, user links, support access) already handle the probe
(the end-to-end test runs all of them).
