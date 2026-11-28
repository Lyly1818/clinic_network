# clinic_network Constitution

Source documents: `docs/spec.md` (the implementation spec, sections 2, 3, 7 and 11) and
`CLAUDE.md`. When they conflict with this constitution, this constitution wins and the conflict is
raised for an amendment.

## Core Principles

### I. Upstream Untouched

- No file in `frappe`, `erpnext` or `healthcare` (Marley) is edited, patched in place or vendored.
- A missing hook point goes upstream as a pull request; a temporary fork is the last resort and is
  tracked as tech debt with an ADR.
- Upstream versions are pinned in `.github/upstream-pins.env`; behaviour this app relies on is
  pinned by the upstream-contract tests.

Rationale: every clinic runs on one installation, so one `bench update` must stay safe.

### II. Isolated by Default

- One clinic MUST never see another clinic's data, through any screen, report, file, search or API.
- Every installed DocType MUST be classified in the scope registry as `direct`, `via_parent`,
  `global`, `platform` or `framework`. A `direct` DocType MUST have a `company` field.
- An unclassified DocType fails CI and, at runtime, is readable only by platform roles.
- A `direct` record's `company` is set from the request's clinic on insert and MUST NOT change.
- Platform roles hold no clinic data access.

Rationale: isolation that depends on remembering to add a filter fails silently; isolation that
blocks the unknown fails loudly.

### III. One Public Interface

- `clinic_network.api` is the only module other apps may import or name in hooks. Every other
  module is internal.
- `clinic_network` MUST never import or name `mental_health` or any other clinical app; clinical
  apps register themselves through hooks (`clinic_scope`, `clinic_modules`).
- `clinic_network.api` is versioned with the app: a breaking change is a major version and needs
  an ADR.

Rationale: the dependency points one way, so a specialty app can be added or removed without
touching the platform.

### IV. Spanning Clinics Is Explicit and Logged

- Raw SQL and `ignore_permissions=True` on scoped DocTypes are forbidden outside
  `with clinic_network.api.cross_clinic(reason):`, which logs every use with user and reason.
- A reviewed exception carries an inline `# nosemgrep: <rule-id>` with its reason.
- There is no cross-clinic search; a person treated at two clinics has two Patient records.

Rationale: the rare legitimate cross-clinic operation must be visible in code review and in the
audit trail.

### V. Test-First for Isolation and Security (NON-NEGOTIABLE)

- Any change touching tenancy, isolation, permissions, encryption or audit starts with failing
  tests written from the acceptance criteria, then the implementation.
- Isolation is proven with at least two test clinics: a Clinic A user attempting every access path
  to Clinic B data, and failing.
- Test data is synthetic only. No real patient data in tests, fixtures, logs or examples.

Rationale: an isolation bug is a data breach; only tests that try to break isolation catch it.

### VI. Least-Invasive Extension

- Extend upstream in this order of preference: new DocType linked to Marley's → Custom Field /
  Property Setter → `doc_events` → `override_doctype_class` (subclass, call `super()`) →
  `override_whitelisted_methods`.
- Every UI customisation is exported as a fixture filtered to module "Clinic Network" and
  committed; schema and data changes ship with a patch.
- Start simple: no abstraction without a second caller.

Rationale: the less upstream behaviour is replaced, the less an upstream update can break.

## Security and Data Constraints

- Each clinic has its own data-encryption key, wrapped by a master key held outside the database
  (environment or site config). Ciphertext from one clinic MUST fail to decrypt for another.
- Audit rows are append-only: no role can edit or delete them; a nightly hash chain detects
  tampering.
- Logs and error messages never contain clinical content or decrypted values.
- Runtime: Frappe, ERPNext and Marley on the same pinned major version (v16), Python 3.14,
  MariaDB 11.8.

## Development Workflow and Quality Gates

- Every change cites the spec sections it implements. The spec is the source of truth for
  behaviour; this constitution for rules.
- Each feature declares its hooks in `clinic_network/hooks_parts/<feature>.py`; `hooks.py` holds
  app metadata only.
- CI MUST pass before merge: ruff, import-linter, Semgrep architecture rules, Frappe Semgrep rules,
  the classification test, the isolation suite, the upstream-contract tests and the app's test
  suite, installed on a fresh site in dependency order.
- A person reviews and merges every change touching tenancy, permissions, encryption or audit.

## Governance

- This constitution supersedes other practice documents for this repository. Every PR review
  checks compliance with it.
- Amendments are made by PR that updates this file, states the version bump and its reason, and
  records an ADR when a principle is added, removed or redefined.
- Versioning: MAJOR for removing or redefining a principle, MINOR for adding a principle or section
  or materially expanding guidance, PATCH for clarifications.
- Runtime development guidance lives in `CLAUDE.md`.

**Version**: 1.0.0 | **Ratified**: 2026-11-28 | **Last Amended**: 2026-11-28
