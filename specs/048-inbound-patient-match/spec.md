# 048: an inbound WhatsApp message finds its patient by an indexed number

- Wave / app: Later list (not blocking a gate) / `clinic_network`.
- From: the security review of A3c ([#81](https://github.com/Lyly1818/clinic_network/pull/81)),
  L5. Listed in A3c's spec under "For a person".
- Spec sections: 3 (this app), contract `specs/036-messaging/contracts/messaging.md` §4 (inbound:
  `patient` is the clinic's one Patient with that number).
- Depends on: A3c (#81), merged.

## The problem

`inbound.store` sets a message's `patient` by reading every Patient of the clinic with a mobile and
normalising each number in Python (`messaging.e164`), once per message, inside Meta's webhook
request. That grows with the clinic, and it holds up the request that Meta times.

## Builds

- **Custom Field `Patient.mobile_e164`** (Data, read-only, hidden, indexed, not copied), created by
  `messaging.ensure_setup` with the other messaging fields: the patient's `mobile` as
  `messaging.e164(mobile, company)` gives it, or empty when the number can't be read.
- **Kept in step on every save**: a Patient `validate` hook sets it from `mobile` and `company`
  (both set by then: `company` is stamped in `before_insert`). Nobody types it; a value sent with
  the document is replaced.
- **Daily resync** (`messaging.resync_mobile_numbers`): fixes rows whose value no longer matches,
  in batches of 1,000, each committed, without changing `modified`. A row is written only if its
  `mobile` is still the one read, so a save during the run isn't overwritten. It covers writes that
  skip controllers: a clinic restore (rows inserted directly; from a source made before this field
  they have no value, so they name nobody until the run), and `frappe.db.set_value`.
- **A clinic's country changes** (Company `on_update`): that clinic's resync is queued at once, as
  its national numbers take the new country code.
- **Patch** `v2_0.patient_mobile_e164`: creates the field and runs the resync once. On a new
  install the daily run fills patients the site already had: during `after_install`, Patient has
  no `company` yet (setup adds it after this part's hooks), so the resync waits for both fields.
- **Before `migrate`** (code deployed, no column yet) the match names nobody instead of failing.
- **The match**: `inbound._patient` filters `company` and `mobile_e164` in the database and reads
  at most two rows: exactly one is the patient; none or two leave `patient` empty, as before.

## Not changed

- What counts as a match: the same normalisation, the same "exactly one" rule.
- `clinic_network.api`: unchanged.
- Erasure and export: the field is part of the Patient row, so it goes, or is kept, or is exported,
  with `mobile`.

## Acceptance

- [ ] A patient saved with a national or international mobile has `mobile_e164` in E.164; an
      unreadable or empty mobile leaves it empty; a value set by hand is replaced on save.
- [ ] Changing the mobile changes `mobile_e164`.
- [ ] An inbound message from that number names the patient; from a number two of the clinic's
      patients share, nobody; another clinic's patient with the same number is never named.
- [ ] The match reads Patient by `mobile_e164` (no full scan): `mobile` isn't read for it.
- [ ] The resync fixes a value written around the controller, and leaves right ones (and their
      `modified`) alone.
- [ ] The patch fills the field on a site from before it, and running it again changes nothing.
- [ ] A patient whose `company` is stamped (created by the clinic's staff) gets the value too.
- [ ] A save during the resync isn't overwritten; a clinic's new country re-codes its national
      numbers, and a country change queues that clinic's resync.

## Review

An independent review found no High. Fixed: M1 (a clinic's country change; a restore fails safe),
M2 (stronger tests), L1 (a save during the resync), L2 (commit per batch), L3 (before migrate),
L4 (a site that already has patients; first done in `after_install`, which runs before Patient has
`company`, so CI's install failed: the daily run does it), L5 (the test's field name).

## For a person

- The field holds a copy of the patient's mobile in another form. It is as personal as `mobile`
  and shares its handling (it's on the same row); it adds no new data. Patient tracks changes, so
  Versions hold it too, as they hold `mobile`; an erasure removes them.
