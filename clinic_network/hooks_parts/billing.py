"""Subscription billing (spec 3.5, 3.6, 8; specs/004-billing/contracts/billing.md)."""

clinic_scope = {
	"platform": [
		"Clinic Billing Settings",
		"Clinic Billing Profile",
		"Clinic Billing Event",
		"Clinic Billing Charge Attempt",  # specs/043
		"Clinic Billing Dispute",  # specs/044
	]
}

doc_events = {
	"Clinic Lifecycle Event": {"after_insert": "clinic_network.billing.on_lifecycle_event"},
	"Clinic Billing Event": {
		"validate": "clinic_network.audit.refuse_change",
		"on_trash": "clinic_network.audit.refuse_delete",
	},
	"Sales Invoice": {"on_submit": "clinic_network.billing.queue_charge"},
	"Clinic Account": {"validate": "clinic_network.billing.refuse_platform_clinic"},
	"Subscription Settings": {"validate": "clinic_network.billing.refuse_cancel_after_grace"},
}

scheduler_events = {
	"daily": ["clinic_network.billing.daily", "clinic_network.billing.plan_change.daily"],
	# specs/043: each Verify may wait for Paystack (30 s), beyond a daily job's timeout
	"daily_long": ["clinic_network.billing.repair_lost_answers"],
}

# The plan rows (A1a; specs/034-solo-plans): Profile, Practice and Clinic, never changed once there.
after_install = "clinic_network.billing.ensure_plans_seeded"
after_migrate = "clinic_network.billing.ensure_plans_seeded"
