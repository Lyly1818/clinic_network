# A8: clients sign in with a code

- Wave / app: Wave 6, first part (test launch v0.1) / `clinic_network`; task 21 of `task-queue.md`
- Spec sections: change spec Change 7 ("Code sign-in") and card A8; spec 3.2 (a portal user signs in
  only on their clinic's address), 7 (session security: portal one-time codes, 15-minute idle expiry),
  9 (portal users use dedicated endpoints).
- Contract: specs/036-messaging `contracts/messaging.md` §1 (`account` messages through the internal
  `send_account`) and §8 decision 1 (a person, 2026-12-05: sign-in codes by email only at launch).
- Depends on: A3a (`send_account`, merged), specs/049 (patients are portal-only Website Users).
- Security work: the tests came first (workflow §1), `clinic_network/tests/test_code_sign_in.py`.

## Endpoints (for A9 and A10)

Both are Guest, POST only (the values travel in the body, never in a URL), rate-limited by address,
and answer on the clinic's own address (the request's host decides the clinic).

| Method | Arguments | Answer |
| --- | --- | --- |
| `clinic_network.auth.code.request_code` | `identifier`: the client's email address or mobile number | Always `{"status": "sent"}` (200), whoever it names. 429 past 20 requests an hour from one address. |
| `clinic_network.auth.code.verify_code` | `identifier`, `code` (6 digits), `shared_device` (0 or 1) | Signed in: `{"status": "signed_in"}` and Frappe's `sid` cookie. Otherwise 401, "That code didn't work. Check it, or ask for a new one.", whatever the reason. 429 past 30 an hour from one address. |

## Rules

