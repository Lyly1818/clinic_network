"""Clinic Account lifecycle (spec 3.6; specs/002-clinic-account-lifecycle/contracts/lifecycle.md)."""

clinic_scope = {"platform": ["Clinic Lifecycle Event", "Clinic Lifecycle Settings"]}

doc_events = {
	"Clinic Lifecycle Event": {
		"validate": "clinic_network.audit.refuse_change",
		"on_trash": "clinic_network.audit.refuse_delete",
	},
}

scheduler_events = {"daily": ["clinic_network.lifecycle.daily"]}
