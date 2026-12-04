# Contract: messaging (`send()`, templates, inbound, WhatsApp)

- **Status:** proposed, 2026-12-03, revised after its review
  (`reviews/cn-pr55-56-messaging-contract-billing-plan-review.md`). This is Wave 4's second step.
  A3 (`036-messaging`) builds it, and A7 reminders and B1 check-ins build on it.
- **Sources:**
  - The Solo Therapist Change Spec: Change 3 and Change 4, plus Change 7 for `account` messages.
  - [spec](../../../docs/spec.md) section 8.
  - [ADR-005](../../../docs/adr/0005-api-features-and-send.md): `api.send` and `api.has_feature`,
    as amended (a Failed log keeps its key).
  - [research.md](../research.md): what frappe_whatsapp does at the pinned commit.

**Precedence:** ADR-005 decides the public function and who may call it. This contract decides
everything behind it, plus the hooks clinical apps implement. Where the two disagree, ADR-005 wins
until it is amended.

**Assumption:** sections 4 and 5 assume the Tech Provider route (one Lumen Meta app, its app
secret signing every webhook, Graph API calls with each account's token). Choosing a partner such
as 360dialog (change spec, open question 1) reopens both sections.

## 1. `send()` behaviour

The signature, the access-class rule, the order of checks and the content rule are ADR-005's:

```python
api.send(company, to, purpose, template, context, *, channel=None, key=None, reference=None) -> str
```

This contract adds only the details behind them.

- **`to`** is `(doctype, name)`.
  - **Patient:** WhatsApp from `Patient.mobile`, email from `Patient.email`, language from
    `Patient.language`.
  - **User:** `mobile_no`, `email`, `language`.
  - **Other kinds:** whatever their `clinic_message_recipients` function returns.
  - Numbers are normalised to E.164 with the clinic's country code.
- **`purpose`** through `api` is `reminder`, `booking`, `checkin` or `followup`.
- **`account` messages** (sign-in codes, receipts) go through the internal twin
  `clinic_network.messaging.send_account(company, to, template, context)`:
  - no consent gate; lifecycle capability `sign_in`; email only (section 8, decision 1); no value
    stored (section 1, "Values");
  - **a sign-in with no clinic** (the website's sign-in, a first-time client) passes
    `company=None` and `to=("Email", address)`. It writes no Clinic Message Log, which is a
    clinic's record. The email is the only trace, redacted as below. A8 decides whether a
    platform-scoped log is needed.
- **The delivery job** gets only the log's name. It runs as Administrator inside
  `cross_clinic("messaging delivery")`, and re-checks lifecycle and consent before each attempt.

### Clinic Message Log (new DocType, `direct`)

| Field | Type | Notes |
| --- | --- | --- |
| `company` | Link Company | Stamped; immutable |
| `recipient_doctype`, `recipient` | Link DocType, Dynamic Link | From `to` |
| `recipient_number` | Data | The E.164 number a WhatsApp message went to, to match replies (section 4) |
| `purpose` | Select | reminder, booking, checkin, followup, account |
| `template` | Data | A registered template name (section 2) |
| `language` | Data | The template language sent |
| `variables` | Small Text | The context **keys**, comma-separated |
| `values_encrypted` | Long Text | The context values as JSON, encrypted with `api.encrypt(…, company)`. Cleared when the log is final: Delivered, Read, Failed or Skipped, or 72 hours after Sent with no later status. Sent alone isn't final (a late `failed` needs them). Never set for `account` |
| `channel` | Select | whatsapp, email (set when a channel is chosen) |
| `fell_back` | Check | Set when a WhatsApp failure moved the log to email (once only) |
| `status` | Select | Queued, Sent, Delivered, Read, Failed, Skipped |
| `reason` | Data | Why it was Skipped or Failed: `lifecycle:<status>`, `feature_off:<feature>`, `no_consent:<channel>`, `no_channel`, `provider_error`, `provider_timeout`, ... |
| `attempts` | Int | 0 to 4 |
| `next_attempt_at` | Datetime | |
| `provider_message_id` | Data | WhatsApp `wamid`, or the Email Queue name. Indexed |
| `reference_doctype`, `reference_name` | Link DocType, Dynamic Link | From `reference` |
| `key` | Data | Unique index on (`company`, `key`). **Every log keeps its key**, Failed included (ADR-005 §4 as amended) |
| `error` | Small Text | The provider's error code and short text. No message content |
| `sent_at`, `delivered_at`, `read_at`, `failed_at` | Datetime | |

- **Permissions:** Clinic Admin may read their clinic's logs; nobody may write them through the
  desk. Rows are written only by `send()`, delivery and the webhook, as class `all`, which
  suspension enforcement (`suspension._write_clinic`) already leaves unchecked. So it can't refuse
  the row that records a refusal. A test covers a Suspended clinic's Skipped row. No exemption-list
  entry is added.

**Values:** the context values exist only in `values_encrypted`, until the log is final.

- **WhatsApp:** frappe_whatsapp stores the values it sends in WhatsApp Message `body_param` and
  `template_parameters`. The provider blanks both once Meta has accepted the message (section 5),
  so the row keeps no values.
- **Email:** the body is redacted from Email Queue when it is sent and when it ends in Error.
- **Upstream's error rows:** on a failed send frappe_whatsapp inserts a WhatsApp Notification Log
  with Meta's error body, and Frappe's `make_request` writes an Error Log. Neither holds template
  values in production: there are no frame locals outside developer mode, and the job's only
  argument is the log name. The "no content in logs" test runs with developer mode off.
- **The job** catches its own exceptions and records only the log name, the error class and the
  provider's error code. That way Frappe's job error log never holds the arguments.
- **Status moves forward only:** Queued → Sent → Delivered → Read. Any state before Read may move
  to Failed. Skipped and Failed are final. The one exception is the email fallback below: Sent may
  move back to Queued once, with `fell_back` set and `channel` email.

### Delivery, retries and the dead-letter list

- **Channel choice:**
  - `channel=None`: WhatsApp when the clinic has an active WhatsApp Account, the template is
    approved in that account for the language, the client has a WhatsApp number (normalised to
    E.164), and consent allows WhatsApp. Otherwise email, when an email is set and consent allows
    email. Otherwise Skipped with `no_channel`.
  - `channel` given: only that channel is tried.
- **Before each call** the job increments `attempts` and commits, so a crash between the call and
  its commit is visible as an attempt with no outcome.
- **Failures:**
  - **Temporary** (HTTP 5xx, Meta rate limits, a connection refused before sending): retried after
    1, 5 and then 30 minutes, 4 attempts in all.
  - **A timeout** on a send is ambiguous: the message may have gone. It is not retried. The log is
    Failed with `provider_timeout` and joins the dead-letter list, where a person decides
    (section 8, decision 4).
  - **Permanent** (an invalid number, a template not approved, a user who blocked the business):
    no retry. With `channel=None`, fall back to email once.
  - **A failure Meta reports later** (a `failed` status webhook after Sent) is handled as a
    permanent failure at send time: with `channel=None` and email consent, the log moves back to
    Queued with `fell_back` and `channel` email, and the email goes out from the same log, under
    the same key. Otherwise the log is Failed.
- **Dead-letter list:** when a log ends Failed, the clinic's Clinic Admins get one Notification
  Log per failure, saying "A message could not be delivered" with a link to the log. The Clinic
  Admin workspace shows "Failed messages", a list of the clinic's Failed logs. "Retry" there
  reuses the log (new attempts, same key).

## 2. Templates

- **Owned by clinic_network** in a code registry, `clinic_network/messaging/templates.py`. A
  clinical app can't add one; it asks the platform (ADR-005 Consequences).
- **Each entry has:** name, purpose, variables (ordered), WhatsApp category (`utility`),
  WhatsApp buttons (quick replies, each with a label per language and an action id), and the email
  subject and body (Jinja, variables only).
- **Rule (spec 8):** template text carries no diagnosis, scale name, medication or clinical
  detail. A test fails if any registered text contains a word from a deny-list (diagnosis, PHQ,
  GAD, medication, ...).
- **No variable is a credential (review M7).** A link in a template (`checkin_link`,
  `rebook_link`, the join link in `where`) never signs anyone in or admits them by itself: it
  points to a page where the client signs in with a code (A8), or to a meeting the therapist admits
  from a waiting room (A7 checks this for the video provider). B1 and A7 follow this rule.
- **WhatsApp copies (review M5).** Meta templates belong to one WhatsApp Business Account, and
  frappe_whatsapp's `WhatsApp Templates.template_name` is unique on the site. So when a clinic
  connects WhatsApp, the platform creates one row per registered template and language with:
  - `template_name` = `<registry name>_<clinic code>_<language>`, unique on the site, which
    upstream's `after_insert` submits to Meta (the clinic code is the Company's abbreviation,
    lowercased);
  - Custom Fields `company` and `clinic_template` (the registry name);
  - `sample_values` and `field_names` set from the registry's variables, in order, so upstream
    builds the parameters at all (review H1).

  `send()` looks a row up by `(company, clinic_template, language)`, never by name. The creation
  job runs inside `cross_clinic` and is safe to run again: it skips rows that exist, and when Meta
  answers that the template already exists, it imports it with upstream's `fetch`.
- `send()` treats a template that isn't yet approved in that account as `no_channel` for
  WhatsApp, and falls back to email.

### Launch templates (English)

| Name | Purpose | Variables | Buttons |
| --- | --- | --- | --- |
| `session_reminder_24h` | reminder | `client_first_name`, `therapist_name`, `session_date`, `session_time`, `where` | Confirm (`confirm`), Reschedule (`reschedule`) |
| `session_reminder_1h` | reminder | `client_first_name`, `therapist_name`, `session_time`, `where` | None |
| `booking_request_received` | booking | `client_first_name`, `therapist_name`, `booking_reference` | None |
| `booking_confirmed` | booking | `client_first_name`, `therapist_name`, `session_date`, `session_time`, `where` | Reschedule (`reschedule`) |
| `checkin_due` | checkin | `client_first_name`, `therapist_name`, `checkin_link` | None |
| `missed_session_followup` | followup | `client_first_name`, `therapist_name`, `rebook_link` | None |

- **`where`** is "Online" with the join link, or the location's name.
- **`booking_reference`** has one owner: A2 generates it (a short code, unique per clinic), and
  A6 matches it. To the receiver it is an untrusted hint.
- **`account` templates** (sign-in codes, receipts) are email-only. A8 adds them, for example
  `sign_in_code`.
- **More languages:** each is a new row per language, chosen from the recipient's language, with
  English as the fallback.

## 3. Consent

The semantics are ADR-005 §5. This section covers what clinic_network itself holds.

- **The hook:** `clinic_messaging_consent`, called as
  `fn(to: tuple[str, str], channel: str, purpose: str) -> bool | None`.
  - Any False refuses.
  - Otherwise any True allows.
  - All None falls back to the recipient's own channel field.
- **The fallback:**
  - Patient: the custom field `communication_channels`, a Table MultiSelect of `whatsapp`,
    `email`, `sms`, set at booking. Empty means no consent.
  - An app recipient kind: the `channels` its recipient function returns.
- **`followup`:** the fallback never allows it. Only a hook's True does (an explicit POPIA
  opt-in).