- **Who.** An enabled Website User linked by a Patient of the request's clinic (`Patient.user_id`),
  whose only clinic that is, with no staff membership (Company User Permission) and no platform or
  System Manager role. Staff never sign in this way; nor does anyone on the platform's address or
  another clinic's. The identifier is the login's email (any case, spaces trimmed) or the Patient's
  mobile in E.164 (a national number takes the clinic's country code); it must name exactly one
  such client. Frappe's sign-in checks then run as for a password (`on_login`, including
  `tenancy.check_login` and any clinical app's).
- **The code.** Six digits from `secrets`. Expires after 10 minutes. Three wrong codes lock it until
  a new one is sent. Used once. The clinic's lifecycle must allow `sign_in`.
- **Limits** (review of #050, M1, M2). Counted per client, whatever identifier they typed (a keyed
  hash of the client's login is on each code): one live code (a new one replaces the earlier one, by
  email or by mobile), at most 5 codes an hour and 10 a day. Per client and asking address, at most
  2 codes an hour and 3 a day, so one address can't spend a client's budget. Reaching the day's limit
  writes one Error Log naming the clinic, not the client. Codes for one client are made one at a time:
  a Redis lock named by the keyed hash, held through the send, and a locking read of the client's
  codes (review L5, N1). Nothing in the sending commits before `send_account` does, so a failure
  rolls back cleanly (N2).
- **Only the client it was sent to** (review L2). A code signs in only the login it was sent to: if
  the identifier names another client by the time it is checked, it is refused.
- **Sending.** `messaging.send_account(clinic, ("User", login), "sign_in_code", {"code": ...})`: by
  email to the login's address (contract §8 decision 1: email only at launch). The Clinic Message Log
  records the message without its value; the Email Queue row is redacted once sent, or closed and
  redacted when the send fails (A3a's Email provider).
- **No code readable anywhere.** Clinic Auth Code (new, `platform` scope, read by System Manager and
  Platform Admin only, no version history) keeps HMAC-SHA256 hashes, keyed from the clinic master key
  (`crypto.derived_key`, never stored), of the clinic and identifier, and of a random salt and the
  code. `identifier` and `code` are removed from the request's form data before anything runs, so an
  Error Log made during the request doesn't record them (a decorator does it before the rate limiter
  runs, review L3); the API Request Log records the path only.
  Nothing is cached and no job carries a value. No code is made while its email would wait in the
  queue or be copied: email muted, queue sending suspended, an outgoing account with Always BCC or
  with "Append Emails to Sent Folder" (IMAP), an app's `override_email_send` hook (review L1), or an
  enabled Webhook, Notification, Flow Trigger or Server Script on Email Queue; an Error Log says so,
  naming nobody.
- **Same answer, same time.** `request_code` answers the same for anyone, and runs its work after the
  response is sent (`commit_after_response`), so neither the answer nor its timing tells whether an
  address is a client of the clinic. `verify_code` gives one refusal for every reason.
- **Shared device.** `shared_device=1` gives a `sid` cookie without Max-Age (gone when the browser
  closes), set again without one on every request (Frappe re-sets it with System Settings' expiry;
  review H1), and a session that ends 15 minutes after its last request: the session's own expiry,
  a `before_request` check for a session read back from the table, and the last request written back
  on every request (Frappe writes it at most every 10 minutes).
- **Clean-up.** Every 10 minutes (review L6): codes older than a day are deleted, and an account
  email between 10 minutes and a day old whose Email Queue row still holds its body is redacted
  (closed as Error unless it was Sent): a send that never finished (a worker that died mid-send) or a
  Sent row whose redaction failed.

## What is left (for a person to accept or schedule)

- While the mail server takes the message, the Email Queue row holds the code for the length of the
  send, readable by System Manager only (clinic members never hold it, ADR-002).
- **Lockout (review M2, part).** Anyone may type wrong codes for a client, so an address can still
  lock the client's current code (3 wrong codes) within its 30 checks an hour; the client asks for
  another. One address can no longer use up the client's hourly or daily codes on its own, but four
  addresses can use up the day's 10, closing code sign-in to the client for up to a day. Stronger
  protection needs a human check (Turnstile or hCaptcha) on `request_code` in the web client (A10).
- **Before the method runs (review I4).** The identifier and code are in the form data during
  Frappe's own request set-up and `before_request` hooks; a server error there would record them in
  an Error Log (System Manager only).
- **Timing (review L4).** Checking a code for an identifier with a live code does a little more work
  (a locked read and a write) than for one without; not measured; each sample costs a guess.
- **Login CSRF (review I2).** As for Frappe's own `/api/method/login`, a third-party page can sign a
  browser in to the attacker's own portal account. For A9/A10.
- **Deploy.** The proxy in front of Frappe must overwrite `X-Forwarded-For` (`$remote_addr`), or the
  per-address limits can be dodged (Frappe takes its first entry); `developer_mode` must be off
  wherever real clients sign in (it puts a traceback's local values in the Error Log). If the web
  client calls these endpoints from its server, it shares one address for every client (review I3).

## Decisions taken here (for a person to confirm in review)

1. **Email only at launch.** Change 7 and the task say WhatsApp first, then email, through
   `api.send(..., purpose="account")`. Messaging contract §8 decision 1 (a person, 2026-12-05) says
   sign-in codes go by email only at launch, through the internal `send_account`, with WhatsApp after
   A8's security review: a WhatsApp code needs an `authentication` template and the provider's
   blanking of the stored WhatsApp Message row. This PR follows the recorded decision. `api.send`
   still refuses `account`, so `clinic_network.api` is unchanged (no ADR). A client may still type
   their mobile number; the code goes to their login's email.
2. **Keyed hashes.** The change spec says "SHA-256 hash". A plain SHA-256 of an email address, a phone
   number or a 6-digit code is reversed by trying every value, so the hashes are HMAC-SHA256 with a key
   that is never in the database.
3. **mental_health's binding.** Code sign-in signs in the login a Patient links; it changes nothing
   about who may sign records. mental_health's Director-confirmed binding (`mh_portal_user`) is checked
   by mental_health where records are linked and signed (its `routing` checks). It registers no
   `on_login` hook (review I1): its portal-login guards override Frappe's email sign-in link and
   password reset, so that no link that signs in as a client waits readable in the Email Queue; code
   sign-in sends no link and meets the same rule for its code. Its `test_portal_login_guard` and
   `test_routing` suites were run against this branch.

## Acceptance criteria

- [x] No sign-in code can be read in the Email Queue, Clinic Message Log, Error Log (including one
      made while signing in), API Request Log, Communication, Clinic Auth Code, the cache or a job's
      arguments; nor the identifier, or its plain SHA-256, in Clinic Auth Code. Clinic staff can't
      read Clinic Auth Code.
- [x] No code is made while the email would wait or be copied (muted, suspended, Always BCC, Sent
      folder, `override_email_send`, Webhook, Notification, Server Script and Flow Trigger on Email
      Queue).
- [x] GET is refused on both endpoints (Frappe answers 403 to a method's other HTTP methods).
- [x] Only the clinic's portal client gets a code; another clinic's client, staff (also staff who are a
      patient), platform users, Administrator, a disabled login, an unknown address get none, with the
      same answer.
- [x] A code signs in once, only on the client's own clinic's address; expires after 10 minutes; 3 wrong
      codes lock it until a new one; a new one replaces the old; at most 5 an hour; by email or mobile.
- [x] A wrong code is counted even though the request is refused.
- [x] A shared device gets a session-only cookie and is signed out after 15 minutes idle, not while used;
      an ordinary session keeps Frappe's expiry.
- [x] Requests and checks are rate-limited per address (429). The form data has no identifier or code
      by the time the rate limiter runs.
- [x] Per client, whatever they typed: one live code, 5 codes an hour, 10 a day (logged once, naming
      nobody); 2 an hour and 3 a day per client and address.
- [x] A code signs in only the client it was sent to.
- [x] A shared device's cookie stays a session cookie on later requests; an idle shared session read
      back from the table is ended by the hook; each request writes the last request back.
- [x] The work runs after the response.
- [x] The clean-up deletes codes older than a day, closes a send that never finished, redacts a Sent
      row whose redaction failed, and leaves a send in progress and other emails alone.

## May touch

- `clinic_network/auth/`, `clinic_network/hooks_parts/auth.py`,
  `clinic_network/clinic_network/doctype/clinic_auth_code/`, `clinic_network/messaging/templates.py`
  (the `sign_in_code` template), `clinic_network/tests/test_code_sign_in.py`,
  `clinic_network/tests/test_messaging.py` (template tests), `specs/050-code-sign-in/`.

## Must not touch

- `hooks.py`, `clinic_network.api`, other features' parts, upstream apps.

## When done

- Remove this task's dev bench: `docker compose -p lumen-050 down -v`.
