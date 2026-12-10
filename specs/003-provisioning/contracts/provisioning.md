# Contract: provisioning and domains (`clinic_network.provisioning`, `clinic_network.domains`)

Internal to `clinic_network` (not part of `clinic_network.api`). Source spec: 3.1, 3.5, 5.1.

## Signup (guest, platform host only)

| Endpoint | Method | Who | Rate limit | Returns |
| --- | --- | --- | --- | --- |
| `clinic_network.provisioning.signup` | POST | Guest | 5 / hour / IP (IPv6: /64) | `{"message": <generic text>}` |
| `clinic_network.provisioning.verify_signup` | POST | Guest | 10 / hour / IP (IPv6: /64) | `{"message": <text>}` |
| `clinic_network.provisioning.retry` | POST | Platform Admin, System Manager | — | `None` (Held or Failed → Verified, queued) |
| `clinic_network.provisioning.release` | POST | Platform Admin, System Manager | — | `None` (Held or Failed → Released, claims freed) |
| `clinic_network.provisioning.release_held(since, until, ip, email_domain, all)` | POST | Platform Admin, System Manager | — | number of Held signups that matched (released by a background job, see below) |
| `clinic_network.provisioning.resend_activation` | POST | Platform Admin, System Manager | — | `None` (new activation link emailed; the old one stops working) |

- **`release_held`** matches the Held signups confirmed in a time window, from one network (`ip`:
  a valid IP address, anything else is refused; IPv6 by /64) or with one email domain; every one
  only with an explicit `all=1` (no filter and no `all` is refused). It only queues
  `provisioning.release_held_job` (queue `long`), which releases them 50 per transaction. A signup
  that is no longer Held by then (retried, released, deleted), or whose release fails, is left alone
  and counted; it never undoes the others. Only a failure is logged (Error Log): a signup that is
  gone is not one, but a record missing while a signup is released is. The caller gets a notification with both counts. Each
  signup runs in `transaction.atomic()` (specs/002, D12), so a failed one also loses what it queued
  for the commit. A deadlock costs the chunk it happened in (logged; those signups stay Held) and
  the job goes on; if the transaction can't even be rolled back, the job ends. If the job is
  killed, the chunks already committed stay released and no notification is sent; calling
  `release_held` again is safe (it only ever touches Held signups).
- A released signer is emailed that the sign-up wasn't completed and to sign up again (best effort:
  the release doesn't depend on outgoing mail).
- **Off by default**: `signup_enabled` is 0 until a person switches it on.
- **Countries**: only `signup_countries` (default United States) can sign up. Their ERPNext regional
  Custom Fields are created on migrate and when the setting changes, never during a build. The UAE
  can't be open together with Italy or South Africa (their regional setups rewrite each other's
  fields; a test pins the pairs against upstream). The country is checked again at confirmation and
  in the job.
- **IP**: `request_ip` is Frappe's: the first `X-Forwarded-For` value. **The proxy in front of the
  site must overwrite `X-Forwarded-For`** (nginx: `proxy_set_header X-Forwarded-For $remote_addr;`),
  or a client can choose its own rate-limit bucket.
- **Challenge hook**: `clinic_signup_challenge = "<module>.verify"`, called as
  `verify(challenge, request_ip) -> bool` with the form's `challenge` field (CAPTCHA/Turnstile). None
  registered: no challenge.
- **Platform-wide caps**: confirmations beyond `max_clinics_per_hour` (10) or `max_clinics_per_day`
  (50) are **Held** (slug and name stay claimed); Platform Admins get one alert per hour.

`signup(clinic_name, slug, email, first_name, last_name=None, country=None, address_line1=None,
city=None, pincode=None, plan_code=None, just_me=0, challenge=None)`

- `plan_code` (specs/034-solo-plans/a1c-signup.md): a plan row on sale, empty for the row marked
  default for signup. Anything else is refused with one text ("Choose a plan from the list.").
- `just_me`: the clinic's name is the person's first and last name (`clinic_name` is ignored),
  and the first practitioner is linked to the admin user.

- Clinic names are NFKC-normalised; names mixing writing systems (Latin with Cyrillic, ...) and
  names or slugs containing a platform brand name (`brand_names`) are refused.

- Refused (`frappe.PermissionError`) on a clinic host, and (`frappe.ValidationError`) when
  signup is off or the platform domain isn't configured.
