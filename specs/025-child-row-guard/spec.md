# Fix: a save can't rewrite or take over another record's child rows

Spec sections: 3.4 (every write path stays inside the clinic), 7 (clinic isolation), 11 (isolation
tests). Found while reviewing mental_health PR 9 (treatment plan,
`reviews/mh-pr9-treatment-plan-review.md`, High 2). The hole is in Frappe itself and affects every
DocType with a child table, in every app, so it is closed once here rather than per feature.

## The bug (Frappe v16.61.0, `frappe/model/document.py`)

- `_init_child` (`:2484-2509`) treats a child row that arrives with a `name` as an existing row; only
  a row without a name gets `__islocal`.
- `_save` → `update_children` → `update_child_table` (`:895-927`) deletes the stored rows that are
  missing from the list, then calls `d.db_update()` for every row.
- `db_update` (`:2849-2893`) runs `UPDATE tab<child> SET <every column, parent included> WHERE
  name=%s`. Nothing checks that the stored row's `parent`, `parenttype` and `parentfield` are the
  document being saved.

So a user who may write a draft of DocType X can save it (`savedocs`, `frappe.client.save`,
`frappe.client.insert` of a child row, `bulk_update`, ...) with a row whose `name` belongs to another
record of the same child DocType: another clinic's record, or a submitted, signed one. Frappe
overwrites that row's contents and moves it to the user's record. The other record loses the row
below the ORM: no permission check, no `validate` of the other record, no version entry. Most row
names are 10-character random hashes, so in practice the attacker has read the row first (their own
clinic, a shared record, a former caseload), but the integrity rule must not depend on that. Not all
of them are: 8 of the about 420 child DocTypes in the pinned apps have names a user can guess
(`autoincrement`: Web Form List Column, Prospect Opportunity, CRM Note, Marley's Observation Sample
Collection; `format:{####}`: Quality Goal Objective; `field:user`: Log Setting User; `account`:
South Africa VAT Account, UAE VAT Account).

Clinical apps' child DocTypes (mental_health's and later ones) keep Frappe's default hash naming. If
one doesn't, the guard still refuses a takeover, but the existence answer below (US1, a row stored
nowhere) becomes a probe of guessable names.

## User stories

**US1. A save never touches a row of another record.** When a document that already exists is
saved, submitted, updated after submit or cancelled, every row that claims to be an existing row
(has a `name` and isn't new) must be a stored row of that document, in that table field. Otherwise
the whole save is refused and nothing is written.

- Clinic A's staff saving their own draft with a row name from Clinic B's record is refused; B's
  row keeps its contents and its parent.
- The same inside one clinic (another of the user's own records, or a submitted one) is refused.
- A row moved between two table fields of the same document (same child DocType) is refused.
- A row that claims to exist but isn't stored anywhere is left to Frappe, whose `UPDATE` matches
  nothing for it, as before. Upstream relies on this: Marley deletes a record's own row with
  `frappe.db.delete` and then saves the document it loaded earlier (`manage_fee_validity`).

**US2. Nothing legitimate breaks.**

- New rows (no name, or `__islocal`) and stored rows of the same document are unaffected: edit,
  add, remove and reorder rows, as before.
- A new document (insert, amend, duplicate, copy, Data Import of new records, module and fixture
  sync) is not checked: `set_new_name` gives every child row a new name, except under
  `frappe.flags.in_import`, where `db_insert` refuses an existing name through the primary key.
- Data Import updating existing records with their own child row IDs, `frappe.client.save`,
  `frappe.client.insert` of a child row and `bulk_update` keep working for rows of the record.
- Virtual child DocTypes and virtual or computed table fields are skipped (no table, or not written
  by `update_children`).

## Acceptance criteria

- [ ] A Clinic A staff user's save of their own draft carrying a row name of Clinic B's record is
      refused; B's row is unchanged (contents, `parent`, `parenttype`, `parentfield`).
- [ ] The same within Clinic A (draft ← submitted record) is refused; the submitted row is unchanged.
- [ ] Moving a row between two table fields of one document is refused.
- [ ] A row stored nowhere (deleted underneath, or invented) saves as before, and nothing is created.
- [ ] Through `frappe.client.save` and `frappe.client.insert` (child row with a `name`): refused.
- [ ] On each hooked event, not only save: a submitted record that swaps in another record's row
      unchanged and saves (update after submit), a draft carrying a foreign row that is submitted, and
      a submitted record carrying one that is cancelled (both directly and through
      `frappe.handler.run_doc_method` with the document posted as `docs`) are refused, and each test
      fails with only its own hook entry removed.
- [ ] Normal saves (edit, add, delete rows), submit, update after submit, cancel and amend work.
- [ ] Duplicate (`frappe.copy_doc`) and an `in_import` save of a record's own rows work.
- [ ] Every refusal test fails with the guard removed (seen on the local bench; the tests-only
      commit comes first on the branch).
- [ ] One query per table field with existing rows; none for a new document.
- [ ] Full clinic_network suite and Marley's regression suite (CI) pass.

## Not in scope

- Child DocTypes of child DocTypes: Frappe only nests tables for its own meta DocTypes (`DocType`,
  `Customize Form`), which are synced, not saved by clinic members, and `update_children` only walks
  the parent's own table fields. Not checked.
- Saves with `flags.ignore_validate` skip every `before_*` hook, so they skip this guard. About 25
  upstream call sites set it outside tests and patches, and some save existing documents (a standard
  Notification, `flow_session`, a Request for Quotation's supplier `portal_users`, Serial and Batch
  Bundle), but each loads the document from the database or appends rows without a name. A request
  can't set it: `flags` is in `RESERVED_KEYWORDS` (`document.py:3644-3647`), so `Document.update()`
  and `set()` drop it from a request body. That, not the list of call sites, is the guarantee.
- Hooks that run after the guard: `run_method` runs the DocType's own `doc_events` first, then the
  `"*"` ones in app order, then Server Scripts. So `"*"` `before_save` (or `before_submit`, ...) hooks
  of apps installed after clinic_network, such as mental_health, and "Before Save" / "Before Submit"
  Server Scripts run after the guard, and rows they add or rename aren't checked. Both are trusted
  server code. DocType-specific hooks of any app run before the guard, so their rows are checked.
- `db_update_all` and direct `db_update` calls: server code only, no hooks.
