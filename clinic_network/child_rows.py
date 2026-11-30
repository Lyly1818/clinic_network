"""Child rows stay with their record (spec 3.4; specs/025-child-row-guard).

Frappe saves a child row that arrives with a `name` as an existing row: `update_child_table` calls
`db_update`, which runs `UPDATE tab<child> SET <every column, parent included> WHERE name=%s`
without checking whose row that is. A user who may write one record could rewrite, and move to it,
a row of any other record: another clinic's, or a submitted one. `check_rows` runs as a `"*"`
document event right before each write (save, submit, update after submit, cancel) and refuses
a row whose name is stored under another parent, parent DocType or table field.

A row whose name is stored nowhere is left to Frappe, which updates nothing for it (as before):
upstream code deletes a document's own row with `frappe.db.delete` and then saves the document it
loaded earlier (Marley's `manage_fee_validity`).
"""

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce


def check_rows(doc, method=None):
	if doc.is_new():
		# Insert renames every row (`set_new_name`); under `in_import`, where names are kept, the
		# primary key refuses a name that exists.
		return
	for df in doc.meta.get_table_fields():
		if df.is_virtual:
			continue
		existing = [row for row in doc.get(df.fieldname) or [] if row.name and not row.is_new()]
		if not existing or frappe.get_meta(df.options).is_virtual:
			# a virtual child DocType has no table; its controller stores its own rows
			continue
		foreign = _stored_elsewhere(df.options, doc, df.fieldname, [str(row.name) for row in existing])
		if foreign:
			# the database matched the names with its own collation; find the row it meant
			row = next((r for r in existing if str(r.name).casefold() in foreign), existing[0])
			frappe.throw(
				_("Row #{0} of {1} is not part of this document. Reload it and try again.").format(
					row.idx, _(df.label or df.fieldname)
				),
				frappe.ValidationError,
			)


def _stored_elsewhere(child_doctype: str, doc, fieldname: str, names: list[str]) -> set[str]:
	"""Which of `names` are stored rows of another parent, parent DocType or table field (one query
	for the whole field), casefolded."""
	table = frappe.qb.DocType(child_doctype)
	rows = (
		frappe.qb.from_(table)
		.select(table.name)
		.where(table.name.isin(names))
		.where(
			(Coalesce(table.parent, "") != str(doc.name))
			| (Coalesce(table.parenttype, "") != doc.doctype)
			| (Coalesce(table.parentfield, "") != fieldname)
		)
		.run(pluck=True)
	)
	return {str(name).casefold() for name in rows}