- **`account`** (internal) isn't consent-gated: the person asked for the message themselves.
- **Recorded reason:** a refused send records `no_consent:<channel>`. It doesn't record which
  app refused.

## 4. Inbound

clinic_network replaces frappe_whatsapp's webhook rather than wrapping it. The reasons are in
research.md: no signature check, raw payloads stored, public media.

- **The URL Meta is given:** `/api/method/clinic_network.messaging.webhook.receive`.
- **Upstream's URL** is overridden to the same function
  (`override_whitelisted_methods["frappe_whatsapp.utils.webhook.webhook"] =
  "clinic_network.messaging.webhook.receive"`), so it can't reach upstream's handler.
- **GET:** Meta's verification. `hub.verify_token` must equal the platform's verify token, in
  **Clinic Messaging Settings** (new, single, `platform`, Password fields: verify token, app
  secret).
- **POST:**
  1. **Signature:** the raw body must match `X-Hub-Signature-256`, an HMAC-SHA256 under the
     platform Meta app secret, compared in constant time. Anything else gets 403, and nothing is
     stored.
  2. **Every event on its own (review M1).** The receiver iterates every `entry`, every `change`,
     and every `message` and `status` in it, and resolves the clinic for each one. It never uses
     only the first, and never resolves once per request.
  3. **The clinic comes from the payload, never the request domain:**
     - messages and statuses: `value.metadata.phone_number_id` → the active WhatsApp Account →
       its `company`;
     - statuses also need the stored Clinic Message Log (by `provider_message_id`) to belong to
       that company. A mismatch is dropped and counted;
     - template statuses: `message_template_id` → WhatsApp Templates → `company`, checked against
       `entry.id` = the account's `business_id`.

     An event that resolves to no clinic is dropped, with a counter in the platform's Error Log
     (no payload). The receiver never calls upstream's `get_whatsapp_account`, which falls back to
     a site-wide default account (review L2).
  4. **Idempotency (review M2):**
     - a client message is recorded first in **Clinic Inbound Message** (new, `direct`), whose
       `(company, wamid)` has a unique index. A duplicate-entry error means "already stored", and
       the event is skipped;
     - a status that is not ahead of the stored one is ignored (statuses only move forward).
  5. **What is stored:**
     - **Clinic Inbound Message:** `company`, `wamid`, `from_number`, `reply_to` (the context
       `wamid`), `kind` (`button`, `text`, `other`), the button's action id, the text encrypted
       with `api.encrypt(…, company)` (a client may disclose a crisis in it: it is client-written
       data, review M4), `log`, `patient`, `handled`.
     - **One `WhatsApp Message`** (type Incoming), stamped with `company`, holding the number,
       `message_id`, the content type and no text, so upstream's DocType keeps the thread without
       the content.
     - Media isn't downloaded: the row records the type only ("image received").
     - No raw payload is stored anywhere.
  6. **Status events** update the Clinic Message Log, and the outbound `WhatsApp Message` status
     field only: `sent`, `delivered`, `read`, `failed` (with Meta's error code), each with its
     timestamp. A `failed` after Sent triggers the fallback in section 1. Acceptance is within 1
     minute.
  7. **The answer:** 200 for stored events, duplicates and events that resolve to no clinic, so
     Meta doesn't retry what can't succeed. Non-2xx only for a transient error (a lock timeout,
     the database away), so Meta retries.
- **Binding a reply to its log (review L7).** `log` is set only when the reply's context `wamid`
  names a Clinic Message Log of the same company whose `recipient_number` equals `from_number`.
  Otherwise it is None. Button payloads are upstream's static button labels (frappe_whatsapp
  sends no per-message payload, review H1): the action id comes from mapping the label back
  through the registry, for the log's template and language.
