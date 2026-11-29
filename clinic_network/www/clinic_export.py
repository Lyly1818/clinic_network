"""/clinic-export: what a signed-in member of a Cancelled clinic reaches (spec 3.6)."""

import frappe
from frappe import _

no_cache = 1


def get_context(context):
	if frappe.session.user == "Guest":
		frappe.throw(_("Please sign in to download your clinic's data."), frappe.PermissionError)
	from clinic_network.suspension import export_page_context

	context.update(export_page_context())
	context.no_breadcrumbs = True
