# Implementation Plan: Provisioning and subdomains

**Branch**: `003-provisioning` | **Spec**: [spec.md](spec.md) | **Contract**: [contracts/provisioning.md](contracts/provisioning.md)

## Summary

A guest signup page on the platform host records a Clinic Signup and emails a confirmation
link. Confirming claims the slug and Company name and queues one background job that builds the
whole clinic in one transaction (Company → Clinic Account through the lifecycle → primary
subdomain → location → practitioner → admin user) and emails a set-password link on the clinic's
own address. Clinic admins add custom domains, verified by a TXT token derived from the master
key; certificates go through a TLS adapter hook.

## Technical context

Frappe/ERPNext v16.61.0, Marley v16.9.0, Python 3.14, MariaDB 11.8. New dependency: `dnspython`
(TXT lookups; imported only by the default DNS adapter).

## Constitution check

- I Upstream untouched: Custom Field `is_virtual` on Healthcare Service Unit (created on
  install/migrate, module "Clinic Network"); no upstream edit.
- II Isolated by default: new DocTypes are `platform` (declared in `hooks_parts/provisioning.py`);
  domain endpoints take the clinic from `api.current_clinic()`; another clinic's domain is "not
  found".
- III One public interface: `clinic_network.api` unchanged.
- IV Explicit spans: no raw SQL. `ignore_permissions` only where a guest or clinic admin acts on
  a platform record through a guarded endpoint (each with `# nosemgrep` and its reason, as
  `lifecycle.py` does). The job runs as Administrator instead of bypassing permissions.
- V Test first: `test_provisioning.py`, `test_domains.py` and the end-to-end test are written
  before the code.
- VI Least invasive: new DocTypes, a Custom Field, `doc_events`/hooks only. Clinic Domain gets
  validation in its controller (verification only, as the card allows).

## Design decisions

1. **All-or-nothing job, not step-wise resume.** Billing listens to the Signup event inside the
   same transaction; committing a partial clinic would bill it. One transaction (holding the
   signup row lock) means a crash or failure leaves nothing, and "resuming" is rerunning from
   the start. A full rollback (not a savepoint) is used on failure because Frappe keeps
   after-commit callbacks across a savepoint rollback, which would let a listener's queued job
   run for a clinic that doesn't exist.
2. **Claims at confirmation.** The slug (`claimed_slug`) and Company name (`company`) are unique
   columns of Clinic Signup, set at confirmation: two confirmations race on the unique index, not
   on a check-then-insert. Pending signups claim nothing, so throwaway emails can't squat slugs.
3. **Company name**: the clinic name; if a Company (or claim) already has it, `"<name> (<slug>)"`.
   The job refuses to run if that Company exists by then: never adopt a Company.
4. **No enumeration**: one response text for every email state; slug errors are about the slug
   (public anyway: the subdomain resolves). Tokens are random (`secrets.token_urlsafe(32)`),
   stored as SHA-256, single use.
5. **Domain tokens derived, not stored**: HMAC of clinic and domain under a key derived from the
   master key. Another clinic's token never verifies; nothing new to protect in the database.
6. **TLS adapter**: a `clinic_tls_issuer` hook; the default asks a person (bench commands).
   Platform subdomains are Active at once (wildcard certificate, spec 3.1).
7. **Admin roles**: new role `Clinic Admin` (ADR-002 §4: clinic administration gets its own role)
   plus Marley's `Healthcare Administrator`. The first practitioner isn't linked to the admin's
   user: Marley would add a Healthcare Practitioner User Permission for all DocTypes, limiting
   the admin to that practitioner's records.

## Files

- `clinic_network/provisioning.py`, `clinic_network/domains.py`
- `clinic_network/hooks_parts/provisioning.py`
- `clinic_network/clinic_network/doctype/clinic_signup/`, `.../clinic_provisioning_settings/`
- `clinic_network/clinic_network/doctype/clinic_domain/clinic_domain.py` (validation only)
- `clinic_network/www/clinic-signup.{html,py}`, `clinic_network/www/clinic-signup-verify.{html,py}`
- `clinic_network/tests/test_provisioning.py`, `test_domains.py`, `test_provisioning_e2e.py`
- `pyproject.toml` (`dnspython`)
