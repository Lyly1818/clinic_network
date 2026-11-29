"""The new clinic admin's activation page, on the clinic's platform subdomain only: a button posts the
token (link scanners only GET it), then the browser goes on to Frappe's set-password page."""

import re

import frappe
from frappe import _

from clinic_network import domains, tenancy

no_cache = 1


def get_context(context):
	# only on a clinic's platform subdomain: the address activation links are sent to
	host = tenancy.normalise_host(frappe.local.request.host)
	if not tenancy.request_clinic() or domains.platform_label(host) is None:
		raise frappe.PageDoesNotExistError
	context.no_cache = 1
	# the address holds the token: nothing this page loads (a site's scripts, fonts, tracking) gets it
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	context.title = _("Activate your clinic account")
	token = frappe.form_dict.get("token") or ""
	context.token = token if isinstance(token, str) and re.fullmatch(r"[\w-]{1,100}", token) else ""
