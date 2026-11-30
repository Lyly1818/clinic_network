# Quickstart: validate Clinic Isolation Core

## Prerequisites

A bench on the pinned versions (`.github/upstream-pins.env`) with `erpnext`, `healthcare` and
`clinic_network` installed in that order on a test site with `allow_tests` set. CI builds one with
`.github/scripts/bench.sh`. Locally, `devbench/` beside the repos builds the same in Docker:

```bash
cd devbench && docker compose up -d --build
docker compose exec bench bash /workspace/setup.sh
```

The site needs a master key for encryption tests (CI and the test fixture set a throwaway one):

```bash
bench --site test.localhost set-config clinic_master_key "$(python -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())')"
```

A full run creates more than 60 users in an hour, which trips Frappe's user-creation guard
("Throttled"). Lift it on the test site, as CI's `bench.sh` does (`--parse` makes the value a number):

```bash
bench --site test.localhost set-config --parse throttle_user_limit 100000
```

## Validation scenarios

| Scenario (spec) | Command | Expected |
| --- | --- | --- |
| Every DocType classified (US4, SC-002) | `bench --site test.localhost run-tests --module clinic_network.tests.test_classification` | passes; a failure names each unclassified DocType |
| Cross-clinic isolation (US1, US3, SC-001, SC-004) | `run-tests --module clinic_network.tests.test_isolation` | passes for every access path and every `direct` DocType |
| Domain resolution and sign-in (US2, SC-003) | `run-tests --module clinic_network.tests.test_tenancy` | passes |
| Encryption (US5, SC-005) | `run-tests --module clinic_network.tests.test_crypto` | passes |
| Audit and tamper evidence (US6, SC-006) | `run-tests --module clinic_network.tests.test_audit` | passes |
| Public interface (US7) | `run-tests --module clinic_network.tests.test_api` | passes |
| Everything | `run-tests --app clinic_network` | passes |
| Non-MH regression (SC-007) | `run-tests --app healthcare` with clinic_network installed | same result as without clinic_network |

Contracts: [api.md](contracts/api.md), [hooks.md](contracts/hooks.md). Entities:
[data-model.md](data-model.md).
