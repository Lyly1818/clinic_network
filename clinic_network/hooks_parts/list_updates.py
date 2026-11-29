"""Realtime list updates per clinic (spec 3.4; clinic_network.list_updates)."""

override_whitelisted_methods = {
	"frappe.realtime.has_permission": "clinic_network.list_updates.has_permission"
}

doc_events = {"*": {"on_change": "clinic_network.list_updates.queue_list_update"}}
