"""Messages to a clinic's people: api.send (ADR-005; specs/036-messaging)."""

_WHATSAPP = "clinic_network.messaging.whatsapp"
_REFUSE_SENDERS = {"before_insert": f"{_WHATSAPP}.refuse_senders", "validate": f"{_WHATSAPP}.refuse_senders"}

clinic_scope = {
	"direct": [
		"Clinic Message Log",
		"Clinic Inbound Message",  # a client's WhatsApp message (spec-a3c)
		# frappe_whatsapp (research.md; spec-a3b). Their child tables are via_parent by being tables.
		"WhatsApp Account",
		"WhatsApp Message",
		"WhatsApp Templates",
		"WhatsApp Flow",
		"Bulk WhatsApp Message",
		"WhatsApp Recipient List",
	],
	"via_parent": ["Clinic Communication Channel"],
	"global": ["Clinic Message Channel"],
	"platform": [
		"WhatsApp Profiles",  # one row per number for the whole site (review L3)
		"WhatsApp Notification",
		"WhatsApp Notification Log",
		"WhatsApp Settings",
		"Clinic Messaging Settings",  # the platform's Meta app: verify token, app secret (spec-a3c)
	],
}

after_install = [
	"clinic_network.messaging.ensure_setup",
	f"{_WHATSAPP}.ensure_setup",
]  # no resync: Patient.company doesn't exist yet, so the daily run fills an existing site (spec 048)
after_migrate = [
	"clinic_network.messaging.ensure_setup",
	f"{_WHATSAPP}.ensure_setup",
	f"{_WHATSAPP}.report_senders",
]

scheduler_events = {
	"cron": {"* * * * *": ["clinic_network.messaging.run_due", "clinic_network.messaging.inbound.run_due"]},
	"hourly": ["clinic_network.messaging.tidy", f"{_WHATSAPP}.sync"],
	"daily": ["clinic_network.messaging.resync_mobile_numbers"],
}

# Only send() reaches Meta (contract §6): the provider flags its messages; nothing else sends.
override_doctype_class = {
	"WhatsApp Message": f"{_WHATSAPP}.ClinicWhatsAppMessage",
	"WhatsApp Notification": f"{_WHATSAPP}.ClinicWhatsAppNotification",
}
auth_hooks = [f"{_WHATSAPP}.check_request"]
override_whitelisted_methods = {
	# Guest endpoints, which the request guard doesn't see: closed. Meta is given clinic_network's own
	# webhook (clinic_network.messaging.webhook.receive; spec-a3c, difference 1).
	"frappe_whatsapp.utils.webhook.webhook": f"{_WHATSAPP}.closed",
	"frappe_whatsapp.frappe_whatsapp.api.flow_endpoint.handle_flow_request": f"{_WHATSAPP}.closed",
}
doc_events = {
	"Patient": {"validate": "clinic_network.messaging.set_mobile_number"},  # spec 048
	"Company": {"on_update": "clinic_network.messaging.company_changed"},  # spec 048
	"WhatsApp Notification": dict(_REFUSE_SENDERS),
	"Bulk WhatsApp Message": dict(_REFUSE_SENDERS),
	"WhatsApp Flow": dict(_REFUSE_SENDERS),
	"Clinic Message Log": {
		"on_trash": [f"{_WHATSAPP}.delete_messages", "clinic_network.messaging.inbound.unbind_log"]
	},
	"WhatsApp Account": {
		"validate": f"{_WHATSAPP}.validate_account",
		"on_update": f"{_WHATSAPP}.account_changed",
	},
}

# Registered by clinical apps (contract §3; ADR-005 §5):
# clinic_messaging_consent = ["<app>.<module>.consent"]   fn(to, channel, purpose) -> bool | None
# clinic_message_recipients = {"<DocType>": "<app>.<module>.recipient"}   fn(name) -> dict
# clinic_messaging_inbound = ["<app>.<module>.inbound"]   fn(company, event) -> bool (contract §4):
#   called in order until one returns True; inside cross_clinic, as Administrator; must not commit,
#   and may run again for one message (a retry after a hook raised)
