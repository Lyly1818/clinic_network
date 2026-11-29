"""Platform subscription billing: $25 per clinic per month (spec 3.5, 3.6, 8, 12 Phase 2).

The platform Company invoices each clinic as an ERPNext Customer through ERPNext Subscription.
Billing reacts to lifecycle events (a new account gets its Customer and Subscription), charges the
platform's submitted invoices through the gateway adapter, and turns verified gateway webhooks
into `lifecycle.payment_succeeded` / `payment_failed`. Contract: specs/004-billing/contracts/billing.md.

Billing never edits a Clinic Account's lifecycle fields; it calls the lifecycle.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

from clinic_network import api, lifecycle
from clinic_network.billing import gateway as gateways
from clinic_network.billing.gateway import PAYMENT_FAILED, PAYMENT_METHOD_ATTACHED, PAYMENT_SUCCEEDED

SETTINGS = "Clinic Billing Settings"
PROFILE = "Clinic Billing Profile"
EVENT = "Clinic Billing Event"
ITEM_CODE = "Clinic Network Subscription"
PLAN_NAME = "Clinic Network Monthly"

APPLIED, STALE, IGNORED, REJECTED, DUPLICATE = "Applied", "Stale", "Ignored", "Rejected", "Duplicate"
BILLED = (lifecycle.TRIAL, lifecycle.ACTIVE, lifecycle.PAST_DUE, lifecycle.SUSPENDED)
INVOICE_FIELDS = (
	"name",
	"company",
	"customer",
	"docstatus",
	"grand_total",
	"outstanding_amount",
	"currency",
)


# --- settings and plan ---------------------------------------------------------------------------


def settings():
	return frappe.get_cached_doc(SETTINGS)


def enabled() -> bool:
	s = settings()
	return bool(s.enabled and s.platform_company)


def ensure_plan(s) -> None:
	"""Clinic Billing Settings on_update: the one item and Subscription Plan, at the set price."""
	with api.cross_clinic(_("billing: keep the platform's subscription plan")):
		item = s.item or frappe.db.exists("Item", ITEM_CODE)
		if not item:
			# Platform reference data, written only from the platform's own settings form.
			item = _new_item().insert(ignore_permissions=True).name
		plan_name = s.plan or frappe.db.exists("Subscription Plan", PLAN_NAME)
		if not plan_name:
			plan = frappe.get_doc(
				{
					"doctype": "Subscription Plan",
					"plan_name": PLAN_NAME,
					"item": item,
					"price_determination": "Fixed Rate",
					"cost": flt(s.monthly_price),
					"currency": s.currency,
					"billing_interval": "Month",
					"billing_interval_count": 1,
				}
			)
			plan.insert(ignore_permissions=True)
			plan_name = plan.name
		else:
			plan = frappe.get_doc("Subscription Plan", plan_name)
			if flt(plan.cost) != flt(s.monthly_price) or plan.currency != s.currency:
				plan.cost, plan.currency = flt(s.monthly_price), s.currency
				plan.flags.ignore_permissions = True
				plan.save()
	if (s.item, s.plan) != (item, plan_name):
		frappe.db.set_single_value(SETTINGS, {"item": item, "plan": plan_name})
		frappe.clear_document_cache(SETTINGS)


def _new_item():
	item_group = "Services" if frappe.db.exists("Item Group", "Services") else _leaf("Item Group")
	item = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": ITEM_CODE,
			"item_name": ITEM_CODE,
			"item_group": item_group,
			"stock_uom": "Nos",
			"is_stock_item": 0,
			"include_item_in_manufacturing": 0,
			"description": _("Clinic Network subscription, per clinic per month (no per-provider charge)"),
		}
	)
	return item


def _leaf(doctype: str) -> str | None:
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="lft asc")


# --- running ERPNext's accounting as the system ----------------------------------------------------


@contextmanager
def _system(reason: str):
	"""ERPNext's own accounting code checks the session user's permissions (get_payment_entry,
	invoice save during Subscription processing). Billing has authorised its actor before this (a
	verified webhook signature, its own queued job), so the work runs as Administrator inside a
	logged cross_clinic block. Never used for a signed-in user's request: set_user resets the
	request's session and form_dict."""
	user = frappe.session.user
	with api.cross_clinic(reason):
		# Reviewed: only after billing has authorised the actor itself (see the docstring).
		if user != "Administrator":
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser
		try:
			yield
		finally:
			if user != "Administrator":
				frappe.set_user(user)  # nosemgrep: frappe-setuser


# --- signup: Customer, Subscription, profile ----------------------------------------------------


