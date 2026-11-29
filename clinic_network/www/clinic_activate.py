"""The new clinic admin's activation page, on the clinic's own address only: a button posts the
token (link scanners only GET it), then the browser goes on to Frappe's set-password page."""

import re

import frappe
from frappe import _

from clinic_network import tenancy

no_cache = 1


def get_context(context):
	if not tenancy.request_clinic():
		raise frappe.PageDoesNotExistError
	context.no_cache = 1
	context.title = _("Activate your clinic account")
	token = frappe.form_dict.get("token") or ""
	context.token = token if isinstance(token, str) and re.fullmatch(r"[\w-]{1,100}", token) else ""
