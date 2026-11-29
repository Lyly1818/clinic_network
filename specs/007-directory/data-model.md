# Data model: Directory

Field-level rules are in [contracts/directory.md](contracts/directory.md#data). This page shows how
the three DocTypes relate and how a consent moves.

```text
Company (clinic) 1 ── 1 Clinic Directory Listing (direct; name = company)
                          └── * Clinic Directory Provider (via_parent; one per practitioner)
                                     │ practitioner
Healthcare Practitioner ─────────────┘  user_id ── User (the practitioner's own account)
          │
          └── * Clinic Directory Consent (direct; written only for that User)
```

- **Listing**: the clinic's publication. `listed` turns the clinic on (its own Clinic Admin only).
- **Provider row**: the clinic's *proposal* (`listed`) and the values it proposes to publish
  (`display_name`, `specialty`, location, Virtual, languages, booking link).
- **Consent**: the practitioner's answer, for (company, practitioner), by `user`, with the consent
  text shown and the `published_name` / `published_specialty` agreed to. It also records when that
  account was linked (`user_linked_on`), whether it is a Clinic Admin, and who was emailed about the
  consent (`notified`): a consent proves the linked account agreed, not the person.

A provider is published when the row is proposed **and** the latest Given consent is by the
practitioner's current `user_id` (enabled, staff of that clinic only) **and** it names the row's
current public name and specialty.

## Consent states

```text
            give_consent()                 withdraw_consent()
  (none) ─────────────────▶ Given ─────────────────────────▶ Withdrawn   (ended_by = the practitioner)
                              │
                              │ give_consent() again (new name or specialty)
                              ▼
                          Superseded                                     (a new Given row is created)
```

Rows are not edited otherwise, and no role may delete them: `status`, `ended_on` and `ended_by`
record each withdrawal. (Like every `direct` record, they go with the clinic's data at purge.)
