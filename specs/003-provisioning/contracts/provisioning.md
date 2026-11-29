# Contract: provisioning and domains (`clinic_network.provisioning`, `clinic_network.domains`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.1, 3.5, 5.1.

## Signup (guest, platform host only)

| Endpoint | Method | Who | Rate limit | Returns |
| --- | --- | --- | --- | --- |
| `clinic_network.provisioning.signup` | POST | Guest | 5 / hour / IP | `{"message": <generic text>}` |
| `clinic_network.provisioning.verify_signup` | POST | Guest | 10 / hour / IP | `{"message": <text>}` |
| `clinic_network.provisioning.retry` | POST | Platform Admin, System Manager | — | `None` |

`signup(clinic_name, slug, email, first_name, last_name=None, country=None, address_line1=None,
city=None, pincode=None)`

- Refused (`frappe.PermissionError`) on a clinic host, and (`frappe.ValidationError`) when
  signup is off or the platform domain isn't configured.
- Validation errors name the field (clinic name, slug, email format); the slug error is the same
  ("This address is not available") whether reserved, malformed or taken.
- Whatever the email's state (new, existing user, capped), the response is the same text. A new
  email gets a confirmation link; an existing user's email gets a notice instead; past 3 emails
  per address per day, nothing is sent.

`verify_signup(token)`: one error text ("This link is invalid or has expired.") for unknown,
used and expired tokens. On success the signup is Verified, its slug (`claimed_slug`) and Company
name (`company`) are claimed (both unique), and `provisioning.provision` is queued after commit
with `job_id = "clinic-provision-<signup>"`, deduplicated.

## The job: `clinic_network.provisioning.provision(signup)`

Runs as Administrator. One transaction, holding the signup row lock:

1. Company (`company` name claimed at verification; an existing Company of that name is never
   adopted: the job fails instead).
2. Clinic Account (`clinic_name`, `company`), inserted with `flags.lifecycle_reason` →
   lifecycle event `Transition`, from `""` to `Trial`, source `Signup`. The data key is created by
   the account.
3. Clinic Domain `<slug>.<platform domain>`: `is_primary` 1, `dns_verified` 1, `tls_status`
   Active (wildcard certificate).
4. First location: Healthcare Service Unit group (`is_group` 1, under the Company's root) named
   after the clinic with an Address, or "Virtual" with `is_virtual` 1.
5. First practitioner (the admin's name, `company`; not linked to the admin user, see the PR).
6. Clinic admin user (`Clinic Admin`, `Healthcare Administrator`), Company User Permission,
   default Company; `Clinic Account.primary_contact` = that user.
7. A set-password link on `<scheme>://<slug>.<platform domain>` is emailed (Email Queue, so it is
   sent only if the transaction commits).

Statuses of Clinic Signup: `Pending` → `Verified` → `Provisioned`, or `Failed` (job error;
Platform Admin `retry` → `Verified`), `Expired` (unconfirmed past `token_expires_on`).
`Provisioning` is never committed: the attempt is all-or-nothing.

A failure rolls the whole attempt back (full rollback: queued after-commit jobs of listeners are
dropped too), then records `Failed` with the error, an Error Log, and a Notification Log for every
Platform Admin.

### For listeners on the `Signup` lifecycle event (billing)

The event fires at step 2, inside the job's transaction. `primary_contact` is set later in the
same transaction: read it from a job queued with `enqueue_after_commit=True`. If provisioning
fails afterwards, the listener's work is rolled back with it.

## Domains (clinic admin, on their clinic's host)

All take the clinic from `api.current_clinic()` and require the `Clinic Admin` role; `add` and
`remove` also require `lifecycle.can(company, "write")`. Another clinic's domain is reported as
not found.

| Method | Purpose |
| --- | --- |
| `clinic_network.domains.add_domain(domain)` POST | Create an unverified Clinic Domain; returns the TXT name and value |
| `clinic_network.domains.list_domains()` GET | The clinic's domains, with TXT instructions for unverified ones |
| `clinic_network.domains.check_domain(domain)` POST | Check DNS now; returns the domain's state |
| `clinic_network.domains.remove_domain(domain)` POST | Remove an unverified or non-primary custom domain |
| `clinic_network.domains.set_tls_status(domain, status)` POST | Platform Admin: record TLS by hand |

- TXT record: name `_clinic-verify.<domain>`, value `clinic-verify=<32 hex>` =
  HMAC-SHA256(`crypto.derived_key("clinic-domain-verification")`, company + "\n" + domain).
- Hourly job `domains.verify_pending`: checks unverified custom domains; removes unverified
  claims older than `domain_claim_days` (default 7).
- On verification, `domains.request_certificate(domain)` is queued after commit.

### TLS adapter (hook point)

```python
# hooks (any app or a site's custom app)
clinic_tls_issuer = "my_app.tls.issue"

def issue(domain: str) -> str:  # "Active", "Pending" or "Failed"; never raises for a normal failure
	...
```

The last registered issuer wins. Without one, `domains.manual_tls_issuer` leaves TLS Pending and
notifies Platform Admins to run, on the server (spec 3.1):

```bash
bench setup add-domain <domain> --site <site>
bench setup nginx
bench setup lets-encrypt <site> --custom-domain <domain>
```

then record it with `set_tls_status(domain, "Active")`. `Active` makes the domain the clinic's
primary. Tests use a fake issuer; no ACME call is made.

### DNS adapter

`domains.txt_records(name) -> list[str]` uses the last `clinic_dns_resolver` hook, or
`dnspython` by default. Tests replace it.

## Guards on Clinic Domain (controller)

- Host name syntax (labels of `a-z0-9-`, a dot, no IP address, ≤ 253 characters).
- Not the platform domain itself; no reserved label directly under the platform domain.
- `company` can't change after insert.
