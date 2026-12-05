"""What a clinic admin sees and does about its own subscription (card A2; spec 3.5, 3.6).

The clinic is always `api.current_clinic()` (the request's address), never an argument, and the
caller must be a member of that clinic who holds Clinic Admin or is the account's primary contact.
Invoices are the platform's: read with a field allow-list, filtered to the clinic's own Customer.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, formatdate, get_url, today

from clinic_network import api, billing, lifecycle, tenancy
from clinic_network.billing import plan_change, plans

ADMIN_ROLE = "Clinic Admin"
INVOICE_FIELDS = [
	"name",
	"posting_date",
	"from_date",
	"to_date",
	"grand_total",
	"outstanding_amount",
	"currency",
	"status",
]


def _clinic_for_admin() -> str:
	clinic, user = api.current_clinic(), frappe.session.user
	kind, member_of = tenancy.access(user) if user != "Guest" else (None, None)
	if clinic and kind == tenancy.CLINIC and member_of == clinic:
		if ADMIN_ROLE in frappe.get_roles(user):
			return clinic
		if frappe.db.get_value("Clinic Account", clinic, "primary_contact") == user:
			return clinic
	frappe.throw(_("Only the clinic's admin can manage its subscription."), frappe.PermissionError)


@frappe.whitelist(methods=["GET"])
def overview() -> dict:
	company = _clinic_for_admin()
	profile = (
		frappe.db.get_value(
			billing.PROFILE,
			company,
			["customer", "payment_method_on_file", "payment_method_label", "last_payment_status"],
			as_dict=True,
		)
		or frappe._dict()
	)
	invoices = []
	if profile.customer:
		invoices = frappe.get_all(
			"Sales Invoice",
			filters={
				"customer": profile.customer,
				"company": billing.settings().platform_company,
				"docstatus": 1,
			},
			fields=INVOICE_FIELDS,
			order_by="posting_date desc",
			limit=36,
		)
	plan = frappe.db.get_value(
		"Clinic Account", company, ["plan_code", "pending_plan_code", "plan_changes_on"], as_dict=True
	)
	return {
		"plan_code": plan.plan_code,
		"pending_plan_code": plan.pending_plan_code or None,
		"plan_changes_on": plan.plan_changes_on or None,
		"status": lifecycle.status_of(company),
		"deadlines": lifecycle.deadlines(company),
		"payment_method_on_file": bool(profile.payment_method_on_file),
		"payment_method_label": profile.payment_method_label or None,
		"last_payment_status": profile.last_payment_status or None,
		"invoices": invoices,
	}


@frappe.whitelist(methods=["POST"])
def payment_method_url() -> str:
	company = _clinic_for_admin()
	profile = frappe.db.get_value(
		billing.PROFILE, company, ["gateway", "gateway_customer", "customer"], as_dict=True
	)
	if not profile or not profile.gateway_customer:
		frappe.throw(_("Billing for this clinic is still being set up. Please try again later."))
	adapter = billing.gateways.get(profile.gateway)
	try:
		return adapter.payment_method_url(
			customer=profile.gateway_customer,
			return_url=get_url("/app/clinic-billing"),
			currency=frappe.db.get_value("Customer", profile.customer, "default_currency"),
		)
	except billing.gateways.GatewayError:
		# The provider's own message is for a person (Error Log), not for the clinic.
		frappe.log_error(title=_("Clinic billing: the card page couldn't be opened"), defer_insert=True)
		frappe.throw(_("The payment provider couldn't be reached. Please try again later."))


@frappe.whitelist(methods=["GET"])
def plans_on_sale() -> list[dict]:
	"""The plans the clinic may move to (A1b): price, currency and features of each row on sale."""
	_clinic_for_admin()
	return plans.on_sale()


@frappe.whitelist(methods=["POST"])
def change_plan(plan_code: str) -> dict:
	"""Moving up is at once, moving down at the end of the paid period (specs/034-solo-plans/
	a1b-change-plan.md). The clinic is the request's, never an argument."""
	company = _clinic_for_admin()
	return plan_change.change_plan(company, plan_code)


def _terms() -> dict:
	export_until = add_days(today(), lifecycle.PURGE_AFTER_DAYS)
	message = _(
		"Cancelling ends your clinic's subscription today. For the next {0} days, until {1}, your "
		"team can still sign in, but only to download a full export of the clinic's data. After that "
		"the data is deleted for good. Keeping that export is the clinic's responsibility."
	).format(lifecycle.PURGE_AFTER_DAYS, formatdate(export_until))
	return {"message": message, "export_until": export_until}


@frappe.whitelist(methods=["GET"])
def cancel_terms() -> dict:
	_clinic_for_admin()
	return _terms()


@frappe.whitelist(methods=["POST"])
def cancel_subscription(acknowledge_export_window: int | str = 0) -> dict:
	company = _clinic_for_admin()
	terms = _terms()
	if not cint(acknowledge_export_window):
		frappe.throw(terms["message"], title=_("Confirm the 90-day export window"))
	lifecycle.cancel(company, _("Cancelled by the clinic's admin {0}").format(frappe.session.user), "Clinic")
	return terms