- Validation errors name the field (clinic name, slug, email format; a first or last name's error
  also says what a name may hold); the slug error is the same ("This address is not available")
  whether reserved, malformed or taken.
- Whatever the email's state (new, existing user, capped), the response is the same text. A new
  email gets a confirmation link; an existing user's email gets a notice instead; past 3 emails
  per address per day, nothing is sent.

`verify_signup(token)`: one error text ("This link is invalid or has expired.") for unknown,
used and expired tokens. On success the signup is Verified, its slug (`claimed_slug`) and Company
name (`company`) are claimed (both unique), and `provisioning.provision` is queued after commit
with `job_id = "clinic-provision-<signup>"`, deduplicated.

## The job: `clinic_network.provisioning.provision(signup)`

Runs as Administrator. One transaction, holding the signup row lock. While it builds, a
`before_commit` guard refuses any commit (upstream DDL commits first): the attempt then fails as a
whole (`CommitDuringBuild`) instead of leaving part of a clinic committed. The guard puts itself
back each time it fires, and the attempt fails even if the caller swallowed its error.

**Scaling limit (upstream).** Every new Company makes ERPNext rebuild the whole site's Account
tree (one UPDATE per account of every clinic; 97 per clinic with the Standard chart) with
Frappe's commit-on-many-writes switched on. Past `max_writes_per_transaction` (200,000 by default,
about 2,000 clinics) Frappe would commit inside `Company.insert`; the guard turns that into a
failed signup. Raise that site setting well before, and treat the per-signup rebuild as a load to
measure.

Before building, the attempt is counted and that count committed. A signup whose job never
finishes (a killed worker) is marked Failed after 3 attempts; `retry` starts the count again.

1. Company (`company` name claimed at verification; an existing Company of that name is never
   adopted: the job fails instead).
2. Clinic Account (`clinic_name`, `company`, `plan_code`: the signup's plan, or the default plan
   if it was taken off sale since), inserted with `flags.lifecycle_reason` → lifecycle event
   `Transition`, from `""` to `Trial` (or `Active` on a plan without a trial), source `Signup`. The
   data key is created by the account.
3. Clinic Domain `<slug>.<platform domain>`: `is_primary` 1, `dns_verified` 1, `tls_status`
   Active (wildcard certificate).
4. First location: Healthcare Service Unit group (`is_group` 1, under the Company's root) named
   after the clinic with an Address, or "Virtual" with `is_virtual` 1.
5. Clinic admin user (`Clinic Admin`, `Healthcare Administrator`), Company User Permission,
   default Company; `Clinic Account.primary_contact` = that user.
6. First practitioner (the admin's name, `company`). Linked to the admin user (`user_id`) only for
   "Just me": Marley then restricts the admin to that practitioner's records (a Healthcare
   Practitioner User Permission for all DocTypes).
7. An **activation link** `<scheme>://<slug>.<platform domain>/clinic-activate?token=...` is
   emailed (Email Queue, so it is sent only if the transaction commits). See "Activation" below.

Statuses of Clinic Signup: `Pending` → `Verified` (or `Held`, over the caps) → `Provisioned`, or
`Failed` (job error), `Expired` (unconfirmed past `token_expires_on`), `Released` (a Platform Admin
freed a Held or Failed signup's claims; never for a clinic that ever had a Clinic Account).
The attempt is all-or-nothing. An hourly job (`requeue_stale`) queues again Verified signups
whose job was lost.

A failure rolls the whole attempt back (full rollback: queued after-commit jobs of listeners are
dropped too), then records `Failed` with the error, an Error Log, and a Notification Log for every
Platform Admin.

### Activation (guest, the clinic's own host only)

| Endpoint | Method | Who | Rate limit | Returns |
| --- | --- | --- | --- | --- |
| `clinic_network.provisioning.activate` | POST | Guest | 10 / hour / IP (IPv6: /64) | `"/update-password?key=<key>"` |

- The token is 256 random bits (`secrets.token_urlsafe(32)`); only its SHA-256 is stored
  (`Clinic Signup.activation_hash`). It expires after `activation_days` (default 7) and works once.
- `/clinic-activate?token=...` is a page with a button that POSTs the token, so a link scanner's
  GET burns nothing. The page and the endpoint accept the token **only on the signup's own platform
  subdomain**, not on the clinic's other hosts (its own domain's DNS is in other hands).
- The token is compared again (`hmac.compare_digest`) once the signup's row is locked, so a
  request that found the signup just before a resend can't use the replaced token.
- The pages opened with a token in the address (`/clinic-activate`, `/clinic-signup-verify`) send
  `Referrer-Policy: no-referrer` (header and `<meta>`), so requests the page makes (scripts, fonts
  or tracking a site adds through Website Settings) don't carry the address in `Referer`. An
  inline script right after that `<meta>`, before the site's own head HTML, takes the token out
  of the address bar (`history.replaceState`), so scripts that read `location.href` later don't
  see it. After a reload the form has no token: the person opens the emailed link again (it isn't
  burned). Limits: the address stays in the browser's history list and in the web server's
  access log; behind bench's nginx, which adds its own `Referrer-Policy`, the browser applies
  nginx's value to the first requests and the `<meta>` to later ones (both keep the path and
  query from other sites).
