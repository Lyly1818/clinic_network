# Implementation Plan: child rows stay with their record

**Branch**: `025-child-row-guard` | **Date**: 2026-11-30 | **Spec**: [spec.md](spec.md)

## Summary

A new module `clinic_network/child_rows.py` and its own hooks part `hooks_parts/child_rows.py`:

```python
doc_events = {"*": {
    "before_save": "clinic_network.child_rows.check_rows",
    "before_submit": "clinic_network.child_rows.check_rows",
    "before_update_after_submit": "clinic_network.child_rows.check_rows",
    "before_cancel": "clinic_network.child_rows.check_rows",
}}
```

`check_rows(doc, method)`:

1. Returns at once for a new document (`doc.is_new()`): insert renames every row, or the primary
   key refuses a kept name (`in_import`).
2. For each of `doc.meta.get_table_fields()` (the fields `update_children` writes: not computed),
   skipping virtual fields and virtual child DocTypes, collects the names of rows that are not new.
3. One `frappe.qb` query per such field: `SELECT name FROM tab<child> WHERE name IN (...) AND
   (parent != doc.name OR parenttype != doc.doctype OR parentfield != <field>)`, each parent
   column wrapped in `COALESCE(..., '')` so an orphan row counts as foreign. The comparison uses the
   database's collation, the same one `UPDATE ... WHERE name=%s` will use.
4. Any name returned → one `frappe.ValidationError` naming only the table and the row number,
   never the row name or where it lives.

## Why these events

`run_before_save_methods` runs `validate` + `before_save` on save, `validate` + `before_submit` on
submit, `before_update_after_submit` and `before_cancel`. The `before_*` hook is the last point
before `update_children` writes for each action, so rows a controller or another app's `validate`
added or changed are checked too. `validate` alone would miss update after submit and cancel.
`savedocs` and `frappe.client.cancel` reload the document before cancelling, but a client can
submit or cancel a document built from its own request: `frappe.handler.run_doc_method` takes the
document from the posted `docs` JSON and runs the whitelisted `submit` or `cancel`, which saves with
only `before_submit` or `before_cancel`. Update after submit needs the guard too, because Frappe's
`_validate_update_after_submit` compares only a table's length and each row with the stored row of
the same name (the parent columns aren't fields), so a row swapped in with its values unchanged
passes it. Each event has its own refusal test, which fails with only that hook entry removed.

## Why "not stored elsewhere" rather than "must be stored here"

The first version required every existing row to be a stored row of this document, which also
refused a row stored nowhere (one answer for "elsewhere" and "nowhere", so no probe of which row
names exist). CI's Marley regression showed that breaks upstream: `manage_fee_validity` deletes one
of a Fee Validity's own rows with `frappe.db.delete`, then saves the document it loaded earlier,
whose stale row is stored nowhere (`test_fee_validity`, `test_patient_appointment.test_appointment_cancel`).
For such a row `UPDATE ... WHERE name=%s` matches nothing, which is harmless, so it is left to Frappe.
The cost: a save tells whether a guessed row name exists in that child table. The answer says
nothing about the row's record or contents. For most child DocTypes the names are random
10-character hashes, so there is nothing to guess. 8 of the about 420 in the pinned apps aren't
(see the spec's "The bug"): for `autoincrement` tables such as Marley's Observation Sample
Collection, a clinic user can learn whether row 1234 exists anywhere on the site. The leak is small,
since sequential ids already show site-wide activity through the gaps in a clinic's own rows, and
refusing both cases breaks Marley's fee validity, so the trade-off stands. Clinical apps' child
DocTypes keep the default hash naming.

## Alternatives considered

- Comparing with `doc.get_doc_before_save()` (loaded `for_update` by `check_if_latest`) would need no
  query. Rejected: it relies on that private load having happened and not been altered by other
  hooks; the query reads the table `update_child_table` is about to write.
- `override_doctype_class` / patching `Document.update_child_table`: one class per DocType, or a
  monkeypatch of upstream; `doc_events` on `"*"` comes first in the order of preference (CLAUDE.md 6).
- Per-feature guards (as the review suggested for mental_health PR 9): every app and DocType would
  need its own; this one covers them all. A feature may keep its own check as defence in depth.

## Technical Context

**Language/Version**: Python 3.14; Frappe v16.61.0, ERPNext v16.61.0, Marley v16.9.0 (pinned)

**Storage**: none new; no patch, no fixture

**Testing**: `tests/test_child_rows.py` with the two-clinic fixture. Records: Nursing Care Plan
(`goals`, Care Goal: draft, `company`, writable by the fixture's staff roles), Patient Encounter
(`diagnosis`, Patient Encounter Diagnosis: submittable, for the submitted, amend and update-after-submit
cases), Contact (`links`, Dynamic Link, shared with Address for the parenttype case) and Navbar
Settings (`settings_dropdown` and `help_dropdown`, both Navbar Item, for the parentfield case).

**Constraints**: `clinic_network.api`, `scope.py`, `classification.py` and other features' hooks
parts are untouched. No raw SQL (`frappe.qb` select only), no `ignore_permissions`.

**Performance**: at most one indexed lookup per table field that has existing rows, per save of an
existing document. Nothing for inserts or for saves whose tables have only new rows.
