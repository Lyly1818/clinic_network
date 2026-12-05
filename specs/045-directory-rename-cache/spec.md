# Fix: renaming a record the directory watches fails with TypeError

**Branch**: `045-directory-rename-cache` · **Created**: 2026-12-05 · **Status**: Implemented

Spec sections: 3.5 (Platform admin area, "Directory (optional)"), 11 (checks). Fixes the directory
cache handler of specs/007-directory ([contract](../007-directory/contracts/directory.md),
"Cache"). Known since 2026-12-01: Wave 2 isolation review L1 (`reviews/wave2-isolation-review.md`),
the clinical app's PR #17 review N16 (`reviews/mh-pr17-portal-login-guard-n9-review.md`), task
queue "Later" entry "B2 directory". Review of this change:
`reviews/cn-045-directory-rename-cache-review-c923e2c.md` (M1, L1, N1–N6 handled below). No change
to `clinic_network.api`.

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
   Practitioner is renamed, **then** the rename succeeds, `_invalidate` runs at once (the cache
   generation goes up) and is queued after commit and after rollback (the contract's invalidation
   rule),
   the consent follows the new name and the provider is still listed.
2. **Given** the same, **when** the practitioner's User is renamed, **then** the same holds, and
   `Healthcare Practitioner.user_id` and the consent's `user` follow the new name.

## User Story 2 — no other handler has the same fault (P1)

Every `doc_events` handler clinic_network registers accepts the arguments Frappe passes for its
event (`TestHandlersTakeEventArguments`):

- lifecycle events Frappe runs with `(doc, method)` only (`validate`, `on_update`, `on_trash`, ...):
  the handler takes `(doc, method)` or just `(doc)`, as `Document.hook` allows;
- events Frappe or ERPNext run with more (their `run_method` call sites at the pinned versions):
  `before_rename` / `after_rename` (old, new, merge), `before_print`, `before_export`,
  `validate_share`, `notify_communication`, `handle_hold_time`, `after_mapping` (one argument),
  `before_mapping`, `update_produced_pending_qty`, `update_disassembled_qty` (two), `on_recurring`
  (keywords `reference_doc`, `auto_repeat_doc`): the handler binds to them;
- any other event is a controller method a client can call through `run_doc_method` with keyword
  arguments of its choice: the handler must take `*args` and `**kwargs`.

A second test checks the check itself on sample signatures (the old `clear_cache` is refused).

Audit on `main` at `928d6e6`: only `directory.clear_cache` (on `after_rename`, five DocTypes) was
affected. The `before_rename` handlers already took the arguments (`suspension.check_rename` and
`tenancy.refuse_clinic_company_rename` `(doc, method=None, *args, **kwargs)`,
`tenancy.refuse_member_merge` `(doc, method=None, old=None, new=None, merge=False)`); no handler is
registered on the other events.

## User Story 3 — a site-wide cache clear never reuses a generation (P2, review M1)

`frappe.clear_cache()` (run at the end of every rename, on DocType, Custom Field and Property Setter
changes, and by `bench clear-cache` on deploys) deleted every Redis key of the site, the directory's
generation counter included, so it restarted at 0 and generation numbers were reused. A Guest
rebuild that read generation 0 and the data before a consent withdrawal committed, and stored its
value after a second clear, was tagged 0 and matched the counter again: the withdrawn provider was
served for up to 10 minutes, against the specs/007 contract ("never served"). Pre-existing since
specs/007; renames reach the clear only now that they succeed.

**Acceptance scenarios** (`TestGenerationSurvivesClear`):

1. **Given** a generation counter of *g* > 0 and a cached value, **when** `frappe.clear_cache()`
   runs, **then** the counter still reads *g* and the cached value is gone.
2. **Given** a Guest rate-limit counter `rl:clinic_network.directory.reads:*`, **when**
   `frappe.clear_cache()` runs, **then** it is kept (Frappe's own `"rl:*"` entry in
   `persistent_cache_keys` covers it; review N6 assumed otherwise).

## The fix

`directory.clear_cache(doc=None, method=None, *args, **kwargs)`: the extra event arguments are
accepted and ignored. Behaviour is unchanged: invalidate now, and again after commit and after
rollback. The contract line in specs/007 is updated to the new signature. Registrations are
unchanged (renames of all five DocTypes still invalidate).

`hooks_parts/directory.py` adds `persistent_cache_keys = ["clinic_network:directory:generation"]`
(the same string as `directory.GENERATION_KEY`; a test checks they match), so `frappe.clear_cache()`
keeps the counter and still drops the cached value. The specs/007 contract's Cache section says
so.

## Testing note

The rename tests watch the handler through a spy on `directory._invalidate` (called once now,
queued after commit and after rollback) and through the counter, which now survives the
`frappe.clear_cache()` at the end of `rename_doc`. They pass `rebuild_search=False` so no global
search job reaches the real queue (review N4). Without the `persistent_cache_keys` line, the
counter checks and `TestGenerationSurvivesClear` fail.

## Out of scope

- A Redis restart or an eviction of the counter (Frappe's cache Redis runs `allkeys-lru`) still
  resets it to 0. The counter is read on every directory view, so an eviction is unlikely while
  the directory is in use; a restart also drops every cached value.
- Changes made without document hooks (`frappe.db.set_value`) still show after at most 10 minutes
  (specs/007 "Known limits").
