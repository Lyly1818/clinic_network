# Fix: renaming a record the directory watches fails with TypeError

**Branch**: `045-directory-rename-cache` · **Created**: 2026-12-05 · **Status**: Implemented

Spec sections: 3.5 (Platform admin area, "Directory (optional)"), 11 (checks). Fixes the directory
cache handler of specs/007-directory ([contract](../007-directory/contracts/directory.md),
"Cache"). Known since 2026-12-01: Wave 2 isolation review L1 (`reviews/wave2-isolation-review.md`),
mental_health PR #17 review N16 (`reviews/mh-pr17-portal-login-guard-n9-review.md`), task queue
"Later" entry "B2 directory". No change to `clinic_network.api`.

## The bug (Frappe v16.61.0)

`hooks_parts/directory.py` registers `directory.clear_cache` on `on_update`, `on_trash` and
`after_rename` of Clinic Directory Listing, Clinic Directory Consent, Healthcare Practitioner, User
and User Permission. Frappe runs an `after_rename` hook as `handler(doc, method, old, new, merge)`
(`frappe/model/rename_doc.py` → `Document.run_method("after_rename", old, new, merge)` →
`Document.hook`'s `compose`), but the handler was `clear_cache(doc=None, method=None)`. So every
rename of one of those five DocTypes raised `TypeError: clear_cache() takes from 0 to 2 positional
arguments but 5 were given` after the rename's writes, and the request rolled back: a Healthcare
Practitioner or a User (with or without a listing) could not be renamed on a site with
clinic_network installed. Other apps' tests could not show that their links follow a User rename.

## User Story 1 — a rename succeeds and the directory follows it (P1)

**Acceptance scenarios** (`tests/test_directory_rename.py`):

1. **Given** a listed, consenting practitioner and a warm directory cache, **when** the Healthcare
   Practitioner is renamed, **then** the rename succeeds, the cache generation is bumped at once
   and `_invalidate` is queued after commit and after rollback (the contract's invalidation rule),
   the consent follows the new name and the provider is still listed.
2. **Given** the same, **when** the practitioner's User is renamed, **then** the same holds, and
   `Healthcare Practitioner.user_id` and the consent's `user` follow the new name.

## User Story 2 — no other handler has the same fault (P1)

Every `doc_events` handler clinic_network registers accepts the arguments Frappe passes for its
event. Events Frappe runs with extra arguments (its `run_method` call sites): `before_rename` and
`after_rename` (old, new, merge), `before_print` (print settings), `before_export`, `before_mapping`
(source doc, table maps), `after_mapping` (source doc), `validate_share` (the DocShare).

**Acceptance scenario**: a test binds every registered handler's signature to
`(doc, method, *extra)` for its event and lists any that refuse; the list is empty.

Audit on `main` at `928d6e6`: only `directory.clear_cache` (on `after_rename`, five DocTypes) was
affected. The `before_rename` handlers already took the arguments (`suspension.check_rename`
`(doc, method=None, *args, **kwargs)`, `tenancy.refuse_clinic_company_rename` `(doc, *args,
**kwargs)`, `tenancy.refuse_member_merge` `(doc, method, old, new, merge)`); no handler is
registered on the other events.

## The fix

`directory.clear_cache(doc=None, method=None, *args, **kwargs)`: the extra event arguments are
accepted and ignored. Behaviour is unchanged: invalidate now, and again after commit and after
rollback. The contract line in specs/007 is updated to the new signature. Registrations are
unchanged (renames of all five DocTypes still invalidate).

## Testing note

`rename_doc` ends with `frappe.clear_cache()`, which deletes every Redis key of the site, the
directory's generation counter included (it reads 0 afterwards). So the tests watch the handler's
own calls (a spy on `directory._invalidate`: called once now, queued after commit and after
rollback) rather than the counter's value.

## Out of scope

- **Generation reuse after a site-wide cache clear** (pre-existing, specs/007). Any
  `frappe.clear_cache()` (a rename, `bench clear-cache`, DocType changes) resets the counter to 0,
  so generation numbers are reused. A rebuild that read the data before the clear and stores its
  value after it, tagged with generation *g*, would be served again once the counter climbs back
  to *g* within the value's 10-minute lifetime. Narrow (it needs *g* further directory changes in
  those 10 minutes) and not caused by renames alone; recorded in the task queue as a follow-up.

- Changes made without document hooks (`frappe.db.set_value`) still show after at most 10 minutes
  (specs/007 "Known limits").
