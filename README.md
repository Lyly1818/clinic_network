### Clinic Network

Multi-clinic platform layer on Frappe, ERPNext and Marley: clinic tenancy, isolation, platform billing and audit

### What it does

- Resolves each request's host to a clinic (Company) and refuses users who don't belong to it.
- Classifies every installed DocType and filters clinic data by Company on every access path:
  lists, forms, link search, reports, prints, files, sharing and the API.
- Per-clinic AES-GCM encryption keys and an append-only, hash-chained audit log.
- One public interface for clinical apps: `clinic_network.api`
  ([contract](specs/001-clinic-isolation-core/contracts/api.md), [ADR-002](docs/adr/0002-clinic-network-api-v1-and-access-classes.md)).

Install after `erpnext` and `healthcare` (Marley). Set a 32-byte base64 master key in the
`CLINIC_MASTER_KEY` environment variable or `clinic_master_key` in site config before creating
clinic accounts.

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch main
bench install-app clinic_network
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/clinic_network
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

Proprietary
