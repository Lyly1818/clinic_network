# Data model: Provisioning and subdomains

## Clinic Signup (new, platform scope)

| Field | Type | Notes |
| --- | --- | --- |
| clinic_name | Data, reqd | 2–80 characters: letters, digits, spaces, `& ' . , - ( )` |
| slug | Data, reqd | requested subdomain label |
| email | Data (Email), reqd | lower-cased; becomes the admin user |
| first_name, last_name | Data | the admin (and first practitioner) |
| country | Link Country | Company country; currency from Frappe's country info |
| address_line1, city, pincode | Data | optional; none → Virtual location |
| status | Select, read-only | Pending, Verified, Held, Provisioned, Failed, Expired, Released |
| claimed_slug | Data, unique | set at confirmation |
| company | Data, unique | Company name claimed at confirmation |
| token_hash | Data, hidden, indexed | SHA-256 of the confirmation token; cleared at confirmation |
| token_expires_on | Datetime | |
| verified_on, provisioned_on | Datetime | |
| activation_hash | Data, hidden, indexed | SHA-256 of the activation token; cleared when used |
| activation_expires_on, activated_on | Datetime | |
| attempts | Int | provisioning attempts |
| error | Small Text | last failure (exception type and message) |
| request_ip | Data | abuse handling; deleted with the signup (permanently: no Deleted Document copy), and cleared when its clinic is purged (specs/006 decision D11) |

Permissions: Platform Admin and System Manager read and delete; nobody creates or writes from
Desk (the endpoints and the job do). Autoname: hash.

## Clinic Provisioning Settings (new single, platform scope)

| Field | Default | Rule |
| --- | --- | --- |
| platform_domain | — | host name; subdomains are `<slug>.<platform_domain>`. Can't be changed or cleared while a Clinic Domain exists under it (how to move it: contracts/provisioning.md) |
| url_scheme | https | https or http (http only for local benches) |
| signup_enabled | 0 | a person switches it on |
| signup_countries | United States | one per line; not the UAE together with Italy or South Africa |
| max_clinics_per_hour | 10 | confirmations beyond are held |
| max_clinics_per_day | 50 | |
| brand_names | — | one per line; refused in slugs and clinic names |
| verification_hours | 24 | ≥ 1 |
| activation_days | 7 | ≥ 1; validity of the "clinic is ready" link |
| reserved_slugs | — | extra reserved labels, one per line |
| default_country | United States | |
| domain_claim_days | 7 | ≥ 1; unverified custom domains are removed after this |

## Clinic Domain Claim (new, platform scope)

| Field | Type | Notes |
| --- | --- | --- |
| domain | Data | the claimed host name |
| company | Link Company | the claiming clinic |
| status | Select | Pending, Verified |
| last_checked_on | Datetime | hourly (pending) or daily (verified) check |
| failures, failing_since | Int, Datetime | failed daily re-checks of a verified domain |
| unreachable_since | Datetime | since when the domain's DNS has given no answer at all |
| withdrawal_due_since | Datetime | since when the clinic's only verified domain is due for withdrawal (it goes 7 days later) |
| check_from | Datetime | a claim made for a domain created by hand: until then nothing counts against it (14 days' notice); cleared once the record has been seen |

Name: a hash of company and domain (one claim per clinic and domain). Several clinics may claim
the same domain; the Clinic Domain goes to the first that verifies.

## Clinic Reset Hold (new, platform scope)

| Field | Type | Notes |
| --- | --- | --- |
| domain | Data, unique | a clinic's own domain whose mail stays on hold; also the name |
| company | Link Company | the clinic it belonged to |
| withdrawn_on | Datetime | when the hold began (withdrawal, removal, or recovery after days of failing) |

While a hold exists, the domain stays one of `domains.suspect_domains()` although its claim is
gone or verifies again: no email, set-password link or sign-in link for an address on it or on a
subdomain of it. Created only by `domains`; Platform Admins and System Managers can read and
delete it. When one is created (`after_insert`, however it is made), the links already sent to
mailboxes on the domain are cancelled (`domains.cancel_links`: pending invites' `token_hash`,
signups' `activation_hash`, users' `reset_password_key`), so deleting the hold doesn't bring
them back.

## Healthcare Service Unit.is_virtual (new Custom Field, module Clinic Network)

Check, label "Virtual Location", after `is_group`.

## Role Clinic Admin (new)

Desk access. Held by each clinic's admin; checked by the domain endpoints.
