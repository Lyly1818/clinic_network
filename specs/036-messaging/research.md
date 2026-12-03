# Research: frappe_whatsapp as the WhatsApp provider (A3)

Read on 2026-12-03 from `shridarpatil/frappe_whatsapp` on GitHub (Frappe `>=14,<=17.0.0-dev`).

**Licence:** `license.txt` holds the single line "License: MIT", and `hooks.py` and `pyproject.toml`
say MIT too. There is no full licence text, which is why GitHub reports no licence. The change
spec's risk "AGPL obligations from frappe_whatsapp" doesn't match the repository. The licence
review before launch (Change 6) should confirm MIT with the author and keep the notice.
Nothing was installed. Line numbers refer to `master` at `08bc1f6af` (2026-08-04), unless a line
says otherwise.

## Which version to pin

- The latest tag, **`v1.0.11`** (2025-11-25), has one site-wide `WhatsApp Settings` and no
  `WhatsApp Account`. That means one WhatsApp number per site, which can't serve one number per
  clinic.
- **`master`** is 62 commits ahead. It adds `WhatsApp Account` (one per number) and links
  messages, templates, notifications, bulk messages, flows and profiles to it. Its patch
  `migrate_to_multi_account` moves the old settings into an account.
- **So the pin is a commit SHA on `master`, not a release tag**, unlike the other pins. The
  nightly job tracks `master`. (For a person to confirm.)

## DocTypes at `08bc1f6af`

Proposed scopes for A3 to confirm, with the `istable` flags checked at the pinned SHA:

| DocType | Holds | Proposed scope |
| --- | --- | --- |
| WhatsApp Account | Token (Password), `phone_id`, `business_id`, `app_id`, `webhook_verify_token` | `direct` (a `company` Custom Field) |
| WhatsApp Message | Each message in or out: number, text, template, status, `reference_doctype` / `reference_name`, `whatsapp_account` | `direct` |
| WhatsApp Templates | Templates per account (`whatsapp_account`) | `direct` |
| WhatsApp Profiles | Number and profile name per contact, `whatsapp_account` | `direct` |
| WhatsApp Flow | Flows per account | `direct` |
| Bulk WhatsApp Message | Broadcasts to a recipient list | `direct` |
| WhatsApp Recipient List | Imported recipients | `direct` |
| WhatsApp Notification | Rules: send a template when any DocType's event fires, with values read from that record's fields | `platform` |
| WhatsApp Notification Log | Raw payloads (webhook and notifications) | `platform` |
| WhatsApp Settings | Single (legacy) | `platform` |
| WhatsApp Button, WhatsApp Message Fields, WhatsApp Recipient, WhatsApp Flow Field, WhatsApp Flow Screen | Child tables | `via_parent` |

Every DocType grants permissions to System Manager only, so clinic members get nothing from the
DocType permissions themselves. The scope registry still has to classify each one (rule 4), and
the isolation suite has to prove clinic A can't read clinic B's rows.

## The inbound webhook (`utils/webhook.py`)

`webhook()` is `allow_guest`.

- **GET (verification):** compares `hub.verify_token` with any account's `webhook_verify_token`.
- **POST problems:**
  - **No signature check.** Nothing reads `X-Hub-Signature-256`, so anyone can post a forged
    event. Spec 8 requires a signature check.
  - **No idempotency.** A redelivered event inserts a second `WhatsApp Message`.
  - **Every raw payload is stored**, with numbers and message text, in a `WhatsApp Notification
    Log` row with no account or company (`webhook.py:41-45`).
  - **Status events can't be traced to a clinic directly.** Message-status and template-status
    events carry no `metadata.phone_number_id`. Upstream finds the message by `message_id`
    (`update_message_status`). It updates templates by id with raw SQL
    (`update_template_status`).
  - **Media is saved as a public `File`.** Incoming images, audio, video and documents are
    downloaded and saved without `is_private` (`webhook.py:231-240`), so they get public URLs.
  - **Text is stored in full** in `WhatsApp Message.message`.
- **No app secret field:** `WhatsApp Account` has none, so a signature check needs the Meta app
  secret from elsewhere. With one Lumen Meta app (Tech Provider or a partner), that is one
  platform secret.

So A3 doesn't use upstream's endpoint at all; see the contract, "Inbound".

## Other surfaces

- **A wildcard hook:** `doc_events["*"]` runs `run_server_script_for_doc_event` on every event
  of every DocType. It returns early unless a `WhatsApp Notification` rule exists for that
  DocType and event; a rule sends a template with values read from the record's fields. Only
  System Manager can create rules today. On a clinic site, a rule would send around `send()`'s
  consent and log, so the contract allows none.
- **Whitelisted methods:**
  - `whatsapp_message.send_template(to, reference_doctype, reference_name, template)` saves with
    normal permissions. `tenancy.check_arguments` already guards `reference_doctype` /
    `reference_name`.
  - The flow methods: `get_whatsapp_flows(whatsapp_account)`, `import_flow_from_whatsapp`,
    `sync_all_flows` and the document methods. `get_whatsapp_flows` loads the account with
    `frappe.get_doc` and checks no permission.
  - `whatsapp_templates.fetch`.
  - `send_read_receipt`.
  - **`api.flow_endpoint.handle_flow_request`, `allow_guest`** (WhatsApp Flows data exchange).

  Lumen uses neither Flows nor Notifications at launch, so the contract closes all of these to
  clinic members.
- **Sending:** an Outgoing `WhatsApp Message` posts to the Graph API in `before_insert`
  (`send_outgoing` → `send_template` → `notify`). It reads the account's token and fills template
  parameters from `template_parameters` or from fields of `reference_doctype` /
  `reference_name`. A send failure raises, so the provider can turn it into a retry.
- **Scheduler:** jobs run per frequency for notifications and scheduled bulk messages. They do
  nothing without rules or bulk messages.
