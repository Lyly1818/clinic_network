"""Email confirmation page: a button posts the token (link scanners only GET it)."""

import re

import frappe
from frappe import _

from clinic_network import tenancy

no_cache = 1


def get_context(context):
	if tenancy.request_clinic():
		raise frappe.PageDoesNotExistError
	context.no_cache = 1
	# the address holds the token: nothing this page loads (a site's scripts, fonts, tracking) gets it
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	context.title = _("Confirm your clinic sign-up")
	token = frappe.form_dict.get("token") or ""
	context.token = token if isinstance(token, str) and re.fullmatch(r"[\w-]{1,100}", token) else ""