- `activate` checks the token, burns it, creates a fresh Frappe reset key for the admin and returns
  Frappe's set-password page to go to. Frappe's own expiry (`reset_password_link_expiry_duration`,
  20 minutes by default, unchanged) therefore starts at the click, not when the email was sent.
- The link is always on the platform subdomain, never on a clinic's own domain (whoever controls
  that domain's DNS would receive the token). The host comes from `passwords.platform_subdomain`
  (the helper password-reset links use too); if the clinic has no verified platform subdomain,
  nothing is sent: the build fails, and a resend is refused.
- If the link expired or was lost, a Platform Admin sends a new one (`resend_activation`), as long
  as the admin still has no password.
- Refused, all with "This link is invalid or has expired." and without burning the token: unknown,
  used or expired token; a request host that isn't that clinic's platform subdomain; a disabled user; a user
  who is no longer staff of that clinic (and only it); a user who already has a password.

### For listeners on the `Signup` lifecycle event (billing)

The event fires at step 2, inside the job's transaction. `primary_contact` is set later in the
same transaction: read it from a job queued with `enqueue_after_commit=True`. If provisioning
fails afterwards, the listener's work is rolled back with it.

## Domains (clinic admin, on their clinic's host)

All take the clinic from `api.current_clinic()` and require the `Clinic Admin` role; `add`,
`check` and `remove` also require `lifecycle.can(company, "write")`. Another clinic's domain is
reported as not found; error messages never repeat the input.

**Claims** (Clinic Domain Claim, one per clinic and domain): adding a domain creates a Pending claim,
not a Clinic Domain, so a claim reserves nothing. The first clinic whose TXT record verifies gets
the Clinic Domain; the other clinics' claims on it are removed. At most 5 pending claims per
clinic; pending claims expire after `domain_claim_days` (7).

| Method | Purpose |
| --- | --- |
| `clinic_network.domains.add_domain(domain)` POST | Create a pending claim; returns the TXT name and value |
| `clinic_network.domains.list_domains()` GET | The clinic's domains, with TXT instructions for unverified ones |
| `clinic_network.domains.check_domain(domain)` POST | Check DNS now (30 / hour / user); returns the domain's state |
| `clinic_network.domains.remove_domain(domain)` POST | Remove a claim, or a non-primary custom domain |
| `clinic_network.domains.set_tls_status(domain, status)` POST | Platform Admin: record TLS by hand |

- TXT record: name `_clinic-verify.<domain>`, value `clinic-verify=<32 hex>` =
  HMAC-SHA256(`crypto.derived_key("clinic-domain-verification")`, company + "\n" + domain).
- Hourly job `domains.verify_pending`: checks pending claims, least recently checked first, within
  a 240-second budget; removes claims older than `domain_claim_days`.
  Both jobs run each domain in `transaction.atomic()` and commit it on its own: a check that fails
  is logged and undone together with what it queued for the commit (a certificate request).
- Daily job `domains.recheck_verified`: a verified custom domain whose record is missing on 3
  re-checks spanning at least 72 hours is withdrawn: its Clinic Domain is deleted, the platform
  subdomain becomes primary again, and the clinic's admins and the Platform Admins (nginx entry,
  certificate) are notified. The clinic must **keep the TXT record published** (the instructions
  say so). A lookup that fails either way (timeout, no name server: `domains.DnsLookupFailed`)
  doesn't count, unless the domain's DNS gives no answer at all for 14 days (lame delegation,
  SERVFAIL): then it is withdrawn too, and the clinic is told its DNS no longer answers. That
  count runs only while a control lookup succeeds in the same run (the platform domain and at
  least one name outside it, `domains.CONTROL_NAMES`): an outage of the platform's own resolver
  never counts against anyone. Domains a Platform Admin created by hand are checked too (next item).
