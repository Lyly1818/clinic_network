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
   `with api.cross_clinic(reason):`. A reviewed exception gets `# nosemgrep: <rule-id>` with the
   reason on the same line.
6. Order of preference for extending upstream: new DocType linked to Marley's → Custom Field /
   Property Setter → `doc_events` → `override_doctype_class` (subclass, call `super()`) →
   `override_whitelisted_methods`.

## Where things go

- `hooks.py` holds app metadata only. Each feature declares its hooks in
  `clinic_network/hooks_parts/<feature>.py`; they are merged automatically (merge rules in
  `hooks_parts/__init__.py`). Don't edit another feature's part.
- DocTypes: `clinic_network/clinic_network/doctype/` (module "Clinic Network").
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

## Commands

Run from the bench directory unless noted.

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