- **Handing events to apps (review M2):** after the commit, the receiver enqueues one job per
  stored message. The job runs as class `all` inside `cross_clinic("inbound message")`, calls the
  `clinic_messaging_inbound` hooks, each as `fn(company: str, event: dict) -> bool`, and marks
  the message `handled` when one returns True. It has its own retries, so a failing hook never
  loses the event.

  `event` has:
  - `kind`: `button`, `text` or `other`;
  - `message`: the Clinic Inbound Message name;
  - `from_number` (E.164);
  - `patient`: the clinic's Patient with that mobile, or None if there are none or several;
  - `action`: the button's action id, for example `confirm`;
  - `log`: the Clinic Message Log it replies to, as bound above, or None;
  - `reference`: that log's `(reference_doctype, reference_name)`, or None;
  - `booking_reference`: a booking reference found in the text, if any (an untrusted hint).

  Hooks trust only `company` and the names the receiver resolved, never anything else from the
  payload.
- **Unhandled events:** if no hook returns True, the clinic's practitioners and Clinic Admins get
  a Notification Log, "New WhatsApp message from <client or number>". Its link opens a
  clinic_network page that shows one Clinic Inbound Message, decrypted, to the clinic's
  practitioners and Clinic Admins only. Clinic roles get no permission on upstream's WhatsApp
  Message (review M4). Text is never copied into a clinical record (Change 3).

