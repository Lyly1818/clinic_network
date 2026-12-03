# Contract: messaging (`send()`, templates, inbound, WhatsApp)

- **Status:** proposed, 2026-12-03. This is Wave 4's second step. A3 (`036-messaging`) builds it,
  and A7 reminders and B1 check-ins build on it.
- **Sources:**
  - The Solo Therapist Change Spec: Change 3 and Change 4, plus Change 7 for `account` messages.
  - [spec](../../../docs/spec.md) section 8.
  - [ADR-005](../../../docs/adr/0005-api-features-and-send.md): `api.send` and `api.has_feature`.
  - [research.md](../research.md): what frappe_whatsapp does at the pinned commit.

**Precedence:** ADR-005 decides the public function and who may call it. This contract decides
everything behind it, plus the hooks clinical apps implement. Where the two disagree, ADR-005 wins
until it is amended.

## 1. `send()` behaviour

The signature, the access-class rule, the order of checks and the content rule are ADR-005's
(revised after its review):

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
  `clinic_network.messaging.send_account(company, to, template, context)` is the internal twin
  for `account`: sign-in codes and receipts. It uses no consent gate, asks lifecycle capability
  `sign_in`, uses email only, and stores no value (section 1, "Values").
- **The delivery job** gets only the log's name. It runs as Administrator inside
  `cross_clinic("messaging delivery")`, and re-checks lifecycle and consent before each attempt.

### Clinic Message Log (new DocType, `direct`)

| Field | Type | Notes |
| --- | --- | --- |
| `company` | Link Company | Stamped; immutable |
| `recipient_doctype`, `recipient` | Link DocType, Dynamic Link | From `to` |
| `purpose` | Select | reminder, booking, checkin, followup, account |
| `template` | Data | A registered template name (section 2) |
| `variables` | Small Text | The context **keys**, comma-separated |
| `values_encrypted` | Long Text | The context values as JSON, encrypted with `api.encrypt(…, company)`. Cleared when the status becomes final (Sent, Delivered, Read, Failed, Skipped). Never set for `account` |
| `channel` | Select | whatsapp, email (set when a channel is chosen) |
| `status` | Select | Queued, Sent, Delivered, Read, Failed, Skipped |
| `reason` | Data | Why it was Skipped or Failed: `lifecycle:<status>`, `feature_off:<feature>`, `no_consent:<channel>`, `no_channel`, `provider_error`, ... |
| `attempts` | Int | 0 to 3 |
| `next_attempt_at` | Datetime | |
| `provider_message_id` | Data | WhatsApp `wamid`, or the Email Queue name |
| `reference_doctype`, `reference_name` | Link DocType, Dynamic Link | From `reference` |
| `key` | Data | Unique index on (`company`, `key`). Set to NULL when the log becomes Failed, so the key can be retried. A Skipped log keeps it |
| `error` | Small Text | The provider's error code and short text. No message content |
| `sent_at`, `delivered_at`, `read_at`, `failed_at` | Datetime | |

- **Permissions:** Clinic Admin may read their clinic's logs; nobody may write them through the
  desk.
  - Rows are written only by `send()`, delivery and the webhook, as class `all`.
  - So suspension enforcement can't refuse the row that records a refusal. Clinic Message Log is
    listed in the suspension exemptions, with a test.

**Values:** the context values exist only in `values_encrypted` until the log is final, and in
what the provider keeps:

- WhatsApp Message's template parameters, which are `direct`, read like any clinic record.
- The email body, which is redacted from Email Queue once the email is sent.

The job catches its own exceptions and records only the log name, the error class and the
provider's error code. That way Frappe's job error log never holds the arguments.
- **Status moves forward only:** Queued → Sent → Delivered → Read. Any state before Read may move
  to Failed. Skipped is final.

### Delivery, retries and the dead-letter list

