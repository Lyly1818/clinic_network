# A3b: frappe_whatsapp on a clinic site, and the WhatsApp provider (`036-messaging`)

Source: change spec "Lumen Solo Therapist Pivot", Change 3 and card A3; spec 8 (messaging).
Implements the [messaging contract](contracts/messaging.md) §2 (WhatsApp copies), §5 (the WhatsApp
provider and its contract test) and §6 (frappe_whatsapp on a clinic site). The webhook, status
events and inbound messages are A3c. A3a ([spec-a3a.md](spec-a3a.md)) shipped `api.send`, the log,
email and Mock.

## What A3b delivers

- **frappe_whatsapp is a required app**, pinned to `master` at
  `08bc1f6af2e36022d7a5f77641c8ba2ef8c16aaa` (research.md: `v1.0.11` has no WhatsApp Account).
  `required_apps` gains `frappe_whatsapp`; CI (`.github/upstream-pins.env`, `bench.sh`) installs it
  after Marley, from the pinned commit, and the nightly job uses `master`'s head. mental_health's CI
  installs it too (Lyly1818/mental_health#45), since it checks out clinic_network `main`.
- **Classification** (`hooks_parts/messaging.py`), the scopes of research.md:
  - `direct` (a `company` Custom Field): WhatsApp Account, WhatsApp Message, WhatsApp Templates,
    WhatsApp Flow, Bulk WhatsApp Message, WhatsApp Recipient List.
  - `platform`: WhatsApp Profiles (one row per number for the site, review L3), WhatsApp
    Notification, WhatsApp Notification Log, WhatsApp Settings.
  - The child tables (WhatsApp Button, WhatsApp Message Fields, WhatsApp Recipient, WhatsApp Flow
    Field, WhatsApp Flow Screen) are `via_parent` by being tables.
- **Only `send()` reaches Meta** (contract §6, review H2). `override_doctype_class["WhatsApp
  Message"]` subclasses upstream's controller: `before_insert` and `send_outgoing` refuse an
  Outgoing message unless `flags.clinic_send` is set, which only the WhatsApp provider sets. REST,
  Desk, Data Import, `send_template` and upstream's bulk retry can't set a document flag.
- **Closed upstream methods.** A request guard (`auth_hooks`) refuses every request that runs
  frappe_whatsapp code (by the name it calls, or where the called function or document method was
  written; `dispatch.runs_from`) for everyone but access class `all`, platform users included, on a
  site that hosts clinics. The two Guest endpoints, `frappe_whatsapp.utils.webhook.webhook` and
  `frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request`, are overridden
  (`override_whitelisted_methods`) with `closed`, a function that is not whitelisted, so Frappe
  refuses it for everyone (review M3); the guard also refuses a Guest any request that runs
  frappe_whatsapp code under a name it can resolve. `dispatch` now also resolves the function an
  indirect dispatcher calls: `upload_file` and the mapper (`make_mapped_doc`, `map_docs`) call the
  whitelisted function named in `method`, the link search the one in `query` (review H1). That
  closes the same gap for the Frappe Flow closure. A3c replaces the webhook's override with
  clinic_network's own endpoint. A test lists the whitelisted functions and document methods at the
  pin and fails on a new one.
- **Other senders' records.** On a site that hosts clinics, a WhatsApp Notification, a Bulk
  WhatsApp Message or a WhatsApp Flow can't be inserted, by anyone; a WhatsApp Notification can be
  saved only disabled, and the other two not at all. A Notification enabled anyway (from before,
  a restore, a direct write) sends nothing: `override_doctype_class["WhatsApp Notification"]` makes
  its send methods do nothing on such a site, and `after_migrate` disables it and logs it (review
  L5).
- **No WhatsApp Profiles rows.** Upstream keeps one per number for the site, tied to the clinic's
  account: a record that the person is a clinic's client, outside the clinic's purge and the
  client's erasure. The message subclass makes none (review M2).
- **Each WhatsApp Message names its Clinic Message Log** (Custom Field `clinic_message_log`), and
  deleting the log (an erasure, a purge) deletes it (review M2). The log is what the patient's
  export and erasure find, through its recipient.
- **WhatsApp Accounts.** On a site that hosts clinics an account names a clinic, sets neither
  `is_default_incoming` nor `is_default_outgoing` (review L2), and a clinic has at most one Active
  account. Only unrestricted users create them (the DocType grants System Manager only).
- **The role "WhatsApp Manager"** joins the roles a clinic member may not hold.
- **Per-clinic template copies** (contract §2, review M5). When a clinic's account is Active, a job
  creates one WhatsApp Templates row per registered template and language: `template_name`
  `<registry name>_<clinic code>_<account tag>_<language>` (the Company's abbreviation, lowercased,
  anything but letters and digits made `_`; the tag is six hex digits from the account's name, so
  names stay unique when codes collide or a clinic changes accounts: review M1, L2), `company`, `clinic_template` (Custom Field: the registry name),
  category `UTILITY`, the body with positional placeholders (`{{1}}` … in the order of the
  registry's variables), `sample_values` and `field_names` from the registry, and the quick-reply
  buttons. Upstream's `after_insert` submits it to Meta. The job runs inside `cross_clinic`, skips
  rows that exist, and runs on the account's save and hourly.
- **Template status.** The hourly job also reads each Active account's templates from the Graph API
  and sets the status of the clinic's rows (without saving the row: upstream's `validate` posts the
  template to Meta again on every save). A copy whose text at Meta isn't the registry's is
  `MISMATCH` and never sent (review L4). The copies are committed before the read, so a failed read
  keeps them (review L3). A3c adds the status webhook.
- **The WhatsApp provider** (`messaging/providers/whatsapp.py`, contract §5):
  - `available(company, contact, template, language)`: the clinic has an Active account, the
    copy of the template for the language is `APPROVED` in it, and the contact has a number. A
    template not yet approved is `no_channel` for WhatsApp, so `channel=None` sends by email.
  - `deliver`: inside `cross_clinic("messaging delivery")`, inserts an Outgoing WhatsApp Message
    (`message_type` Template, the account, the template row, `body_param` a JSON object of the
    variables in order, no reference, `company` of the log) with `flags.clinic_send`; upstream posts
    it in `before_insert`. Then blanks `body_param` and `template_parameters` on the row. Returns
    the `wamid`.
  - Errors, read from the exception chain (upstream turns every failure into `frappe.throw`). When
    the request may have reached Meta, it is a `ProviderTimeout` (not retried): a timeout, a
    connection lost after sending, an answer that breaks off, or a 200 whose answer can't be read.
    A connection that fails before sending, HTTP 5xx or 429, or a Meta rate-limit code is
    temporary; any other HTTP error is permanent, with Meta's error code; anything else is left
    unclassified (retried as temporary). Once Meta has given a message id, any later failure
    (storing the row, blanking it) rolls the row back and the log is Sent (review M3).
  - Under `frappe.flags.in_test` it refuses to run unless the test opens the HTTP layer
    (`whatsapp.allow_http_in_tests()`), so a test never reaches Meta by mistake.
- **The provider interface** gains the template and language: `available(company, contact,
  template=None, language=None)`. Email and Mock ignore them.
- **`Rendered.values`**: the values in the order of the template's variables, which WhatsApp sends.
- **Contract test** (contract §5): the real provider against frappe_whatsapp at the pin, only
  `make_post_request` patched. It asserts the Graph payload (template name, language, parameters
  in order), that no reference record is loaded, and that the stored row keeps no values.

## Where A3b differs from the contract, and why

1. **Every template text ends with a fixed sentence.** Meta refuses a body that starts or ends
   with a variable, and four of the six ended with one (`where`, `booking_reference`,
   `checkin_link`, `rebook_link`). The closing sentence is in the registry, so email says it too.
2. **A template Meta already has is recorded, not fetched.** The contract imports it with upstream's
   `fetch`, which reads only the first Active account (a `return` inside its loop) and imports
   every template of that business account. A3b inserts the row without upstream's hooks, status
   `PENDING`, and the hourly status read sets its real status.
3. **The hourly status read** is A3b's own (one GET per Active account, with a timeout), until
   A3c's webhook brings status events.
4. **One Active account per clinic** is enforced; the contract says "one WhatsApp Account per
   clinic" without a check.
5. **Bulk messages and Flows can't be saved at all**, not only enabled: neither has an "off" state
   that keeps it from sending. A Notification can be saved disabled.
6. **The webhook is closed until A3c.** No clinic receives WhatsApp events in A3b; Meta's
   verification GET is refused too.
7. **Values in a parameter**: newlines and tabs become spaces, and runs of more than three spaces
   are shortened, as Meta refuses them in a template parameter.
8. **A send Meta accepted is Sent even if storing its row fails** (the `wamid` is set before the
   row is written). The log records the `wamid`; no WhatsApp Message row is kept. Retrying would
   send it twice.

## Acceptance (contract §7, the parts in A3b)

- [ ] Every frappe_whatsapp DocType is classified; each `direct` one has a `company` field.
- [ ] Isolation: clinic A's members can't read clinic B's WhatsApp Message, WhatsApp Templates or
      WhatsApp Account (or their own: the DocTypes grant System Manager only).
- [ ] No send around `send()`: an Outgoing WhatsApp Message inserted through REST or Desk, a Bulk
      WhatsApp Message, a WhatsApp Notification and `send_template` make no Graph call, for a clinic
      member, a platform user and a System Manager alike. No frappe_whatsapp method is callable by
      a clinic member or a platform user; the Guest flow endpoint and webhook refuse.
- [ ] A new whitelisted function or document method in frappe_whatsapp fails a test.
- [ ] An account may not be a default, nor a second Active one for a clinic, nor name no clinic.
- [ ] `upload_file` and the mapper can't reach a frappe_whatsapp function for a clinic member, a
      platform user or a Guest (review H1).
- [ ] A clinic member can't be given "WhatsApp Manager", and its holder can't join a clinic.
- [ ] Template copies: one row per template and language, named per clinic, with positional
      placeholders in the registry's order, samples without commas, and quick replies; running the
      job again creates nothing; "already exists" at Meta records the row.
- [ ] `channel=None` sends by WhatsApp only when the copy is approved; otherwise by email.
- [ ] The contract test passes, and the stored WhatsApp Message and WhatsApp Profiles rows hold no
      template value and no profile name.
- [ ] Errors: timeout, temporary and permanent failures map to the A3a outcomes (a permanent
      failure with `channel=None` falls back to email).

## For a person

- **frappe_whatsapp becomes a required app** of every clinic_network site, pinned to a `master`
  commit, not a release (research.md). Its licence says MIT with no full text; the licence review
  before launch should confirm it.
- **The onboarding route** (contract §8, decision 3): A3b assumes the Tech Provider route, with the
  platform creating one WhatsApp Account per clinic and clinic members never seeing the token.
- **Upstream's HTTP calls have no timeout** (Frappe's `make_request`). A Graph call that hangs holds
  the delivery worker until RQ's job timeout; the log is then in flight with no outcome, and A3a's
  `tidy` makes it Failed `no_outcome` an hour later (not retried, as it may have gone). A fix
  belongs upstream (rule 1).
- **Permissions and tenancy changes** in this PR: the request guard on frappe_whatsapp code, the
  refused records, the account rules, the "WhatsApp Manager" role guard (User Permission, User
  roles, staff roles and `Patient.user_id`), and `dispatch`'s indirect dispatchers (which every
  request check uses, the Flow closure and support access included).
- **Review** (`reviews/cn-a3b-whatsapp-review.md`): H1, M1-M3 and L1-L6 are fixed here. Left as
  they are: I1 (a Guest on an unknown route is the other checks' business), I2 (code or a Server
  Script written by an unrestricted user can set the flag), I3 (the one-Active-account check isn't
  atomic), I4 (no timeout on upstream's template POSTs), I5 (a clinic's export holds its account's
  ids and verify token, not the access token), I6 (the "already exists" subcode is Meta's 2388024,
  to recheck against Meta's error reference; a template deleted at Meta stays approved here until
  A3c's status events).
