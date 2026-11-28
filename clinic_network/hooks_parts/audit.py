"""Append-only audit trail and its daily seal (spec 7)."""

_APPEND_ONLY = {
	"validate": "clinic_network.audit.refuse_change",
	"on_trash": "clinic_network.audit.refuse_delete",
}

doc_events = {
	"Clinic Audit Log": dict(_APPEND_ONLY),
	"Clinic Audit Seal": dict(_APPEND_ONLY),
	"Cross Clinic Access Log": dict(_APPEND_ONLY),
}

scheduler_events = {"daily": ["clinic_network.audit.seal_all"]}