- **Domains created by hand.** A clinic's own verified domain that has no claim (a Platform Admin
  inserted the Clinic Domain directly) gets a Verified claim: `Clinic Domain.on_update`
  (`domains.ensure_claim`) for new ones, the patch `v2_0.claims_for_hand_created_domains` for
  existing ones. From then on the daily check, the suspect state, the mail hold, the withdrawal
  and the end of sessions apply to it as to any claimed domain. Platform subdomains get no claim,
  nor do the domains of an Archived clinic (nobody is left there to publish a record): the purge
  removes that clinic's addresses (specs/006-export-purge, contract Purge step 7, decision D10).
  Archived is final, so nothing gives such a clinic a host again: `domains.verify_claim` verifies
  no claim of an Archived clinic (the claim expires), and `domains.validate_clinic_domain`
  refuses, for every user who saves through the document, a Clinic Domain of an Archived clinic
  that is created verified or becomes verified, and any new one that is not under the platform
  domain, unverified ones included: once the clinic is purged nothing would remove that row, and
  a domain that has a Clinic Domain verifies for no other clinic. The check is in the DocType's
  `validate` only, so the same writes get past it as past the platform domain lock (listed
  below under "The platform domain can't be changed or cleared"): `db.set_value`, `db_set`, a
  patch, SQL, `flags.ignore_validate` and the System Console.
  - A **Pending claim** the clinic already has on that domain (it added the domain and could not
    publish the record) becomes this Verified claim; other clinics' Pending claims on the domain
    are removed, as when a claim verifies. Left Pending, it could never verify (the domain is
    taken) and would expire, leaving the domain unchecked.
  - Its clinic was never asked for a verification record, so the claim starts with a **notice
    period** of 14 days (`domains.HAND_SET_NOTICE_DAYS`, `Clinic Domain Claim.check_from`). Until
    then a missing record or an unanswered lookup counts for nothing: no failure, no clock, and
    the domain is not suspect (no mail hold). Seeing the record ends the notice period at once.
    Removing the domain during it is checked like any removal: unless its record is published at
    that moment, a Clinic Reset Hold is created and a Platform Admin looks.
  - A Platform Admin who deletes a claim in the desk and saves the Clinic Domain again gives it a
    new claim with a new notice period (a trusted role; runbook).
  - When the claim is made, the clinic's admins are told in the app, and by email, which TXT
    record to publish and by when. The email never goes to a mailbox on the domain itself or a
    subdomain of it: if the domain has already changed hands, its holder would receive the value,
    publish it and be verified. The Platform Admins get the record too, with how many admins were
    left out, and are told to reach the clinic themselves when none could be emailed.
- **A clinic's only verified domain** (a clinic set up by hand, with no platform subdomain) that is
  due for withdrawal is kept 7 more days (`domains.ONLY_DOMAIN_GRACE_DAYS`,
  `Clinic Domain Claim.withdrawal_due_since`), not for ever: a lapsed domain can be registered by
  someone else, who would then receive the clinic's logins. On the first of those days the clinic
  gets a platform subdomain made from its name (same rules as a signup's address; a name that is a
  reserved label or holds a brand name becomes `clinic-<random>`) as a second address: everyone
  was just signed out (below), and this is where they can sign in again and where set-password
  links can go, instead of the domain in doubt. The Platform Admins and the clinic's admins are
  told, the clinic by email too, with the record to publish and the new address. The counts are
  not started again; only the record verifying again ends the 7 days, and the clinic then keeps
  both addresses. The 7 days run to their end although the clinic now has two verified domains.
  After them the domain is withdrawn, that subdomain becomes the clinic's primary domain, and the
  clinic's admins are emailed the address again. With no platform domain configured the clinic
  gets no second address, the domain is withdrawn all the same (a subdomain is tried once more
  then) and the Platform Admins are told the clinic has no address. A lookup that fails (timeout)
  never withdraws a domain in those days: only a definite "no record", or the 14 days without any
  answer.
