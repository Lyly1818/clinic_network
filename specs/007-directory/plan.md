# Implementation Plan: Directory (optional public page)

**Branch**: `007-directory` | **Date**: 2026-11-28 | **Spec**: [spec.md](spec.md)

## Summary

Two new DocTypes hold what a clinic chooses to publish: **Clinic Directory Listing** (`direct`, one
per clinic) and its child **Clinic Directory Provider** (`via_parent`), where each row is the
clinic's proposal. A third, **Clinic Directory Consent** (`direct`), holds each practitioner's own
consent, written only by them from `/directory-consent` (revision of 2026-11-29: the user decided
practitioners must consent). One internal module,
`clinic_network/directory.py`, builds the public view from an explicit field allow-list inside a
logged `api.cross_clinic` block, caches it, and filters it by `lifecycle.status_of` on every call.
A server-rendered page `templates/pages/directory` (not `www/`, so Frappe's website search never
indexes a copy) shows it on the platform host only. Guests get no DocType
permission anywhere. Contract: [contracts/directory.md](contracts/directory.md).

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: three new tables (`tabClinic Directory Listing`, `tabClinic Directory Provider`,
`tabClinic Directory Consent`); Redis keys for the cache, its generation counter and the rebuild
lock

**Testing**: `tests/test_directory.py`: in-process page renders as Guest with a Host header
(`frappe.utils.set_request` + `frappe.website.serve.get_response`), the two-clinic fixture,
suspension's Clinic S driven through every status with `put_in`, the isolation harness paths, and
real requests through `EndToEndCase` for the host rule and Guest REST reads

**Constraints**: `lifecycle.py`, `tenancy.py`, `scope.py`, `classification.py` and
`clinic_network.api` unchanged; no patch or fixture needed (DocTypes only)

## Constitution Check

| Principle | Status | How |
| --- | --- | --- |
| I. Upstream untouched | Pass | New DocTypes linked to Marley's practitioner; `doc_events` only for cache drops |
| II. Isolated by default | Pass | Listing is `direct` (stamped, filtered, immutable company); child `via_parent`; Guest reads only the allow-listed projection; no Guest DocPerm |
| III. One public interface | Pass | `api.py` unchanged; uses `api.cross_clinic` |
| IV. Spanning clinics is explicit | Pass | The cross-clinic read is inside `api.cross_clinic(reason)` (logged per rebuild, cached, not per view). The withdrawal's write also runs in a logged `cross_clinic` block, so it works while Suspended. No SQL. Two reviewed `ignore_permissions` (the consent insert and the Superseded update, `# nosemgrep`): nobody holds a DocPerm to write a consent, so the practitioner's own write is made for them |
| V. Test-first | Pass | Leak test, lifecycle listing test, opt-in and host tests written first and failed before `directory.py` existed |
| VI. Least-invasive extension | Pass | No Custom Field on Company or Healthcare Practitioner; no override |

## Design decisions

- **Own DocTypes instead of Custom Fields on Company / Healthcare Practitioner.** The public text
  is the clinic's deliberate publication, so it is written where nothing else lives; Marley lacks
  languages and booking link anyway. The reader joins in only three practitioner fields.
- **One listing per clinic with a provider table**, so a clinic admin manages the whole
  publication on one form and "opt-in per provider" is one tick per row.
- **Status read live, data cached.** The cache makes Guest traffic cheap and keeps the Cross
  Clinic Access Log to one row per rebuild; filtering by `lifecycle.status_of` (a document-cache
  read) on every call means a Suspended clinic disappears at once without a lifecycle listener.
- **No JSON endpoint and no `allow_guest` method**: the server-rendered page is the only public
  surface, and it has no Guest DocPerm behind it.
- **`templates/pages/`, not `www/`**: Frappe's website search indexes every `www/` page as Guest
  with no host after each migrate; that copy would ignore opt-out, lifecycle and the host rule.
- **Escaping in the template** (`|e`): Frappe's Jinja environment doesn't auto-escape.
- **Consent as its own DocType, not fields on the provider row.** The clinic admin writes the
  listing and its rows; consent fields there would be the admin's to edit. A separate record that
  no role can write, created only for the session user, keeps "the admin can propose, never
  consent" structural, and keeps the history (Given, Withdrawn, Superseded) after a row is removed.
- **Fresh consent on change, not locked fields.** The consent records the public name and
  specialty; when the row no longer matches, the provider is hidden until they agree again. The
  clinic can still correct a row, and the practitioner sees exactly what they are agreeing to.
- **A generation counter instead of a plain drop.** A plain delete after commit can be undone by a
  rebuild on another worker that read the data before the commit and stores it after the delete
  (up to 10 minutes). Tagging each build with the generation read before the build, and bumping it
  after commit, makes such a build unservable.

## Project Structure

```text
clinic_network/
├── directory.py                                    # reader, cache, consent, validation helpers
├── hooks_parts/directory.py                        # classification, cache-drop doc_events
├── templates/pages/directory.py, .html             # the public page (not www/: search index)
├── templates/pages/directory_consent.py, directory-consent.html   # the practitioner's consent page
├── clinic_network/doctype/clinic_directory_consent/   # controller: refuses every other write
├── clinic_network/doctype/clinic_directory_listing/   # controller: https links, unique providers
├── clinic_network/doctype/clinic_directory_provider/
└── tests/test_directory.py
specs/007-directory/                                # spec, plan, tasks, data-model, contracts/directory.md
```