- **Channel choice:**
  - `channel=None`: WhatsApp when the clinic has an active WhatsApp Account, the client has a
    WhatsApp number (`Patient.mobile`, normalised to E.164 with the clinic's country code), and
    consent allows WhatsApp. Otherwise email, when `Patient.email` is set and consent allows
    email. Otherwise Skipped with `no_channel`.
  - `channel` given: only that channel is tried.
- **Failures:**
  - **Temporary** (timeouts, HTTP 5xx, Meta rate limits): retried after 1, 5 and then 30 minutes,
    3 attempts in all.
  - **Permanent** (an invalid number, a template not approved, a user who blocked the business):
    no retry. With `channel=None`, fall back to email once.
- **Dead-letter list:** after the last attempt the log is Failed, and the clinic's Clinic Admins
  get one Notification Log per failure, saying "A message could not be delivered" with a link to
  the log. The Clinic Admin workspace shows "Failed messages", a list of the clinic's Failed logs.

## 2. Templates

- **Owned by clinic_network** in a code registry, `clinic_network/messaging/templates.py`. A
  clinical app can't add one; it asks the platform (ADR-005 Consequences).
- **Each entry has:** name, purpose, variables (ordered), WhatsApp category (`utility`),
  WhatsApp buttons (quick replies, each with an action id), and the email subject and body
  (Jinja, variables only).
- **Rule (spec 8):** template text carries no diagnosis, scale name, medication or clinical
  detail. A test fails if any registered text contains a word from a deny-list (diagnosis, PHQ,
  GAD, medication, ...).
- **WhatsApp copies:** Meta templates belong to one WhatsApp Business Account. When a clinic
  connects WhatsApp, the platform creates each registered template in that clinic's account
  under the same name and language, and records it as a `WhatsApp Templates` row with
  `whatsapp_account` and `company`.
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

clinic_network replaces frappe_whatsapp's webhook rather than wrapping it:
`override_whitelisted_methods["frappe_whatsapp.utils.webhook.webhook"] =
"clinic_network.messaging.webhook.receive"`. The reasons are in research.md: no signature check,
raw payloads stored, public media. Meta is configured with that URL, and upstream's handler is
never reached.

- **GET:** Meta's verification. `hub.verify_token` must equal the platform's verify token, in
  **Clinic Messaging Settings** (new, single, `platform`, Password fields).
- **POST:**
  1. **Signature:** the raw body must match `X-Hub-Signature-256`, an HMAC-SHA256 under the
     platform Meta app secret, compared in constant time. Anything else gets 403, and nothing is
     stored.
  2. **The clinic comes from the payload, never the request domain:**
     - messages: `metadata.phone_number_id` → the active WhatsApp Account → its `company`;
     - message statuses: the status `id` (a `wamid`) → the Clinic Message Log or WhatsApp Message
       with that id → its `company`;
     - template statuses: `message_template_id` → WhatsApp Templates → `company`.

     An event that resolves to no clinic is dropped, with a counter in the platform's Error Log
     (no payload).
  3. **Idempotency:**
     - a message whose `id` is already stored is ignored;
     - a status that is not ahead of the stored one is ignored (statuses only move forward).
  4. **What is stored:**
     - one `WhatsApp Message` (type Incoming) per client message, stamped with `company`:
       number, `message_id`, `reply_to_message_id`, content type, text for `text`, and the
       button title for `button` / `interactive`.
     - Media isn't downloaded: the row records the type only ("image received").
     - No raw payload is stored anywhere.
  5. **Status events** update the outbound `WhatsApp Message` and the Clinic Message Log:
     `sent`, `delivered`, `read`, `failed` (with Meta's error code), each with its timestamp.
     Delivery and read receipts reach the log as soon as Meta posts them; acceptance is within
     1 minute.
- **Handing events to apps:** after storing, the receiver calls the `clinic_messaging_inbound`
  hooks, each as `fn(company: str, event: dict) -> bool`. True means handled.

  `event` has:
  - `kind`: `button`, `text` or `other`;
  - `message`: the WhatsApp Message name;
  - `from_number` (E.164);
  - `patient`: the clinic's Patient with that mobile, or None if there are none or several;
  - `action`: the button's action id, for example `confirm`;
  - `log`: the Clinic Message Log it replies to, from the reply's context `wamid` or the button
    payload;
  - `reference`: that log's `(reference_doctype, reference_name)`;
  - `booking_reference`: a booking reference found in the text, if any.

  Button payloads are sent as `"<log name>:<action id>"`, so a reply maps to its log even
  without context.
- **Unhandled events:** if no hook returns True, the clinic's practitioners and Clinic Admins get
  a Notification Log, "New WhatsApp message from <client or number>", with a link to the message.
  Text is never copied into a clinical record (Change 3).

## 5. Providers

The interface is `clinic_network/messaging/providers/`:

```python
class Provider:
	channel: str
	def available(self, company, recipient: dict) -> bool: ...  # recipient: the resolved contact fields
	def deliver(self, log, rendered) -> str: ...  # provider message id; raises TemporaryError / PermanentError
```

- **WhatsApp:**
  - Inserts an Outgoing `WhatsApp Message` with `message_type` Template, the clinic's
    `whatsapp_account`, `template`, and `template_parameters` in the template's variable order.
  - frappe_whatsapp posts it to the Graph API. `reference_doctype` / `reference_name` are left
    empty, so upstream never reads record fields.
  - Runs inside `api.cross_clinic("messaging delivery")`: the job runs as Administrator, and the
    WhatsApp Message is stamped with the log's company.
- **Email:**
  - `frappe.sendmail` with the template's subject and body.
  - It sends from the clinic's Email Account when one is set, otherwise from the platform's
    default sender, with the clinic's name as the display name.
  - The Email Queue name is the provider message id.
- **Mock:**
  - Records deliveries in memory. Its failure modes can be set: temporary, permanent, or
    WhatsApp unavailable.
  - CI and tests use only Mock. `frappe.flags.in_test` refuses the real providers.

## 6. frappe_whatsapp on a clinic site

- **Pin:** a `master` commit, `08bc1f6af` or newer, since `v1.0.11` has no WhatsApp Account
  (research.md). It is listed in `.github/upstream-pins.env`, and the nightly job uses `master`'s
  head.
- **Classification:** every frappe_whatsapp DocType goes in `hooks_parts/messaging.py` with the
  scopes in research.md. Each `direct` one gets the `company` Custom Field.
  - The classification test fails on any unclassified DocType.
  - The isolation suite covers WhatsApp Account, WhatsApp Message, WhatsApp Templates and Clinic
    Message Log, with two clinics.
- **Closed to clinic members:** every frappe_whatsapp whitelisted method (research.md, "Other
  surfaces").
  - The request guard refuses them for anyone but platform users and Administrator.
  - The guest `handle_flow_request` is refused for everyone, because Flows are unused.
  - A test lists the whitelisted methods at the pinned commit and fails on any new one, so each
    is decided.
- **WhatsApp Notification rules:** none on a clinic site. They would send around `send()`'s
  consent and log. A WhatsApp Notification may not be inserted while the site hosts clinics.
  frappe_whatsapp's wildcard hook then has nothing to run.
- **Number onboarding:** Meta Embedded Signup, through Lumen as a Tech Provider or through a
  partner (change spec, open question 1). The result is one WhatsApp Account per clinic,
  `company` set, created by the platform. Clinic members never see the token.

## 7. Acceptance (from Change 3, made testable)

- [ ] **Consent:** with the hook allowing WhatsApp, `send()` delivers through Mock, and the log
  reaches Sent. With it refusing, the log is Skipped with `no_consent:whatsapp`, and the Mock
  saw nothing.
- [ ] **Statuses:** a signed status event moves the log to Delivered and then Read. An unsigned
  or wrongly signed POST gets 403 and stores nothing.
- [ ] **Redelivery:** the same message delivered twice stores one WhatsApp Message.
- [ ] **Isolation:** clinic A can't read clinic B's Clinic Message Log, WhatsApp Message,
  WhatsApp Templates or WhatsApp Account, and can't call any frappe_whatsapp method.
- [ ] **Features and lifecycle:** a Profile clinic's `reminder` send is Skipped with
  `feature_off:reminders`. A Suspended clinic's is Skipped with `lifecycle:Suspended`, and its log
  row is still written.
- [ ] **Who may send:** a platform user's or a Guest's `send()` raises `PermissionError`; a member
  naming another clinic raises it too.
- [ ] **Idempotency:** two concurrent calls with one key make one log, and a Failed log frees its
  key.
- [ ] **Templates:** none contains a deny-listed clinical word.
- [ ] **No message content in logs:** after a final status, no Clinic Message Log, Error Log, RQ
  job or Email Queue row holds a template value; no raw payload is stored. The only text kept is
  the provider's WhatsApp Message row and a client's own inbound text.