## 5. Providers

The interface is `clinic_network/messaging/providers/`:

```python
class Provider:
	channel: str
	def available(self, company, recipient: dict) -> bool: ...  # recipient: the resolved contact fields
	def deliver(self, log, rendered) -> str: ...  # provider message id; raises TemporaryError / PermanentError
```

- **WhatsApp (review H1):**
  - Inserts an Outgoing `WhatsApp Message` with `message_type` Template, the clinic's
    `whatsapp_account`, the template row from section 2, and `body_param` set to a JSON object of
    the registered variables in order. `reference_doctype` / `reference_name` stay empty, so
    upstream never reads record fields.
  - Sets `doc.flags.clinic_send` before inserting (section 6, "Only `send()` reaches Meta").
  - frappe_whatsapp posts it to the Graph API in its `before_insert`, and stores the `wamid`.
  - After the insert, the provider blanks `body_param` and `template_parameters` on the row.
  - Runs inside `api.cross_clinic("messaging delivery")`: the job runs as Administrator, and the
    WhatsApp Message is stamped with the log's company.
- **Email (review M7):**
  - `frappe.sendmail(..., now=True)` inside the delivery job, so Sent means the SMTP server
    accepted it. An SMTP error is a temporary or permanent failure like any other.
  - It sends from the clinic's Email Account when one is set, otherwise from the platform's
    default sender, with the clinic's name as the display name.
  - The Email Queue name is the provider message id. The body is redacted on Sent and on Error.
