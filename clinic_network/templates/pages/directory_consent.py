"""/directory-consent: a practitioner's own page to consent to, or withdraw from, the public
directory (specs/007-directory, FR-008). On their clinic's address, signed in as the user linked to
their Healthcare Practitioner record. Shows only what directory.proposal_for() returns for them."""

import frappe
from frappe import _
from frappe.utils import format_datetime

from clinic_network import directory, tenancy

no_cache = 1
sitemap = 0


def get_context(context):
	if not tenancy.request_clinic():
		raise frappe.PageDoesNotExistError  # a clinic page: never on the platform's address
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/directory-consent"
		raise frappe.Redirect
	context.proposal = directory.proposal_for()
	consent = context.proposal and context.proposal.consent
	context.consented_on = format_datetime(consent.consented_on) if consent else None
	context.given = frappe.get_all(
		directory.CONSENT,
		filters={"user": frappe.session.user, "status": directory.GIVEN},
		fields=["published_name", "clinic_name", "consented_on"],
		order_by="consented_on desc",
	)
	context.title = _("Directory consent")
	context.no_breadcrumbs = True
