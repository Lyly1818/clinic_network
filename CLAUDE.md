# clinic_network

Multi-clinic platform layer for Frappe, ERPNext and Marley Health (`healthcare`): which clinic a
request belongs to, and what it may see. One site, one Company per clinic.

The spec is the source of truth: [docs/spec.md](docs/spec.md) (section 3 is this app, section 11
the checks). Every task cites the spec sections it implements.

## Architecture rules (CI enforces them)

1. Never edit `frappe`, `erpnext` or `healthcare`. A missing hook point goes upstream as a PR.
2. clinic_network never imports or names `mental_health`, not even in a string or comment.
   Clinical apps register themselves through hooks (`clinic_scope`, `clinic_modules`).
   Checked by import-linter (`.importlinter`) and Semgrep (`.semgrep/clinic_rules.yml`).
3. `clinic_network.api` is the only module other apps may import. Any change to it is versioned
   (breaking change = major version) and needs a new ADR. Changing it is a person's decision.
4. Every installed DocType is classified in the scope registry (`direct`, `via_parent`, `global`,
   `platform`, `framework`). A `direct` DocType has a `company` field.
5. No raw SQL (`frappe.db.sql` and friends) and no `ignore_permissions=True` outside
   `with api.cross_clinic(reason):`. A reviewed exception gets `# nosemgrep: <rule-id>` on the
   line where the call starts (keep that call on one line, or ruff's wrapping moves the comment
   off it), with the reason in a comment above.
7. Clinic members never hold `System Manager` (enforced; ADR-002): it controls code, permissions
   and settings for every clinic on the shared site.
8. Upstream SQL that bypasses permissions is closed at its choke point, never by editing upstream:
   `Report` mixin (`reports.py`), wrapped `standard_queries` (`search.py`), the API argument guard
   (`tenancy.check_arguments`). A new upstream report becomes available to clinics only through
   `clinic_safe_reports` plus an isolation test.
6. Order of preference for extending upstream: new DocType linked to Marley's → Custom Field /
   Property Setter → `doc_events` → `override_doctype_class` (subclass, call `super()`) →
   `override_whitelisted_methods`.

## Where things go

- `hooks.py` holds app metadata only. Each feature declares its hooks in
  `clinic_network/hooks_parts/<feature>.py`; they are merged automatically (merge rules in
  `hooks_parts/__init__.py`). Don't edit another feature's part.
- DocTypes: `clinic_network/clinic_network/doctype/` (module "Clinic Network").
- Modules: `api.py` (public, contracts in `specs/001-clinic-isolation-core/contracts/`),
  `tenancy.py` (host → clinic, membership, login/request checks), `scope.py` (registry, permission
  hooks, stamping, links, shares), `classification.py` (reviewed scope lists for upstream
  DocTypes), `crypto.py`, `audit.py`, `reports.py`, `search.py`, `setup.py` (roles, `company`
  Custom Fields from the registry on install/migrate).
- An upstream DocType the classification test reports: decide its scope in `classification.py`
  (holds patient/party/clinic data → `direct`; shared reference data → `global`).
- Feature specs, plans and tasks: `specs/<NNN-feature>/` (Spec Kit; `.claude/skills/speckit-*`).
- Fixtures: exported with `bench --site <site> export-fixtures --app clinic_network`, filtered
  to module "Clinic Network". Never hand-edit exported JSON.
- `patches.txt`: append one line per patch; conflicts are resolved at merge.

## Upstream facts (Marley v16.9.0; the upstream-contract test pins them)

- `required_apps` uses app names (`erpnext`, `healthcare`), not repo paths: Frappe v16 would
  install `earthians/marley` as an app named `marley`.
- A Patient's portal login is `Patient.user_id` (spec 10.4 says `portal_user`; it doesn't exist).
- Patient and Healthcare Practitioner have no `company`; clinic_network adds it as a Custom
  Field. Patient Appointment, Patient Encounter, Healthcare Service Unit, Vital Signs, Lab Test
  and Clinical Procedure already have one.
- Pinned versions: `.github/upstream-pins.env`. Python 3.14, Node 24, MariaDB 11.8.
- `/api/method/login` runs before `before_request` hooks, so login checks resolve the host
  themselves (`tenancy.check_login`).
- Marley's practitioner link search uses `frappe.get_all`; `search.py` filters it.

## Commands

Local bench: `devbench/` beside this repo (Docker; this checkout is soft-linked into it):

```bash
cd ../devbench && docker compose up -d && docker compose exec bench bash
cd ~/data/frappe-bench   # then the bench commands below
```

Run from the bench directory unless noted. After changing hooks or classification, run
`bench --site test.localhost migrate` first (it creates the `company` Custom Fields).

```bash
bench --site test.localhost run-tests --app clinic_network
bench --site test.localhost run-tests --module clinic_network.tests.test_upstream_contract
bench --site test.localhost export-fixtures --app clinic_network
```

From the repo root (no bench needed):

```bash
ruff check . && ruff format --check .
lint-imports
semgrep --test --config .semgrep/clinic_rules.yml .semgrep/clinic_rules.py
semgrep scan --metrics=off --error --config .semgrep/clinic_rules.yml clinic_network/
python -m unittest clinic_network.tests.test_hooks_parts
```

`uvx ruff`, `uvx --from import-linter lint-imports` and `uvx semgrep` work without installing.

## Conventions

- Tabs, double quotes, line length 110 (ruff config in `pyproject.toml`; Frappe's style).
- Tests: `clinic_network/tests/test_*.py` or next to the DocType. Use `frappe.tests.UnitTestCase`
  / `IntegrationTestCase`; plain `unittest.TestCase` for code that doesn't need a site.
- Test data is synthetic only. Isolation tests use the two-clinic fixture.
- Write the failing test first for anything touching isolation, security or permissions.
- User-facing strings go through `_()`.

## Definition of done

- [ ] Tests for the task's acceptance criteria pass, plus the full app suite.
- [ ] Ruff, import-linter and Semgrep pass.
- [ ] New DocTypes classified in the scope registry.
- [ ] Fixtures exported; patch added to `patches.txt` for schema or data changes.
- [ ] The PR cites its spec sections. Changes to tenancy, permissions, encryption or audit get a
      person's review before merge.
