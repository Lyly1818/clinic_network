"""Child rows stay with their record (spec 3.4; clinic_network.child_rows; specs/025).

The last hook before each action writes the child tables (`Document.run_before_save_methods`):
`before_save` (save, insert), `before_submit`, `before_update_after_submit`, `before_cancel`.
"""

_check = "clinic_network.child_rows.check_rows"

doc_events = {
	"*": {
		"before_save": _check,
		"before_submit": _check,
		"before_update_after_submit": _check,
		"before_cancel": _check,
	}
}