- **Mock:**
  - Records deliveries in memory. Its failure modes can be set: temporary, permanent, timeout,
    late failure, or WhatsApp unavailable.
  - Unit and isolation tests use Mock. `frappe.flags.in_test` refuses the real providers' HTTP,
    except in the contract test below.
- **Contract test for the real WhatsApp provider:** it runs the WhatsApp provider against
  frappe_whatsapp at the pinned commit with only the HTTP call (`make_post_request`) patched. It
  asserts the Graph payload (template name, language, parameters in order), that no reference
  record is loaded, and that the stored row keeps no values.

## 6. frappe_whatsapp on a clinic site

- **Pin:** a `master` commit, `08bc1f6af` or newer, since `v1.0.11` has no WhatsApp Account
  (research.md). It is listed in `.github/upstream-pins.env`, and the nightly job uses `master`'s
  head.
- **Classification:** every frappe_whatsapp DocType goes in `hooks_parts/messaging.py` with the
  scopes in research.md. Each `direct` one gets the `company` Custom Field.
  - The classification test fails on any unclassified DocType.
  - The isolation suite covers WhatsApp Account, WhatsApp Message, WhatsApp Templates, Clinic
    Message Log and Clinic Inbound Message, with two clinics.
  - **WhatsApp Profiles** is `platform` (review L3). Upstream makes one row per number on every
    message; clinic_network never sets `profile_name`, and a test checks the rows hold the number
    only.
- **Only `send()` reaches Meta (review H2).** frappe_whatsapp calls Meta in the WhatsApp
  Message controller's `before_insert`, before any `doc_events` hook runs, so hooks can't stop a
  send.
  - `override_doctype_class["WhatsApp Message"]` is a subclass (rule 6) whose `before_insert`
    refuses an Outgoing message unless `self.flags.clinic_send` is set, and only then calls
    `super().before_insert()`. Only the WhatsApp provider sets the flag; REST, Desk and Data
    Import can't set a document flag.
  - The test is at the HTTP layer: for each route below, no Graph call is made.
