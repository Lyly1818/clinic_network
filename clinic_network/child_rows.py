"""Child rows stay with their record (spec 3.4; specs/025-child-row-guard).

Frappe saves a child row that arrives with a `name` as an existing row: `update_child_table` calls
`db_update`, which runs `UPDATE tab<child> SET <every column, parent included> WHERE name=%s`
without checking whose row that is. A user who may write one record could rewrite, and move to it,
a row of any other record: another clinic's, or a submitted one. `check_rows` runs as a `"*"`
document event right before each write (save, submit, update after submit, cancel) and refuses
a row that claims to exist but isn't a stored row of this document, in this table field.
"""

import frappe
from frappe import _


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
		ours = _stored_rows(df.options, doc, df.fieldname, [str(row.name) for row in existing])
		for row in existing:
			if str(row.name) not in ours:
				frappe.throw(
					_("Row #{0} of {1} is not part of this document. Reload it and try again.").format(
						row.idx, _(df.label or df.fieldname)
					),
					frappe.ValidationError,
				)


def _stored_rows(child_doctype: str, doc, fieldname: str, names: list[str]) -> set[str]:
	"""Which of `names` are stored rows of `doc` in `fieldname` (one query for the whole field)."""
	table = frappe.qb.DocType(child_doctype)
	rows = (
		frappe.qb.from_(table)
		.select(table.name)
		.where(table.name.isin(names))
		.where(table.parent == str(doc.name))
		.where(table.parenttype == doc.doctype)
		.where(table.parentfield == fieldname)
		.run(pluck=True)
	)
	return {str(name) for name in rows}
