# A3c: the WhatsApp webhook, statuses and inbound messages (`036-messaging`)

Source: change spec "Lumen Solo Therapist Pivot", Change 3 and card A3; spec 8 (messaging).
Implements the [messaging contract](contracts/messaging.md) §4 (inbound) and the late failure of
§1 ("A failure Meta reports later"). A3a ([spec-a3a.md](spec-a3a.md)) shipped `api.send`, the log,
email and Mock; A3b ([spec-a3b.md](spec-a3b.md)) frappe_whatsapp, the copies and the provider.

## What A3c delivers

- **Clinic Messaging Settings** (new single DocType, `platform`, System Manager only): `verify_token`
  and `app_secret` (Password fields), the Lumen Meta app's (Tech Provider route, decision 3).
- **The receiver**, `clinic_network.messaging.webhook.receive`, a Guest endpoint for GET and POST.
  - **GET** (Meta's verification): `hub.mode` is `subscribe` and `hub.verify_token` equals the
    settings' token (constant-time). The answer is `hub.challenge`, as plain text, and only when it
    is digits. Anything else is 403.
  - **POST:**
    1. **Signature first.** `X-Hub-Signature-256` must be `sha256=` and the HMAC-SHA256 of the raw
       body under the app secret, compared in constant time. Otherwise 403, and nothing is read
       or stored. No app secret set: every POST is 403.
    2. **Every event on its own:** every `entry`, every `change`, every `message` and `status`.
       Each event is handled in its own savepoint.
    3. **The clinic comes from the payload**, never the request's host:
       - messages and statuses: `metadata.phone_number_id` → the one Active WhatsApp Account with
         that `phone_id` → its `company`, a clinic; and `entry.id` must be the account's
         `business_id`. A clinic whose lifecycle doesn't allow `read` (Cancelled, Archived) gets
         nothing;
       - a status also needs its Clinic Message Log (by `provider_message_id`) to be that
         company's;
       - template statuses: `message_template_id` → WhatsApp Templates (`id`) → its account, whose
         `business_id` must be `entry.id`.
       Upstream's `get_whatsapp_account` (which falls back to a default account) is never called.
    4. **Dropped events** (no clinic, another clinic's log, an unknown message, a malformed event)
       are counted. One Error Log per request lists the counts, never the payload.
    5. **The answer:** 200 for stored events, duplicates and dropped ones. 503 (everything rolled
       back, so Meta retries the whole POST, which is safe: see idempotency) for a transient error
       (a deadlock, a lock timeout, the database away) and for a status whose message isn't known
       *yet*: the clinic has a WhatsApp log in flight to that status's number (`recipient_id`),
       whose `wamid` is committed a moment after Meta's answer. Only that number's send: another
       one in flight doesn't hold up the POST's other events (review M1).
- **Statuses** (contract §4.6) update the Clinic Message Log and the outbound WhatsApp Message's
  `status` only, and only forward: Sent → Delivered → Read, each with its time (Meta's
  timestamp). A log that went to email (a fallback) ignores its old WhatsApp statuses. Delivered
  and Read are final, so the values go (contract §1).
- **A late failure** (`failed` after Sent, contract §1): with `channel=None`, the values still
  kept, email available and consented, the log goes back to Queued with `fell_back` and channel
  email, and the email goes out from the same log, under the same key (A3a's fallback). Otherwise
  the log is Failed (`provider_error`, Meta's code and title), and the clinic's admins are told
  (the dead-letter list). A `failed` after Delivered, or after Read, is ignored.
- **Template statuses** set WhatsApp Templates `status` (without saving the row: upstream's
  `validate` posts the template to Meta again). A copy that is `MISMATCH` (A3b) keeps it until the
  hourly read finds its text right.
- **Clinic Inbound Message** (new, `direct`): `company`, `wamid` (unique with `company`),
  `whatsapp_account`, `received_at`, `from_number` (E.164), `reply_to` (the context `wamid`),
  `kind` (`button`, `text`, `other`), `content_type`, `action`, `text_encrypted`
  (`api.encrypt(…, company)`: a client may disclose a crisis; review M4), `log`, `patient`, and
  the hand-off state (`processed`, `handled`, `attempts`, `next_attempt_at`). Written by the
  receiver and its job only (like the log). Clinic Admin may read and delete it (an erasure finds
  it through `patient`; the text field is hidden and holds ciphertext); nobody else.
  - **Idempotency:** the unique `(company, wamid)` index; a duplicate entry means "already
    stored", and the event is skipped (also when two deliveries race).
  - **One WhatsApp Message** (Incoming) per stored message: the account, `company`, the number,
    `message_id`, the content type, the reply's context, and no text. Custom Field
    `clinic_inbound_message` ties it to its Clinic Inbound Message, which deletes it.
  - **Not stored:** the profile name, media (the type only), the raw payload.
- **Binding a reply to its log** (review L7): `log` is set only when the context `wamid` names a
  Clinic Message Log of the same company whose `recipient_number` is `from_number`. A button's
  label maps back to its action id through that log's template and language; with no log, there
  is no action.
- **`patient`:** the clinic's one Patient whose mobile normalises to `from_number`; None when
  none or several. (Spec 048: found by the indexed `Patient.mobile_e164`.)
- **The hand-off** (contract §4, review M2): after the commit, one job per stored message
  (`clinic_network.messaging.inbound.process`), as Administrator inside
  `cross_clinic("inbound message")`, under the row's lock. It calls the `clinic_messaging_inbound`
  hooks, `fn(company, event) -> bool`, in order, until one returns True (`handled`). Each attempt
  is counted, and the next one scheduled, in its own commit before any hook runs (review M2), so a
  job that fails anywhere, dies or times out has used it. A failed attempt is rolled back whole
  (its after-commit work too; review L2) and retried after 1, 5 and 30 minutes (4 attempts); then
  the message is treated as unhandled. The minute job also picks up a message whose job was lost.
  Hooks must not commit.
  `event`: `kind`, `message`, `from_number`, `patient`, `action`, `log`, `reference` (the log's
  reference pair), `booking_reference` (a booking reference in the text, `LM-` and six hex digits,
  upper-cased: an untrusted hint).
- **Unhandled messages:** the clinic's practitioners (role Physician) and Clinic Admins who are
  staff of that clinic only get a Notification Log, "New WhatsApp message from <client or
  number>", linking to `/clinic-inbound-message?name=…`. That page shows one message, decrypted,
  to the clinic's practitioners and Clinic Admins only (staff of that one clinic, signed in).
  Nobody's role gains a permission on WhatsApp Message.
- **Deleting a log** (an erasure, a purge) clears `log` on the replies bound to it (review M3).

## Where A3c differs from the contract, and why

1. **Upstream's webhook name stays closed** (A3b's `closed`), rather than being overridden to the
   receiver: Meta is given clinic_network's URL, and the old name has no reason to work.
2. **503 for a status whose log is in flight**, so a `failed` that arrives before the `wamid` is
   committed isn't lost.
3. **`entry.id` is checked for messages and statuses too**, not only template statuses.
4. **Hooks run until one returns True**, not all of them, so two apps don't both act on one
   message.
5. **The crisis auto-reply** (decision 2) isn't built: an unhandled message only notifies the
   clinic. Decision 2 stays open.
6. **A `failed` after Delivered is ignored.** The contract lets any state before Read move to
   Failed; but Meta has said the message arrived, the values are gone (Delivered is final), and an
   email could only repeat it.

## Acceptance (contract §7, the parts in A3c)

- [ ] GET: the right token gets the challenge as text; a wrong or missing token, or a challenge
      that isn't digits, gets 403.
- [ ] An unsigned or wrongly signed POST, or any POST without an app secret set, gets 403 and
      stores nothing.
- [ ] A signed status event moves the log to Delivered and then Read; values go at Delivered; an
      older status changes nothing; the outbound WhatsApp Message's status follows.
- [ ] One POST carrying events for two clinics updates each clinic's log; a status whose log
      belongs to another clinic, or whose `entry.id` isn't the account's, changes nothing.
- [ ] A late `failed`: one email from the same log, no second WhatsApp, and the same send with the
      same key sends nothing; without email consent, or with `channel` given, the log is Failed
      and the admins are told.
- [ ] A status for an unknown `wamid` while the clinic has a WhatsApp log in flight to that
      number gets 503 and stores nothing; with none in flight, or one to another number, it is
      dropped (200).
- [ ] Redelivery, also concurrent: one Clinic Inbound Message, one WhatsApp Message, the hooks run
      once. A hook that raises, or any other failure of the job, uses an attempt; after the last
      the message is unhandled.
- [ ] A reply binds to its log only with the same company and number; the button label maps to
      the action; a booking reference in the text is passed on.
- [ ] Unhandled: the clinic's practitioners and admins are told; the page shows the text to them
      and refuses another clinic's staff, a member of two clinics, a client and a Guest.
- [ ] No raw payload, profile name or plain text is stored anywhere (Clinic Inbound Message,
      WhatsApp Message, WhatsApp Notification Log, Error Log); the text is in `text_encrypted`
      only.
- [ ] Isolation: clinic A can't read clinic B's Clinic Inbound Message.
- [ ] Template status events set the copy's status, keep `MISMATCH`, and check the account.

## For a person

- **Decision 2 (crisis auto-reply)** is open: unhandled messages notify the clinic only. Building
  it needs a per-clinic template and clinical sign-off of the wording.
- **Decision 3 (onboarding route):** the receiver assumes one Lumen Meta app (Tech Provider), one
  app secret and one verify token for the platform. A partner such as 360dialog reopens it.
- **Permission and tenancy changes:** a new Guest endpoint (signature-checked); the new DocTypes'
  permissions (Clinic Admin reads and deletes Clinic Inbound Message; the settings are System
  Manager's); the page that shows a client's text to a clinic's practitioners and admins; the job
  that runs clinical apps' hooks as Administrator inside `cross_clinic`.
- **Unbound messages:** a message from a number that matches no patient (or several) has no
  `patient`, so a patient's erasure doesn't find it; the clinic's purge does.
- **Meta's retries:** a 503 makes Meta resend the whole POST with backoff, for up to a few days.
  A clinic whose log stays in flight for an hour gets 503s until A3a's `tidy` closes it.
- **The alert's subject names the client** ("New WhatsApp message from <client or number>", as
  the contract says), and Frappe also emails a Notification Log's subject to staff who have email
  alerts on. A neutral subject would keep the name out of mailboxes; it changes the contract's
  wording, so it's a person's call (review L4). The email's link is relative.
- **Patient matching** read the clinic's patients with a mobile for each message (review L5).
  Since spec 048 it reads the indexed `Patient.mobile_e164` instead.
