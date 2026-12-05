"""Public signup page, platform host only (spec 3.5; specs/003-provisioning US1)."""

import frappe
from frappe import _
from frappe.utils import cint, flt, fmt_money

from clinic_network import domains, provisioning, tenancy
from clinic_network.billing import plans

no_cache = 1


def get_context(context):
	if tenancy.request_clinic():
		raise frappe.PageDoesNotExistError
	settings = domains.settings()
	context.no_cache = 1
	context.title = _("Sign up your clinic")
	context.signup_open = bool(cint(settings.signup_enabled) and domains.platform_domain())
	context.platform_domain = domains.platform_domain()
	context.countries = provisioning.allowed_countries()
	context.default_country = settings.default_country or "United States"
	# A1c: the plan choice, the default selected
	context.plans = [
		{
			**p,
			"price": fmt_money(p["monthly_price"], currency=p["currency"])
			if flt(p["monthly_price"])
			else None,
		}
		for p in plans.on_sale()
	]
	context.default_plan = plans.default_for_signup()
