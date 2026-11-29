"""/directory: the public directory of clinics and providers, on the platform's own domain only
(spec 3.5; specs/007-directory). Renders directory.public_entries(): nothing else is read."""

import frappe
from frappe import _
from frappe.utils import cint

from clinic_network import directory, tenancy

no_cache = 1
sitemap = 0


def get_context(context):
	# Only on Clinic Provisioning Settings.platform_domain: a clinic's own site never lists other
	# clinics, and neither does any other host pointed at the site (an unverified custom domain).
	if tenancy.request_clinic() or not directory.on_platform_host():
		raise frappe.PageDoesNotExistError
	q = frappe.form_dict.get("q")
	q = q.strip()[:100] if isinstance(q, str) else ""
	virtual = bool(cint(frappe.form_dict.get("virtual")))
	context.entries = directory.public_entries(q=q or None, virtual=virtual)
	context.q = q
	context.virtual = virtual
	context.title = _("Find a clinic")
	context.no_breadcrumbs = True