def on_lifecycle_event(event, method=None):
	"""Clinic Lifecycle Event after_insert. Never raises for a billing problem: a signup or a
	cancellation must not fail because of billing; the daily reconciliation repairs it."""
	if event.event != lifecycle.TRANSITION:
		return
	if not event.from_status:
		if enabled():
			frappe.enqueue(
				"clinic_network.billing.setup_clinic", company=event.company, enqueue_after_commit=True
			)
		return
	if event.to_status == lifecycle.CANCELLED:
		_safely(_set_subscription, event.company, active=False)
	elif event.from_status == lifecycle.CANCELLED and event.to_status == lifecycle.ACTIVE:
		_safely(_set_subscription, event.company, active=True)


def _safely(fn, *args, **kwargs):
	savepoint = "clinic_billing_listener"
	frappe.db.savepoint(savepoint)
	try:
		fn(*args, **kwargs)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(title=_("Clinic billing: {0} failed").format(fn.__name__))


def _set_subscription(company: str, active: bool) -> None:
	name = frappe.db.get_value(PROFILE, company, "subscription")
	if not name:
		return
	with api.cross_clinic(_("billing: follow the clinic's lifecycle on its subscription")):
		sub = frappe.get_doc("Subscription", name)
		sub.flags.ignore_permissions = True  # the platform's own record; the actor is the lifecycle
		if not active and sub.status != "Cancelled":
			sub.cancel_subscription()
		elif active and sub.status == "Cancelled":
			sub.restart_subscription()


def setup_clinic(company: str) -> None:
	"""Background job (after the signup commits), and the daily reconciliation. Idempotent."""
	if not enabled():
		return
	s = settings()
	if company == s.platform_company or not frappe.db.exists("Clinic Account", company):
		return
	with _system(_("billing: set up a clinic's subscription")):
		# Locked: the signup job and the daily reconciliation must not both create a Customer.
		account = frappe.db.get_value(
			"Clinic Account",
			company,
			["company", "clinic_name", "status", "customer", "trial_ends_on", "created_on", "creation"],
			as_dict=True,
			for_update=True,
		)
		if account.status not in BILLED:
			return
		profile = _profile(company)
		customer = profile.customer or account.customer or _make_customer(account, s)
		if account.customer != customer:
			frappe.db.set_value("Clinic Account", company, "customer", customer, update_modified=False)
		if profile.customer != customer or not profile.gateway:
			profile.customer, profile.gateway = customer, profile.gateway or s.gateway
			profile.save()
		if not profile.subscription or not frappe.db.exists("Subscription", profile.subscription):
			profile.subscription = _open_subscription(customer, s) or _make_subscription(customer, account, s)
			profile.save()
	if not profile.gateway_customer:
		frappe.enqueue(
			"clinic_network.billing.ensure_gateway_customer", company=company, enqueue_after_commit=True
		)


def _profile(company: str):
	if frappe.db.exists(PROFILE, company):
		return frappe.get_doc(PROFILE, company)
	return frappe.get_doc({"doctype": PROFILE, "company": company}).insert()


def _make_customer(account, s) -> str:
	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": account.clinic_name or account.company,
			"customer_type": "Company",
			"customer_group": frappe.db.get_single_value("Selling Settings", "customer_group")
			or _leaf("Customer Group"),
			"territory": frappe.db.get_single_value("Selling Settings", "territory") or _leaf("Territory"),
			"default_currency": s.currency,
			"company": s.platform_company,  # the platform's customer, not a record of the clinic
		}
	)
	customer.insert()
	return customer.name


def _open_subscription(customer: str, s) -> str | None:
	"""The customer's existing, not cancelled Subscription (a profile lost after setup)."""
	return frappe.db.get_value(
		"Subscription",
		{
			"party_type": "Customer",
			"party": customer,
			"company": s.platform_company,
			"status": ["!=", "Cancelled"],
		},
		"name",
	)


def _make_subscription(customer: str, account, s) -> str:
	start = getdate(account.created_on or account.creation or today())
	sub = frappe.get_doc(
		{
			"doctype": "Subscription",
			"party_type": "Customer",
			"party": customer,
			"company": s.platform_company,
			"start_date": start,
			"plans": [{"plan": s.plan, "qty": 1}],
			"generate_invoice_at": "Beginning of the current subscription period",
			"submit_invoice": 1,
			"days_until_due": 0,
			"sales_tax_template": s.sales_tax_template,
		}
	)
	if account.status == lifecycle.TRIAL and account.trial_ends_on:
		# Free from signup through the day before the lifecycle ends the trial: the first paid
		# period, and its invoice, start on trial_ends_on. Length = trial_days.
		sub.trial_period_start = start
		sub.trial_period_end = add_days(account.trial_ends_on, -1)
	sub.insert()
	return sub.name


