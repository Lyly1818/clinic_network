"""/clinic-inbound-message?name=…: one client's WhatsApp message, for the clinic's practitioners and
admins (specs/036-messaging, contract §4; spec-a3c)."""

import frappe

no_cache = 1


def get_context(context):
	from clinic_network.messaging.inbound import page_context

	context.message = page_context(frappe.form_dict.get("name"))
	context.no_cache = 1
	context.no_breadcrumbs = True
