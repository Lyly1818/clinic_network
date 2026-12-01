"""GDPR records per clinic (spec 5.1, 7; specs/009-gdpr-records/contracts/gdpr.md)."""

clinic_scope = {
	"direct": ["Data Subject Request", "Breach Record", "Processing Record", "Retention Rule"],
	"platform": ["Clinic GDPR Settings", "Clinic Breach Incident"],
}

_KEEP = "clinic_network.audit.refuse_delete"  # deleted only with the whole clinic, by the purge
doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.gdpr.on_lifecycle_event"},
	"Data Subject Request": {"on_trash": _KEEP},
	"Breach Record": {"on_trash": _KEEP},
	"Processing Record": {"on_trash": _KEEP},
	"Clinic Breach Incident": {"on_trash": _KEEP},
}

# A Data Subject Request outlives the Patient it names after an erasure (the clinic's record of
# what it did); Frappe would otherwise refuse to delete the Patient.
ignore_links_on_delete = ["Data Subject Request"]

scheduler_events = {"daily": ["clinic_network.gdpr.daily"]}
