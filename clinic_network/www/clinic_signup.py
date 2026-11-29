"""Public signup page, platform host only (spec 3.5; specs/003-provisioning US1)."""

import frappe
from frappe import _
from frappe.utils import cint

from clinic_network import domains, tenancy

no_cache = 1


def get_context(context):
	if tenancy.request_clinic():
		raise frappe.PageDoesNotExistError
	settings = domains.settings()
	context.no_cache = 1
	context.title = _("Sign up your clinic")
	context.signup_open = bool(cint(settings.signup_enabled) and domains.platform_domain())
	context.platform_domain = domains.platform_domain()
	context.countries = frappe.get_all("Country", pluck="name", order_by="name asc")
	context.default_country = settings.default_country or "United States"
