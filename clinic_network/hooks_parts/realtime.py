"""Realtime list updates per clinic (spec 3.4; clinic_network.realtime)."""

override_whitelisted_methods = {"frappe.realtime.has_permission": "clinic_network.realtime.has_permission"}

doc_events = {"*": {"on_change": "clinic_network.realtime.queue_list_update"}}