def ensure_gateway_customer(company: str) -> None:
	"""Background job: the gateway's customer for the clinic (an external call)."""
	if not frappe.db.exists(PROFILE, company):
		return
	with _system(_("billing: create the clinic's gateway customer")):
		profile = frappe.get_doc(PROFILE, company, for_update=True)
		if profile.gateway_customer:
			return
		account = frappe.db.get_value(
			"Clinic Account", company, ["clinic_name", "primary_contact"], as_dict=True
		)
		adapter = gateways.get(profile.gateway or settings().gateway)
		profile.gateway_customer = adapter.create_customer(
			reference=company,
			name=(account or {}).get("clinic_name") or company,
			email=(account or {}).get("primary_contact"),
		)
		profile.save()
		_queue_unpaid(profile.customer)


def daily() -> None:
	"""Repair what a lost job or a late enable left out: every billed clinic gets its setup."""
	if not enabled():
		return
	for company in frappe.get_all("Clinic Account", filters={"status": ["in", BILLED]}, pluck="company"):
		profile = frappe.db.get_value(PROFILE, company, ["subscription", "gateway_customer"], as_dict=True)
		if profile and profile.subscription and profile.gateway_customer:
			continue
		savepoint = "clinic_billing_daily"
		frappe.db.savepoint(savepoint)
		try:
			setup_clinic(company)
			ensure_gateway_customer(company)
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(title=_("Clinic billing: setup failed for {0}").format(company))


# --- charging ------------------------------------------------------------------------------------


def queue_charge(doc, method=None):
	"""Sales Invoice on_submit: charge the platform's invoice to a clinic, after commit."""
	if not enabled() or doc.company != settings().platform_company:
		return
	if not frappe.db.exists(PROFILE, {"customer": doc.customer}):
		return
	frappe.enqueue("clinic_network.billing.charge_invoice", invoice=doc.name, enqueue_after_commit=True)


def _queue_unpaid(customer: str | None) -> None:
	if not customer:
		return
	for invoice in frappe.get_all(
		"Sales Invoice",
		filters={
			"customer": customer,
			"company": settings().platform_company,
			"docstatus": 1,
			"outstanding_amount": [">", 0],
		},
		pluck="name",
		order_by="posting_date asc",
	):
		frappe.enqueue("clinic_network.billing.charge_invoice", invoice=invoice, enqueue_after_commit=True)


def minor_units(amount) -> int:
	"""Gateway amounts are integers in the currency's minor unit (cents)."""
	return round(flt(amount) * 100)


def charge_invoice(invoice: str) -> str | None:
	"""Background job: ask the gateway to collect an unpaid platform invoice. The outcome arrives
	by webhook. One charge per attempt: a new attempt starts only after a failure was recorded."""
	with _system(_("billing: charge a platform invoice")):
		inv = frappe.db.get_value("Sales Invoice", invoice, INVOICE_FIELDS, as_dict=True)
		if not inv or inv.docstatus != 1 or inv.company != settings().platform_company:
			return None
		if flt(inv.outstanding_amount) <= 0:
			return None
		profile = frappe.db.get_value(
			PROFILE, {"customer": inv.customer}, ["gateway", "gateway_customer"], as_dict=True
		)
		if not profile or not profile.gateway_customer:
			return None  # ensure_gateway_customer queues the unpaid invoices once the customer exists
		attempt = frappe.db.count(
			EVENT, {"invoice": inv.name, "event_type": PAYMENT_FAILED, "outcome": ["in", (APPLIED, STALE)]}
		)
		return gateways.get(profile.gateway).charge(
			customer=profile.gateway_customer,
			amount=minor_units(inv.outstanding_amount),
			currency=inv.currency,
			reference=inv.name,
			idempotency_key=f"invoice:{inv.name}:attempt-{attempt}",
		)


# --- webhooks ------------------------------------------------------------------------------------


def _seen(name: str) -> bool:
	return bool(frappe.db.exists(EVENT, name))


