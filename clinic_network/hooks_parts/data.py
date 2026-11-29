"""Per-clinic export and purge (spec 3.5, 3.6, 7, 11; specs/006-export-purge/contracts/export-purge.md)."""

clinic_scope = {"direct": ["Clinic Data Export"], "platform": ["Clinic Purge Log"]}

# Reached with `sign_in` and `export` only (suspension contract), so a Suspended or Cancelled clinic
# gets its data. /clinic-export links to the first one in sort order: `download`.
clinic_export_methods = [
	"clinic_network.data.export.download",
	"clinic_network.data.export.request_export",
]

doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.data.on_lifecycle_event"},
	"Clinic Purge Log": {"on_trash": "clinic_network.audit.refuse_delete"},
	"Clinic Data Export": {"on_trash": "clinic_network.data.export.on_trash"},
	# A changed file_url or thumbnail_url must name one file in the files folder (the purge
	# deletes, and the export copies, what these point at).
	"File": {"validate": "clinic_network.data.files.validate"},
}

scheduler_events = {"daily": ["clinic_network.data.daily"]}