- **A domain that stops verifying may have changed hands, and its mail with it.** A
  set-password or sign-in link sent to a mailbox on it would work on any host where its user may
  sign in. So:
  - `domains.suspect_domains()` are the verified domains that have stopped verifying, from the
    first failed daily check (record missing, or no answer while the control lookup succeeds)
    until they verify again, plus the domains with a **Clinic Reset Hold** (platform scope). A
    hold is created, and the Platform Admins told, when a domain's claim goes while it doesn't
    verify (the daily job's withdrawal, the clinic admin's `remove_domain`, a deletion in the
    desk: `Clinic Domain Claim.on_trash`), and when a domain verifies again after failing for more
    than 72 hours or after its last days began (its record's value is public, so its
    reappearance doesn't show who holds the domain). A Platform Admin deletes a hold once the
    addresses are changed or confirmed; nothing else lifts it. A domain that verifies when it is
    removed gets no hold.
  - **No email at all** goes to an address on a suspect domain or a subdomain of it, whatever
    sends it: `Email Queue.before_insert` (`domains.hold_mail`) drops those recipients and notes
    in the email's `error` field, which the desk shows on the Email Queue record, how many were
    left out and on which domains. The note holds no address or display name (a display name can
    be a patient's name); the message's own headers still list them. An email left without any
    recipient is kept as an error; one with recipients left goes to them (a failed send later
    replaces the note with Frappe's own error). This covers set-password and
    sign-in links, one-time codes, notifications and reports, for users of any clinic. Emails
    queued before the domain became suspect are not recalled.
  - On top of that, for such a user (`passwords.held_domain`) no set-password link is made:
    Forgot Password answers as always and sends nothing; a caller that needs the link (an
    invitation's welcome email) gets an error; `activate`, and `staff.accept` behind it, answer
    as for any invalid link and burn nothing; `update_password` refuses a key issued
    earlier; no activation mail is sent (`resend_activation` is refused, a build fails); and
    Frappe's "Login with email link" makes no key and refuses one issued earlier
    (`passwords.send_login_link`, `passwords.login_via_key`). The Platform Admins are told on the
    first failed check, with the number of users, to change those addresses if the domain has
    changed hands.
  - **Links already sent are cancelled when the hold starts** (`domains.cancel_links`), so a link
    sent before the hold doesn't work again once it ends (the domain verifies again, or a Platform
    Admin deletes its hold): the `token_hash` of every Pending Clinic Staff Invite, the
    `activation_hash` and `activation_expires_on` of every Clinic Signup, and the
    `reset_password_key` of every User (enabled or not), whose address is on the domain or a
    subdomain of it, whichever clinic sent them. Invite statuses and `expires_on` stay as they are
    (the clinic admin's list doesn't change); after the hold, a resend sends a new link as usual.
    Two places start a hold, and each cancels: the first failed check (`_report_failing`, for a
    missing record and for DNS that stops answering alike, also when no user is on the domain yet:
    a pending invite or a new clinic's admin has none), and `Clinic Reset Hold.after_insert`
    (`domains.cancel_held_links`: a withdrawal, a removal, a recovery after days of failing, or a
    hold made by hand). The Platform Admins' notice says how many links were cancelled. Nothing is
    emailed to the held mailboxes. Not cancelled: Frappe's "Login with email link" keys (in the
    cache, by key only; they live minutes and are refused while the domain is held) and signup
    confirmation links (they create a new clinic, not access to an existing account).
    Known limit: a send reads `suspect_domains()` without a lock, so a link whose send checked the
    domain just before the first failed check committed, and itself commits just after, is kept.
    The window is one request, once per hold; closing it would lock the claim row on every send.
  - Emails about the domain never go to an admin whose own mailbox is on it; the Platform Admins
    are told how many were left out. A primary contact who is no longer a member of the clinic
    gets nothing.
  - On the first of an **only** domain's last 7 days, and at the withdrawal of an only or a
    **primary** domain, every session of the clinic's members (staff and portal clients) is ended,
    their API keys are removed, their OAuth bearer tokens are revoked and their unused OAuth
    authorization codes invalidated: none is tied to a host, so one sent to whoever holds the
    domain would work on any address of the clinic. Members sign in again; integrations need new
    keys. Sessions are ended by `clinic_network.sessions.end_sessions`, the one helper for it
    (support access, staff deactivation and purge use it too), in one call for all the members:
    the rows are deleted inside the transaction (Frappe's `clear_sessions` commits), 500 users
    per statement, and each user who had a session gets Frappe's "logged out" Activity Log row.
    Their cache entries, and every cache entry of those users (a session can be in the cache
    only), are removed then and again after the commit, so a request in flight can't put one
    back. The deleted rows are what ends the sessions; the cache is best effort and never raises,
    whatever fails in it: the known sessions are dropped first, then one scan (`HSCAN`, each entry
    unpickled on its own) per call finds the others, and a cache that is down or an entry that
    can't be read is logged and skipped (Frappe then reads sessions from the database, where they
    are gone). Ending a clinic's access costs at most about 5 writes per member (a member with a
    session and an API key), against Frappe's cap of 200,000 writes per transaction: a clinic
    would need some 40,000 such members to reach it. The withdrawal of a second, non-primary
    domain signs nobody out.
  - The domain of an **Archived** clinic is withdrawn without the 7 more days, without a new
    platform subdomain and without email: nobody is left there.
  - A support grant (specs/008) can't be approved for a clinic without a platform subdomain: it
    could not be used, and would start working unasked when a withdrawal gives the clinic one.
- **Resolver errors**: `txt_records` turns every error other than a definite "no such name" or
  "no TXT record" into `DnsLookupFailed` (also an error raised by a `clinic_dns_resolver` hook), so
  an unexpected error counts as "no answer" instead of leaving the domain trusted.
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

## Healthcare Practitioner.user_id (before_validate)

On a clinic's practitioner (or a clinic member's new one without a company yet), `user_id` may
name only staff of that clinic (a Company User Permission
for it and no other clinic). Every other case gets one message, before Marley's own check (which
answers differently for missing, disabled and assigned users).