- **Closed upstream methods.** Every frappe_whatsapp whitelisted method (research.md, "Other
  surfaces") is refused by the request guard for everyone but class `all`, platform users
  included, as Frappe Flow is closed (`tenancy.py`). That matches ADR-005 §1: a platform user can't
  send.
  - The webhook's overridden name is exempt by name, not by package.
  - The Guest `handle_flow_request` can't be closed by the request guard, which returns early for
    Guests (review M3). It is overridden with `override_whitelisted_methods` to a function that
    refuses, the same mechanism as the webhook.
  - Document methods (`WhatsAppAccount.subscribe_app`, the WhatsApp Flow methods including
    `send_test`) arrive through `run_doc_method` and are refused the same way.
  - A test lists the whitelisted methods at the pinned commit and fails on any new one, so each
    is decided.
  - The Script Report "Bulk WhatsApp Status" stays closed (not in `clinic_safe_reports`), and the
    role "WhatsApp Manager" joins the roles a clinic member may not hold.
- **Other senders' records.** On a site that hosts clinics, inserting a WhatsApp Notification,
  a Bulk WhatsApp Message or a WhatsApp Flow is refused, and so is any save that enables one.
  Data Import goes through insert. An `after_migrate` check logs any enabled row. Upstream's
  wildcard `doc_events["*"]` then sends nothing, but still costs one query per hooked event
  (review L4); accepted, with an upstream PR to read its cache as a follow-up (rule 1).
- **Default accounts (review L2).** A WhatsApp Account may not set `is_default_incoming` or
  `is_default_outgoing` on a site that hosts clinics, since upstream falls back to the default
  for any row that names no account. A validate hook refuses both, with a test.
- **Number onboarding:** Meta Embedded Signup, through Lumen as a Tech Provider or through a
  partner (change spec, open question 1). The result is one WhatsApp Account per clinic,
  `company` set, created by the platform. Clinic members never see the token.

## 7. Acceptance (from Change 3, made testable)

- [ ] **Consent:** with the hook allowing WhatsApp, `send()` delivers through Mock, and the log
  reaches Sent. With it refusing, the log is Skipped with `no_consent:whatsapp`, and the Mock
  saw nothing.
- [ ] **The real provider:** the contract test in section 5 passes.
- [ ] **Statuses:** a signed status event moves the log to Delivered and then Read. An unsigned
  or wrongly signed POST gets 403 and stores nothing. One POST carrying events for two clinics
  updates each clinic's log, and a status whose log belongs to another clinic changes nothing.
- [ ] **A late failure:** a webhook `failed` after Sent sends one email from the same log and no
  second WhatsApp, and the reminder job running again sends nothing.
- [ ] **Redelivery:** the same message delivered twice, also concurrently, stores one Clinic
  Inbound Message and runs the app hooks once. A hook that raises is retried by its job.
- [ ] **Isolation:** clinic A can't read clinic B's Clinic Message Log, Clinic Inbound Message,
  WhatsApp Message, WhatsApp Templates or WhatsApp Account.
- [ ] **No send around `send()`:** an Outgoing WhatsApp Message inserted through REST or Desk, a
  Bulk WhatsApp Message, a WhatsApp Notification and `send_template` all make no Graph call, for a
  clinic member, a platform user and a System Manager alike. No frappe_whatsapp method is callable
  by a clinic member or a platform user; the Guest flow endpoint refuses.
- [ ] **Features and lifecycle:** a Profile clinic's `reminder` send is Skipped with
  `feature_off:reminders`. A Suspended clinic's is Skipped with `lifecycle:Suspended`, and its log
  row is still written.
- [ ] **Who may send:** a platform user's or a Guest's `send()` raises `PermissionError`; a member
  naming another clinic raises it too.
- [ ] **Idempotency:** two concurrent calls with one key make one log, and a Failed log keeps its
  key: a second call with it returns the Failed log and sends nothing.
- [ ] **Templates:** none contains a deny-listed clinical word, and none has a variable that signs
  anyone in.
- [ ] **No message content in logs:** with developer mode off, after a final status, no Clinic
  Message Log, WhatsApp Message, WhatsApp Notification Log, Error Log, RQ job or Email Queue row
  holds a template value; no raw payload is stored. The only text kept is a client's own inbound
  text, encrypted.

## 8. For a person to decide

1. **Sign-in codes by email only at launch.** This changes Change 7's acceptance ("a client
   signs in with a WhatsApp code on a phone"). A WhatsApp code needs an `authentication` template
   and the provider's blanking of the stored row (section 5), which this contract makes possible.
   Proposed: email only at launch, WhatsApp codes after the security review of A8.
2. **Crisis instructions on an unhandled inbound message.** Whether an unhandled message also
   sends the client the clinic's crisis instructions (spec 9), as an automatic reply. Proposed:
   yes, one `account`-like utility template per clinic, at most once a day per number; it needs
   clinical sign-off of the wording.
3. **The onboarding route** (change spec, open question 1). Sections 4 and 5 assume the Tech
   Provider route.
4. **A WhatsApp send that times out** is not retried (risk: a missed reminder) rather than retried
   (risk: a duplicate). Proposed as written; a person may prefer the retry for reminders.