def apply_event(event: gateways.GatewayEvent, gateway: str) -> str:
	"""Apply one verified gateway event (contracts/billing.md "Applying an event"). Returns the outcome."""
	name = f"{gateway}:{event.id}"
	if _seen(name):
		return DUPLICATE
	with _system(_("billing: verified payment webhook")):
		profile_name = frappe.db.get_value(
			PROFILE, {"gateway": gateway, "gateway_customer": event.customer}, "name", for_update=True
		)
		if _seen(name):  # a concurrent delivery finished while this one waited for the lock
			return DUPLICATE
		savepoint = "clinic_billing_event"
		frappe.db.savepoint(savepoint)
		try:
			if not profile_name:
				outcome, detail, company = IGNORED, "Unknown gateway customer", None
			else:
				profile = frappe.get_doc(PROFILE, profile_name)
				company = profile.company
				outcome, detail = _apply(profile, event)
			_record(gateway, event, company, outcome, detail)
		except frappe.DuplicateEntryError:
			frappe.db.rollback(save_point=savepoint)
			return DUPLICATE
	return outcome


def _apply(profile, event) -> tuple[str, str]:
	if event.type == PAYMENT_METHOD_ATTACHED:
		profile.payment_method_on_file = 1
		profile.save()
		_queue_unpaid(profile.customer)
		return APPLIED, ""
	if event.type not in (PAYMENT_SUCCEEDED, PAYMENT_FAILED):
		return IGNORED, "Event type not handled"
	inv = _clinic_invoice(profile, event.invoice)
	if not inv:
		return REJECTED, "Not a submitted platform invoice of this clinic"
	succeeded = event.type == PAYMENT_SUCCEEDED
	if succeeded:
		refusal = _book_payment(inv, event)
		if refusal:
			return refusal
	elif flt(inv.outstanding_amount) <= 0:
		return STALE, "The invoice is already paid"
	rank = 1 if succeeded else 0
	if profile.last_event_id and (event.created, rank) <= (
		cint(profile.last_event_created),
		cint(profile.last_event_rank),
	):
		return STALE, "Older than the last payment event applied to this clinic"
	_remember(profile, event.created, rank, event.id, "Succeeded" if succeeded else "Failed")
	try:
		if succeeded:
			reason = _("Payment {0} for invoice {1} succeeded").format(event.payment, inv.name)
			lifecycle.payment_succeeded(profile.company, reason)
		else:
			reason = _("Payment for invoice {0} failed").format(inv.name)
			lifecycle.payment_failed(profile.company, reason)
	except lifecycle.IllegalTransition:
		frappe.clear_last_message()
		return IGNORED, "The clinic is cancelled or archived; a payment doesn't reactivate it"
	return APPLIED, ""


def _clinic_invoice(profile, name: str | None):
	if not name:
		return None
	inv = frappe.db.get_value("Sales Invoice", name, INVOICE_FIELDS, as_dict=True)
	if (
		not inv
		or inv.docstatus != 1
		or inv.company != settings().platform_company
		or not profile.customer
		or inv.customer != profile.customer
	):
		return None
	return inv


def _book_payment(inv, event) -> tuple[str, str] | None:
	"""A Payment Entry for the gateway payment, once. Returns an (outcome, detail) refusal or None."""
	if not event.payment:
		return REJECTED, "No gateway payment id"
	if frappe.db.exists("Payment Entry", {"reference_no": event.payment, "docstatus": 1}):
		return None  # booked by an earlier event for the same payment
	if flt(inv.outstanding_amount) <= 0:
		return IGNORED, "The invoice is already paid: possible double charge, for a person to refund"
	if (
		event.amount != minor_units(inv.outstanding_amount)
		or (event.currency or "").upper() != (inv.currency or "").upper()
	):
		return REJECTED, "Amount or currency doesn't match the invoice"
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	entry = get_payment_entry("Sales Invoice", inv.name, bank_account=settings().deposit_account or None)
	entry.reference_no = event.payment
	entry.reference_date = today()
	entry.remarks = _("Gateway payment {0} for {1}").format(event.payment, inv.name)
	entry.insert()
	entry.submit()
	return None


def _remember(profile, created: int, rank: int, event_id: str, status: str) -> None:
	profile.last_event_created = created
	profile.last_event_rank = rank
	profile.last_event_id = event_id
	profile.last_payment_status = status
	profile.save()


def _record(gateway: str, event, company: str | None, outcome: str, detail: str) -> None:
	frappe.get_doc(
		{
			"doctype": EVENT,
			"gateway": gateway,
			"event_id": event.id,
			"event_type": event.type,
			"outcome": outcome,
			"detail": detail,
			"company": company,
			"invoice": event.invoice,
			"payment": event.payment,
			"amount": event.amount,
			"currency": event.currency,
			"occurred_at": event.created,
			"received_at": now_datetime(),
		}
	).insert()