## Guards on Clinic Domain (controller)

- Host name syntax (labels of `a-z0-9-`, a dot, no IP address, ≤ 253 characters).
- Not the platform domain itself; no reserved label (or brand name) directly under the platform
  domain, checked on insert.
- `company` and `domain` can't change after insert.

## The clinic's platform subdomain, and the platform domain

- **One rule** (`domains.platform_subdomain(company)`, which `passwords.platform_subdomain`
  returns): the clinic's oldest verified Clinic Domain that is a direct child of the platform
  domain, `<label>.<platform domain>`. The wildcard DNS record and certificate cover nothing
  deeper, so a hand-created `x.<label>.<platform domain>` doesn't count. Links that carry a
  secret go only there, and it is what becomes primary when a clinic's own domain is withdrawn.
  Such a deeper name is no address of the clinic for a withdrawal either: a failing domain is
  the clinic's **only** one (7 more days, a platform subdomain on the first of them) unless the
  clinic has its platform subdomain or another verified domain that is not under the platform
  domain; and when a primary domain is withdrawn, primary becomes the platform subdomain or else
  the oldest other domain of the clinic's own, never the deeper name.
- **The platform domain can't be changed or cleared** in Clinic Provisioning Settings while a
  Clinic Domain exists under it: the subdomains would turn into "own" domains (no activation or
  support access there, each asked for a verification record, then withdrawn). The check is in
  the DocType's `validate` only. `frappe.db.set_single_value`, `db.set_value`, `db_set`, a patch
  and SQL all bypass it; that is what moving it uses. So do two ways open to a System Manager
  without a shell: setting `flags.ignore_validate` on the document before `save()`, and the
  desk's System Console.
- **Moving the platform domain** (by hand, in a bench console, in one transaction; there is no
  command for it yet). `test_the_platform_domain_can_be_moved_by_hand_in_the_documented_order`
  follows these steps for one clinic:
  1. Before anything: the wildcard DNS record and certificate for `*.<new domain>` are in place,
     and nginx (or the proxy in front of the site) answers for `*.<new domain>`.
  2. `frappe.db.set_single_value("Clinic Provisioning Settings", "platform_domain", "<new domain>")`.
  3. For each `<label>.<old domain>`: insert the Clinic Domain `<label>.<new domain>` (verified,
     TLS Active), delete the old one, then make the new one primary if the old one was. Never
     save an old subdomain in between: under the new setting a save takes it for the clinic's own
     domain and gives it a claim and a notice period. An Archived clinic's subdomain is
     inserted unverified, whether the clinic is purged yet or not: a verified one is refused
     (`domains.validate_clinic_domain`), and the purge would leave it unverified anyway, so its
     label stays taken (specs/006 decision D10).
  4. Commit. Everyone signs in again on the new address (cookies belong to a host). Links sent
     before the move point at the old host, where they are refused: send activation links again
     (`provisioning.resend_activation`, a Platform Admin), and have each clinic's admin send its
     pending staff invites again (`staff.resend_invite`; `staff.accept` answers only on the
     clinic's platform subdomain).
