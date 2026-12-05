"""Messages to a clinic's people: api.send (ADR-005; specs/036-messaging)."""

clinic_scope = {
	"direct": ["Clinic Message Log"],
	"via_parent": ["Clinic Communication Channel"],
	"global": ["Clinic Message Channel"],
}

after_install = "clinic_network.messaging.ensure_setup"
after_migrate = "clinic_network.messaging.ensure_setup"

scheduler_events = {
	"cron": {"* * * * *": ["clinic_network.messaging.run_due"]},
	"hourly": ["clinic_network.messaging.tidy"],
}

# Registered by clinical apps (contract §3; ADR-005 §5):
# clinic_messaging_consent = ["<app>.<module>.consent"]   fn(to, channel, purpose) -> bool | None
# clinic_message_recipients = {"<DocType>": "<app>.<module>.recipient"}   fn(name) -> dict
