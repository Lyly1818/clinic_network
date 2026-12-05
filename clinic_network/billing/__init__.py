"""Platform subscription billing: $25 per clinic per month (spec 3.5, 3.6, 8, 12 Phase 2).

The platform Company invoices each clinic as an ERPNext Customer through ERPNext Subscription.
Billing reacts to lifecycle events (a new account gets its Customer and Subscription), charges the
platform's submitted invoices through the gateway adapter, and turns verified gateway webhooks
into `lifecycle.payment_succeeded` / `payment_failed`. Contract: specs/004-billing/contracts/billing.md.

Billing never edits a Clinic Account's lifecycle fields; it calls the lifecycle.
"""

import hashlib
import hmac
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import frappe
from frappe import _
from frappe.utils import (
	cint,
	convert_utc_to_system_timezone,
	escape_html,
	flt,
	format_datetime,
	getdate,
	now_datetime,
	today,
)

from clinic_network import api, crypto, lifecycle, tenancy, transaction
from clinic_network.billing import gateway as gateways

# paystack is imported for its side effect: it registers the Paystack gateway in gateway.GATEWAYS.
from clinic_network.billing import paystack, plans
from clinic_network.billing.gateway import PAYMENT_FAILED, PAYMENT_METHOD_ATTACHED, PAYMENT_SUCCEEDED
from clinic_network.transaction import TransactionLost

SETTINGS = "Clinic Billing Settings"
PROFILE = "Clinic Billing Profile"
EVENT = "Clinic Billing Event"
ATTEMPT = "Clinic Billing Charge Attempt"
ITEM_CODE = "Clinic Network Subscription"
PLAN_NAME = "Clinic Network Monthly"

APPLIED, STALE, IGNORED, REJECTED, DUPLICATE = "Applied", "Stale", "Ignored", "Rejected", "Duplicate"
# A charge attempt's status (specs/043-paystack-lost-charge)
STARTED, ANSWERED, NO_CHARGE, NEEDS_PERSON = "Started", "Answered", "No charge", "Needs a person"
READ_AGAIN_AFTER = timedelta(hours=1)  # the job and the webhook have had their chance
GIVE_UP_AFTER = timedelta(days=3)  # still undecided or unreadable: a person looks
ATTEMPT_FIELDS = (
	"name",
	"gateway",
	"idempotency_key",
	"invoice",
	"gateway_customer",
	"payment",
	"card",
	"status",
	"started_at",
)
BILLED = (lifecycle.TRIAL, lifecycle.ACTIVE, lifecycle.PAST_DUE, lifecycle.SUSPENDED)
INVOICE_FIELDS = (
	"name",
	"company",
	"customer",
	"docstatus",
	"grand_total",
	"outstanding_amount",
	"currency",
	"subscription",
)


# --- settings and plan ---------------------------------------------------------------------------


def settings():
	return frappe.get_cached_doc(SETTINGS)


def enabled() -> bool:
	s = settings()
	return bool(s.enabled and s.platform_company)


ensure_plans_seeded = plans.ensure_plans_seeded


def billed(company: str) -> bool:
	"""Whether billing acts for the clinic (data model, "Billed"): a billed status and a paid plan.
	An empty `plan_code` (before the patch) counts as paid, so billing fails safe."""
	account = frappe.db.get_value("Clinic Account", company, ["status", "plan_code"], as_dict=True)
	return bool(account) and account.status in BILLED and plans.is_paid(account.plan_code)


def ensure_plans(s) -> None:
	"""Clinic Billing Settings on_update: the item, and one ERPNext Subscription Plan per paid plan
	row at its price. The Clinic row keeps "Clinic Network Monthly", so current subscriptions keep
	their plan. A price change applies to every clinic on the plan from its next invoice (ERPNext
	reads the plan's cost when it creates each invoice)."""
	with api.cross_clinic(_("billing: keep the platform's subscription plans")):
		item = s.item or frappe.db.exists("Item", ITEM_CODE)
		if not item:
			# Platform reference data, written only from the platform's own settings form.
			item = _new_item().insert(ignore_permissions=True).name
	for row in s.get("plans") or []:
		if flt(row.monthly_price) > 0 and row.currency:
			_ensure_row_plan(row, item, s)
	if s.item != item:
		frappe.db.set_single_value(SETTINGS, "item", item)
	frappe.clear_document_cache(SETTINGS)


def _ensure_row_plan(row, item: str, s) -> None:
	# Each plan row's own block: Semgrep sees the ignore_permissions calls inside it.
	with api.cross_clinic(_("billing: keep a plan row's subscription plan")):
		# Named by the plan code, never the label: a label is free text and could name another
		# plan's Subscription Plan (review of #68, 2).
		plan_name = plans.SUBSCRIPTION_PLAN_PREFIX + row.plan_code
		name = row.subscription_plan
		if not name and row.plan_code == plans.CLINIC:
			name = s.plan or frappe.db.exists("Subscription Plan", PLAN_NAME)
		# ours by name: the row lost its link (a restored backup, rows seeded again)
		name = name or frappe.db.exists("Subscription Plan", plan_name)
		if name and any(o.subscription_plan == name for o in s.plans if o is not row):
			frappe.throw(_("The {0} plan's subscription plan belongs to another plan.").format(row.label))
		if not name:
			plan = frappe.get_doc(
				{
					"doctype": "Subscription Plan",
					"plan_name": plan_name,
					"item": item,
					"price_determination": "Fixed Rate",
					"cost": flt(row.monthly_price),
					"currency": row.currency,
					"billing_interval": "Month",
					"billing_interval_count": 1,
				}
			)
			plan.insert(ignore_permissions=True)
			name = plan.name
		else:
			plan = frappe.get_doc("Subscription Plan", name)
			if flt(plan.cost) != flt(row.monthly_price) or plan.currency != row.currency:
				plan.cost, plan.currency = flt(row.monthly_price), row.currency
				plan.flags.ignore_permissions = True
				plan.save()
		if row.subscription_plan != name:
			row.subscription_plan = name  # and in memory: a later save in this request keeps it
			frappe.db.set_value(
				"Clinic Billing Plan", row.name, "subscription_plan", name, update_modified=False
			)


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


def refuse_platform_clinic(doc, method=None):
	"""Clinic Account validate: the platform Company that invoices the clinics is never a clinic."""
	platform = frappe.db.get_single_value(SETTINGS, "platform_company")
	if platform and doc.company == platform:
		frappe.throw(_("The platform Company can't be a clinic."))


def refuse_cancel_after_grace(doc, method=None):
	"""Subscription Settings validate: while billing is on, ERPNext mustn't cancel an unpaid
	Subscription by itself; the clinic's lifecycle decides."""
	if cint(doc.get("cancel_after_grace")) and enabled():
		frappe.throw(_("Cancel After Grace Period stays off while clinic billing is enabled."))


# --- running ERPNext's accounting as the system ----------------------------------------------------


@contextmanager
def _system(reason: str):
	"""ERPNext's own accounting code checks the session user's permissions (get_payment_entry,
	invoice save during Subscription processing). Billing has authorised its actor before this (a
	verified webhook signature, its own queued job), so the work runs as Administrator inside a
	logged cross_clinic block. Never used for a signed-in user's request: set_user resets the
	request's session and form_dict."""
	user = frappe.session.user
	if tenancy.in_request() and user not in ("Guest", "Administrator"):
		frappe.throw(
			_("Billing's system work doesn't run in a signed-in user's request."), frappe.PermissionError
		)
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
		if enabled() and billed(event.company):
			frappe.enqueue(
				"clinic_network.billing.setup_clinic", company=event.company, enqueue_after_commit=True
			)
		return
	if event.to_status == lifecycle.CANCELLED:
		_safely(_cancel_subscription, event.company)
	elif event.from_status == lifecycle.CANCELLED and enabled() and billed(event.company):
		# A new Subscription from today, by the setup job after commit. Not ERPNext's
		# restart_subscription: it keeps start_date, so its next period ends before it starts and
		# can_generate_new_invoice never lets it invoice again.
		frappe.enqueue(
			"clinic_network.billing.setup_clinic", company=event.company, enqueue_after_commit=True
		)


def db_error_code(error: BaseException | None) -> int | None:
	"""The MariaDB error code behind an exception, following its cause/context chain."""
	seen = set()
	while error is not None and id(error) not in seen:
		seen.add(id(error))
		code = error.args[0] if getattr(error, "args", None) else None
		if isinstance(code, int):
			return code
		error = error.__cause__ or error.__context__
	return None


def _safely(fn, *args, **kwargs):
	"""Listener steps: a billing failure is logged and repaired daily, never raised, except when
	the database lost the transaction (transaction.atomic raises TransactionLost). Then the
	caller's work is gone too, and carrying on would commit half of it (a purge notice without
	the status change): re-raise."""
	try:
		with transaction.atomic("clinic_billing_listener"):
			fn(*args, **kwargs)
	except TransactionLost:
		raise
	except Exception:
		frappe.log_error(title=_("Clinic billing: {0} failed").format(getattr(fn, "__name__", "listener")))


def _cancel_subscription(company: str) -> None:
	name = frappe.db.get_value(PROFILE, company, "subscription")
	if not name:
		return
	with api.cross_clinic(_("billing: cancel a cancelled clinic's subscription")):
		sub = frappe.get_doc("Subscription", name)
		if sub.status != "Cancelled":
			sub.flags.ignore_permissions = True  # the platform's own record; the actor is the lifecycle
			sub.cancel_subscription()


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
			["company", "clinic_name", "status", "customer", "trial_ends_on", "plan_code"],
			as_dict=True,
			for_update=True,
		)
		if account.status not in BILLED or not plans.is_paid(account.plan_code):
			return  # a free plan: no Customer, no profile, no gateway customer
		profile = _profile(company)
		customer = profile.customer or account.customer or _make_customer(account, s)
		if account.customer != customer:
			frappe.db.set_value("Clinic Account", company, "customer", customer, update_modified=False)
		if profile.customer != customer or not profile.gateway:
			# A new clinic's gateway is its plan row's (data model, L10); an existing profile keeps its own.
			row = plans.row(account.plan_code, s)
			profile.customer = customer
			profile.gateway = profile.gateway or (row.gateway if row else None) or s.gateway
			profile.save()
		if not _running(profile.subscription):
			# None yet, lost, or cancelled (a reactivated clinic): a new one from today.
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
			"default_currency": _plan_currency(account, s),
			"company": s.platform_company,  # the platform's customer, not a record of the clinic
		}
	)
	customer.insert()
	return customer.name


def _plan_currency(account, s) -> str:
	row = plans.row(account.get("plan_code"), s)
	return (row and row.currency) or s.currency


def _running(subscription: str | None) -> bool:
	status = subscription and frappe.db.get_value("Subscription", subscription, "status")
	return bool(status) and status != "Cancelled"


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
	"""The trial is a future start date, not ERPNext's trial fields: once `trial_period_end` is set,
	ERPNext's get_current_invoice_start returns trial_period_end + 1 for every period, so only one
	invoice would ever be generated (also after restart_subscription). A future start skips
	invoicing in after_insert; the first paid period starts on trial_ends_on. Never a past start:
	a late setup must not bill (or post into) a period that has gone by."""
	start = getdate(today())
	if account.status == lifecycle.TRIAL and account.trial_ends_on:
		start = max(start, getdate(account.trial_ends_on))
	sub = frappe.get_doc(
		{
			"doctype": "Subscription",
			"party_type": "Customer",
			"party": customer,
			"company": s.platform_company,
			"start_date": start,
			"plans": [{"plan": _subscription_plan(account, s), "qty": 1}],
			"generate_invoice_at": "Beginning of the current subscription period",
			"submit_invoice": 1,
			"days_until_due": 0,
			"sales_tax_template": s.sales_tax_template,
		}
	)
	sub.insert()
	return sub.name


def _subscription_plan(account, s) -> str:
	"""The account's plan row's Subscription Plan; the settings' old one only before the patch (no
	plan_code or no row), never in place of a paid row's own (review of #68, 3)."""
	row = plans.row(account.get("plan_code"), s)
	plan = row.subscription_plan if row else s.plan
	if not plan:
		frappe.throw(_("The {0} plan has no price yet.").format(_(account.get("plan_code") or "")))
	return plan


def ensure_gateway_customer(company: str) -> None:
	"""Background job: the gateway's customer for the clinic (an external call). None for a clinic
	that isn't billed: a free plan makes no external call."""
	if not frappe.db.exists(PROFILE, company) or not billed(company):
		return
	with _system(_("billing: create the clinic's gateway customer")):
		profile = frappe.get_doc(PROFILE, company, for_update=True)
		if profile.gateway_customer:
			return
		account = frappe.db.get_value(
			"Clinic Account", company, ["clinic_name", "primary_contact"], as_dict=True
		)
		adapter = gateways.get(profile.gateway or settings().gateway)
		customer = adapter.create_customer(
			reference=company,
			name=(account or {}).get("clinic_name") or company,
			email=(account or {}).get("primary_contact"),
			idempotency_key=f"customer:{company}",
		)
		# A gateway may key its customers by email (Paystack does): two clinics with one contact
		# would share a gateway customer, and so each other's payments. A person sorts it out.
		holder = frappe.db.get_value(
			PROFILE, {"gateway": profile.gateway, "gateway_customer": customer, "name": ["!=", company]}
		)
		if holder:
			frappe.log_error(
				title=_("Clinic billing: a gateway customer is already another clinic's"),
				message=_("{0}'s gateway customer is {1}'s ({2}). Give {0} its own billing email.").format(
					company, holder, customer
				),
			)
			return
		profile.gateway_customer = customer
		profile.save()
		_queue_unpaid(profile)


def daily() -> None:
	"""Repair what a lost job, a failed listener or ERPNext itself left out of step: every billed
	clinic has its setup and a running Subscription; a cancelled or archived clinic's Subscription
	is cancelled."""
	if not enabled():
		return
	for company in frappe.get_all("Clinic Account", filters={"status": ["in", BILLED]}, pluck="company"):
		if not billed(company):
			continue
		profile = frappe.db.get_value(PROFILE, company, ["subscription", "gateway_customer"], as_dict=True)
		if not (profile and _running(profile.subscription) and profile.gateway_customer):
			_daily_step(company, _repair_setup, company)
		elif _on_another_plan(company, profile.subscription):
			_daily_step(company, sync_plan, company)  # a lost sync job after a plan change (A1b)
	for row in frappe.get_all(
		PROFILE, filters={"subscription": ["is", "set"]}, fields=["company", "subscription"]
	):
		# also a clinic on a free plan: the safety net for a move to a free plan (change_plan)
		if not billed(row.company) and _running(row.subscription):
			_daily_step(row.company, _cancel_subscription, row.company)
	unpaid_states = [lifecycle.PAST_DUE, lifecycle.SUSPENDED]
	for company in frappe.get_all(
		"Clinic Account", filters={"status": ["in", unpaid_states]}, pluck="company"
	):
		_daily_step(company, _reactivate_if_paid, company)


def _reactivate_if_paid(company: str) -> None:
	"""A Past due or Suspended clinic whose invoices were settled without a webhook (a payment
	entered by hand, a credit note) is Active again. Only once its latest invoice was settled since
	it fell behind: right after a trial ends, before its first invoice exists, it stays Past due."""
	account = frappe.db.get_value(
		"Clinic Account", company, ["status", "past_due_since"], as_dict=True, for_update=True
	)
	customer = frappe.db.get_value(PROFILE, company, "customer")
	if not account or account.status not in (lifecycle.PAST_DUE, lifecycle.SUSPENDED) or not customer:
		return
	if _open_invoices(customer):
		return
	latest = frappe.get_all(
		"Sales Invoice",
		filters={
			"customer": customer,
			"company": settings().platform_company,
			"docstatus": 1,
			"is_return": 0,
		},
		pluck="name",
		order_by="posting_date desc, creation desc",
		limit=1,
	)
	recorded = latest and _settlement_recorded(latest[0])
	# When the settlement was recorded, not its accounting date: an advance or a backdated entry
	# can be dated before the clinic fell behind although it was entered after. Compared with the
	# day the clinic fell behind (past_due_since, kept while Suspended), not status_since, which
	# moves on at suspension and would miss a payment entered on the day grace ended.
	if not recorded or not account.past_due_since or getdate(recorded) < getdate(account.past_due_since):
		return
	lifecycle.payment_succeeded(company, _("All platform invoices are paid (daily check)"))


def _settlement_recorded(invoice: str):
	"""When the invoice's last payment or credit was recorded (ERPNext's Payment Ledger row)."""
	settled = frappe.get_all(
		"Payment Ledger Entry",
		filters={
			"against_voucher_type": "Sales Invoice",
			"against_voucher_no": invoice,
			"voucher_no": ["!=", invoice],
			"delinked": 0,
		},
		pluck="creation",
		order_by="creation desc",
		limit=1,
	)
	return settled[0] if settled else None


def sync_plan(company: str) -> None:
	"""Background job after a plan change (A1b), and the daily repair: the clinic's Subscription
	follows its plan. Idempotent. A clinic that isn't billed has its running Subscription cancelled
	at once; a billed one without one is set up; one on another plan is switched, from its next
	invoice (ERPNext reads the plan's cost when it creates each invoice)."""
	if not enabled() or not frappe.db.exists("Clinic Account", company):
		return
	subscription = frappe.db.get_value(PROFILE, company, "subscription")
	if not billed(company):
		if _running(subscription):
			_cancel_subscription(company)
		return
	if not _running(subscription):
		_repair_setup(company)
		return
	with _system(_("billing: switch a clinic's subscription to its plan")):
		# The account first, locked, as setup_clinic does: two quick changes queue two jobs, and the
		# later one must read the later plan (review of #69, 4).
		account = frappe.db.get_value(
			"Clinic Account", company, ["company", "plan_code"], as_dict=True, for_update=True
		)
		wanted = _subscription_plan(account, settings())
		sub = frappe.get_doc("Subscription", subscription, for_update=True)
		if [r.plan for r in sub.plans] != [wanted]:
			sub.plans = []
			sub.append("plans", {"plan": wanted, "qty": 1})
			sub.save()  # as Administrator (_system), as setup_clinic saves it


def _on_another_plan(company: str, subscription: str) -> bool:
	plan_code = frappe.db.get_value("Clinic Account", company, "plan_code")
	row = plans.row(plan_code)
	if row is None or not row.subscription_plan:
		return False
	running = frappe.get_all(
		"Subscription Plan Detail",
		filters={"parent": subscription, "parenttype": "Subscription"},
		pluck="plan",
	)
	return running != [row.subscription_plan]


def _repair_setup(company: str) -> None:
	setup_clinic(company)
	ensure_gateway_customer(company)


def _daily_step(company: str, fn, *args, **kwargs) -> None:
	"""One clinic's repair, committed on its own (as lifecycle.daily does): a failure costs only
	that clinic, and no row lock or gateway call is held across clinics. Scheduler only."""
	try:
		with transaction.atomic("clinic_billing_daily"):
			fn(*args, **kwargs)
	except TransactionLost as e:
		if not e.rolled_back:
			raise  # the connection can't be used again: end the job
		# atomic() rolled the transaction back in full; only this clinic's step is lost (each step
		# commits on its own), so go on with the other clinics in the fresh transaction.
		frappe.log_error(title=_("Clinic billing: daily repair failed for {0}").format(company))
	except Exception:
		frappe.log_error(title=_("Clinic billing: daily repair failed for {0}").format(company))
	_commit()


def _commit() -> None:
	"""Background jobs only (daily; a charge's answer); tests replace it."""
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


# --- charging ------------------------------------------------------------------------------------


def queue_charge(doc, method=None):
	"""Sales Invoice on_submit: charge the platform's invoice to a clinic, after commit."""
	if not enabled() or doc.company != settings().platform_company:
		return
	company = frappe.db.get_value(PROFILE, {"customer": doc.customer}, "company")
	if not company or not billed(company):
		return  # not a clinic's invoice, a cancelled/archived clinic or a free plan: never charged
	frappe.enqueue("clinic_network.billing.charge_invoice", invoice=doc.name, enqueue_after_commit=True)


def _queue_unpaid(profile) -> None:
	"""Charge the clinic's unpaid invoices again (a payment method was added). Only for a clinic
	that is still billed, and never a cancelled Subscription's old debt: a person decides that."""
	if not profile.customer or not billed(profile.company):
		return
	for invoice in _open_invoices(profile.customer):
		frappe.enqueue("clinic_network.billing.charge_invoice", invoice=invoice, enqueue_after_commit=True)


def _open_invoices(customer: str) -> list[str]:
	"""The clinic's unpaid platform invoices it is billed for, oldest first, read with a locking
	read (the latest committed rows, not the transaction's snapshot: a concurrent webhook may have
	just paid one). Invoices of a cancelled Subscription are left out: that old debt is a person's
	decision (decision (c)), so it neither blocks reactivation nor is charged automatically."""
	si, sub = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Subscription")
	rows = (
		frappe.qb.from_(si)
		.left_join(sub)
		.on(sub.name == si.subscription)
		.select(si.name)
		.where(
			(si.customer == customer)
			& (si.company == settings().platform_company)
			& (si.docstatus == 1)
			& (si.outstanding_amount > 0)
			& (sub.name.isnull() | (sub.status != "Cancelled"))
		)
		.orderby(si.posting_date)
		.for_update()
		.run(as_dict=True)
	)
	return [r.name for r in rows]


def _of_cancelled_subscription(inv) -> bool:
	return (
		bool(inv.subscription)
		and frappe.db.get_value("Subscription", inv.subscription, "status") == "Cancelled"
	)


def minor_units(amount) -> int:
	"""Gateway amounts are integers in the currency's minor unit (cents)."""
	return round(flt(amount) * 100)


def charge_invoice(invoice: str) -> str | None:
	"""Background job: ask the gateway to collect an unpaid platform invoice. The outcome arrives
	by webhook, or with the gateway's answer (applied as that webhook, same event id). One charge per
	attempt: a new attempt starts only after a failure was recorded."""
	with _system(_("billing: charge a platform invoice")):
		inv = frappe.db.get_value("Sales Invoice", invoice, INVOICE_FIELDS, as_dict=True)
		if not inv or inv.docstatus != 1 or inv.company != settings().platform_company:
			return None
		if flt(inv.outstanding_amount) <= 0:
			return None
		name = frappe.db.get_value(PROFILE, {"customer": inv.customer}, "name")
		profile = frappe.get_doc(PROFILE, name) if name else None
		if not profile or not profile.gateway_customer:
			return None  # ensure_gateway_customer queues the unpaid invoices once the customer exists
		if not billed(profile.company):
			return None  # cancelled, archived or on a free plan: never charged automatically
		if _of_cancelled_subscription(inv):
			return None  # a cancelled Subscription's old debt: a person decides
		adapter = gateways.get(profile.gateway)
		# "secret" in the name: Frappe masks the variable in a traceback (developer mode)
		card_secret = profile.get_password("gateway_payment_method", raise_exception=False) or None
		if adapter.needs_payment_method and not card_secret:
			return None  # a card is added first; that queues the unpaid invoices again
		key = _attempt_key(inv.name)
		if adapter.can_verify:
			card = card_mark(card_secret)
			earlier = frappe.db.get_value(ATTEMPT, f"{adapter.name}:{key}", ATTEMPT_FIELDS, as_dict=True)
			if earlier and earlier.status != ANSWERED and earlier.card != card:
				# Sent before with another card, or before cards were recorded (specs/047): its reference
				# would read that card's answer and never charge this one.
				key = _settle_before_another_card(adapter, earlier)
				if not key:
					return None
				inv.outstanding_amount = frappe.db.get_value("Sales Invoice", inv.name, "outstanding_amount")
				if flt(inv.outstanding_amount) <= 0:
					return None  # the earlier attempt paid it
			# Recorded and committed before the call (the job has only read so far): whatever happens
			# to the answer, the daily repair can read this attempt again (specs/043).
			_start_attempt(adapter, key, profile, inv.name, card)
			_commit()
		result = adapter.charge(
			customer=profile.gateway_customer,
			amount=minor_units(inv.outstanding_amount),
			currency=inv.currency,
			reference=inv.name,
			idempotency_key=key,
			payment_method_secret=card_secret,
		)
	if result.event:
		_apply_answer(result.event, adapter.name, inv.name)
	return result.payment


def _attempt_key(invoice: str) -> str:
	"""The idempotency key of the invoice's next charge attempt. One attempt per distinct failed
	gateway payment: a second failure event for the same charge doesn't open a new attempt (that
	would charge twice)."""
	failed = frappe.get_all(
		EVENT,
		filters={
			"invoice": invoice,
			"event_type": PAYMENT_FAILED,
			"outcome": ["in", (APPLIED, STALE)],
			"payment": ["is", "set"],
		},
		pluck="payment",
	)
	return f"invoice:{invoice}:attempt-{len(set(failed))}"


def card_mark(card_secret: str | None) -> str | None:
	"""Which saved payment method an attempt was sent with (specs/047): a keyed hash, so a new card
	can be told from the old one while neither the card nor its authorization is stored. The key
	comes from this site's master key."""
	if not card_secret:
		return None
	return hmac.new(crypto.derived_key("billing-card"), card_secret.encode(), hashlib.sha256).hexdigest()[:40]


def _settle_before_another_card(adapter, earlier) -> str | None:
	"""An attempt that was sent with another card and never answered, read before a new card is
	charged (specs/047). Verify only, never a charge: a fresh reference while the earlier charge may
	still succeed could charge the invoice twice. Returns the key to charge the new card with, or
	None when it mustn't be charged now (a person is told why).

	- no transaction: the earlier card was never charged, and its reference is free: the same key;
	- a final answer: applied as the charge's answer is (the webhook's event id), the row Answered;
	  after a decline, the next attempt's key, so a fresh reference;
	- still processing, unreadable, or not this invoice's charge: None."""
	try:
		verified = adapter.verify(
			customer=earlier.gateway_customer,
			invoice=earlier.invoice,
			idempotency_key=earlier.idempotency_key,
			payment=earlier.payment,
		)
	except gateways.NotThisCharge:
		_attempt_to_person(
			earlier, _("the gateway's transaction for its reference isn't this invoice's charge")
		)
		return None
	except gateways.GatewayError:
		_new_card_waits(earlier, _("the gateway couldn't be read"))
		return None
	if not verified.found:
		return earlier.idempotency_key
	if verified.event is None:
		_new_card_waits(earlier, _("its charge is still processing at the gateway"))
		return None
	outcome = _apply_answer(verified.event, earlier.gateway, earlier.invoice)
	_close_attempt(earlier.name, ANSWERED, f"Read before another card: {verified.event.type} {outcome}")
	# Kept whatever happens next, and the key below sees what every writer recorded, such as the
	# repair recording the same decline first (review of 047, L1). The repair commits the same way.
	_commit()
	key = _attempt_key(earlier.invoice)
	if verified.event.type == PAYMENT_FAILED and key == earlier.idempotency_key:
		# The decline wasn't counted (an ignored or refused event): the same reference would only read
		# it again.
		_new_card_waits(earlier, _("its decline was recorded as {0}").format(outcome), watched=False)
		return None
	return key


def _new_card_waits(earlier, why: str, watched: bool | None = None) -> None:
	"""Tell a person the new card wasn't charged. `watched`: the daily repair still reads the
	earlier attempt (a Started row, unless the caller knows better)."""
	if watched is None:
		watched = earlier.status == STARTED
	then = (
		_("The daily repair reads the earlier attempt; once it is settled, charge")
		if watched
		else _("Check the earlier payment in the gateway, then charge")
	)
	frappe.log_error(
		title=_("Clinic billing: a new card wasn't charged"),
		message=_(
			"Invoice {0}: an earlier attempt with another card, {1} payment {2}, wasn't answered and "
			"{3}, so the new card wasn't charged (it could have charged the invoice twice). {4} the "
			"invoice again (adding the card again queues it) or book the payment by hand."
		).format(earlier.invoice, earlier.gateway, earlier.payment, why, then),
		reference_doctype="Sales Invoice",
		reference_name=earlier.invoice,
	)


def _apply_answer(event: gateways.GatewayEvent, gateway: str, invoice: str) -> str:
	"""Apply the gateway's answer to a charge as its webhook would be applied. The card was charged
	(or declined) already, and a decline may have no webhook, so the answer must not be lost:

	- commit first: the job has only read so far, and its snapshot predates the gateway call (up
	  to its timeout); a fresh transaction sees what concurrent webhooks and jobs committed since;
	- restart it when the database asks to, as the webhook endpoint does;
	- if it still fails, an Error Log tells a person which invoice and gateway payment to check."""
	from clinic_network.billing import webhook

	_commit()
	for attempt in range(1, webhook.ATTEMPTS + 1):
		try:
			return apply_event(event, gateway)
		except Exception as e:
			if attempt < webhook.ATTEMPTS and webhook.retryable(e):
				frappe.db.rollback()
				continue
			frappe.db.rollback()
			frappe.log_error(
				title=_("Clinic billing: a charge's answer needs a person"),
				message=_("Invoice {0}, {1} payment {2}: {3} not applied. Check it in the gateway.").format(
					invoice, gateway, event.payment, event.type
				),
				reference_doctype="Sales Invoice",
				reference_name=invoice,
				defer_insert=True,  # kept when the job's transaction is rolled back
			)
			raise


# --- lost answers (specs/043-paystack-lost-charge) ---------------------------------------------------


def _start_attempt(adapter, key: str, profile, invoice: str, card: str | None) -> None:
	"""The attempt's record, Started from now (review of 043, L1): a re-send is a live call again,
	whatever the row said, so the repair waits its hour and counts its 3 days from this call. An
	Answered row is left as it is: its answer is recorded, and the same reference reads it again.
	`card` is the card it is sent with (`card_mark`, specs/047)."""
	name = f"{adapter.name}:{key}"
	current = frappe.db.get_value(ATTEMPT, name, "status")
	if current is None:
		try:
			with transaction.atomic("clinic_billing_attempt"):
				frappe.get_doc(
					{
						"doctype": ATTEMPT,
						"gateway": adapter.name,
						"idempotency_key": key,
						"company": profile.company,
						"invoice": invoice,
						"gateway_customer": profile.gateway_customer,
						"payment": adapter.payment_reference(key),
						"card": card,
						"status": STARTED,
						"started_at": now_datetime(),
					}
				).insert()
		except frappe.DuplicateEntryError:
			pass  # a concurrent job for the same attempt recorded it
	elif current != ANSWERED:
		frappe.db.set_value(
			ATTEMPT, name, {"status": STARTED, "started_at": now_datetime(), "detail": None, "card": card}
		)


def repair_lost_answers() -> None:
	"""Daily (a long job: each Verify may wait for Paystack): read again each charge attempt whose
	answer was never applied, and apply it as the charge's answer is. Never charges. Each attempt is
	committed on its own; a failing one is logged with its traceback, read again tomorrow, and
	handed to a person once it is 3 days old. Scheduler only."""
	cutoff = now_datetime() - READ_AGAIN_AFTER
	for name in frappe.get_all(
		ATTEMPT,
		filters={"status": STARTED, "started_at": ["<", cutoff]},
		pluck="name",
		order_by="started_at asc",
	):
		try:
			_reread_attempt(name)
		except TransactionLost as e:
			if not e.rolled_back:
				raise  # the connection can't be used again: end the job
			_reread_failed(name)
		except Exception:
			# An answer that couldn't be applied was rolled back by _apply_answer (which told a
			# person). Anything else failed before writing, or after the answer was applied: then the
			# commit below keeps the booking, and tomorrow's run finds its event (Answered).
			_reread_failed(name)
		_commit()


def _reread_failed(name: str) -> None:
	frappe.log_error(
		title=_("Clinic billing: reading a charge attempt again failed"),
		message=f"{name}\n\n{frappe.get_traceback()}",
	)
	attempt = frappe.db.get_value(
		ATTEMPT, name, ["name", "gateway", "invoice", "payment", "status", "started_at"], as_dict=True
	)
	if attempt and attempt.status == STARTED and _overdue(attempt):
		_attempt_to_person(attempt, _("reading it again failed for 3 days"))


def _overdue(attempt) -> bool:
	return now_datetime() - attempt.started_at > GIVE_UP_AFTER


def _reread_attempt(name: str) -> None:
	attempt = frappe.db.get_value(ATTEMPT, name, ATTEMPT_FIELDS, as_dict=True)
	if not attempt or attempt.status != STARTED:
		return
	if now_datetime() - attempt.started_at < READ_AGAIN_AFTER:
		return  # sent again since it was listed (a new card, specs/047): its call may be in flight
	if attempt.payment and frappe.db.exists(
		EVENT,
		{
			"gateway": attempt.gateway,
			"payment": attempt.payment,
			"event_type": ["in", (PAYMENT_SUCCEEDED, PAYMENT_FAILED)],
		},
	):
		_close_attempt(name, ANSWERED, "")  # applied with the answer or by webhook: no call
		return
	try:
		verified = gateways.get(attempt.gateway).verify(
			customer=attempt.gateway_customer,
			invoice=attempt.invoice,
			idempotency_key=attempt.idempotency_key,
			payment=attempt.payment,
		)
	except gateways.NotThisCharge:
		_attempt_to_person(
			attempt, _("the gateway's transaction for its reference isn't this invoice's charge")
		)
		return
	except gateways.GatewayError:
		if _overdue(attempt):
			_attempt_to_person(attempt, _("the gateway couldn't be read for 3 days"))
		return  # read again tomorrow
	if not verified.found:
		# Never charged: nothing to apply, but the invoice is still unpaid and nothing charges it
		# until a new card is added (review of 043, M2).
		frappe.log_error(
			title=_("Clinic billing: an invoice wasn't charged"),
			message=_(
				"Invoice {0}: {1} has no transaction for payment {2}, so the card wasn't charged. The "
				"invoice stays unpaid until it is charged again (adding a card queues it) or paid by hand."
			).format(attempt.invoice, attempt.gateway, attempt.payment),
			reference_doctype="Sales Invoice",
			reference_name=attempt.invoice,
		)
		_close_attempt(name, NO_CHARGE, _("The gateway has no transaction for this attempt"))
	elif verified.event is None:
		if _overdue(attempt):
			_attempt_to_person(attempt, _("still undecided at the gateway after 3 days"))
	else:
		outcome = _apply_answer(verified.event, attempt.gateway, attempt.invoice)
		_close_attempt(name, ANSWERED, f"Read again: {verified.event.type} {outcome}")


def _close_attempt(name: str, status: str, detail: str) -> None:
	frappe.db.set_value(ATTEMPT, name, {"status": status, "detail": detail, "checked_at": now_datetime()})


def _attempt_to_person(attempt, why: str) -> None:
	frappe.log_error(
		title=_("Clinic billing: a charge attempt needs a person"),
		message=_(
			"Invoice {0}, {1} payment {2}: {3}. Check it in the gateway. If it was paid, book it by hand "
			"with {2} as the Payment Entry's reference number, so its webhook counts as a duplicate."
		).format(attempt.invoice, attempt.gateway, attempt.payment, why),
		reference_doctype="Sales Invoice",
		reference_name=attempt.invoice,
	)
	_close_attempt(attempt.name, NEEDS_PERSON, why)


def refund_setup_charge(gateway: str, payment: str) -> None:
	"""Background job: give back a card check (a gateway's charge made only to save a card). A
	refusal is left to a person (Error Log): the clinic's card holder is owed the amount."""
	with _system(_("billing: refund a card check")):
		try:
			gateways.get(gateway).refund(payment=payment, idempotency_key=f"refund:{gateway}:{payment}")
		except gateways.GatewayError:
			frappe.log_error(
				title=_("Clinic billing: refund a card check by hand"),
				message=_("{0} payment {1} was taken only to save a card and wasn't refunded.").format(
					gateway, payment
				),
			)


# --- webhooks ------------------------------------------------------------------------------------


def _seen(name: str) -> bool:
	return bool(frappe.db.exists(EVENT, name))


def apply_event(event: gateways.GatewayEvent, gateway: str) -> str:
	"""Apply one verified gateway event (contracts/billing.md "Applying an event"). Returns the outcome."""
	name = f"{gateway}:{event.id}"
	if _seen(name):
		return DUPLICATE
	# Before `_system`: inside it every user reads as cross-clinic, so platform_staff couldn't tell a
	# clinic member holding a platform role from platform staff.
	told = _dispute_recipients() if event.type in gateways.DISPUTE_TYPES else []
	with _system(_("billing: verified payment webhook")):
		profile_name = frappe.db.get_value(
			PROFILE, {"gateway": gateway, "gateway_customer": event.customer}, "name"
		)
		if profile_name:
			# One lock order everywhere: the Clinic Account row (the lifecycle locks it too), then
			# the profile. Concurrent events for one clinic are applied one after the other.
			frappe.db.get_value("Clinic Account", profile_name, "name", for_update=True)
			frappe.db.get_value(PROFILE, profile_name, "name", for_update=True)
		if _seen(name):  # a concurrent delivery finished while this one waited for the lock
			return DUPLICATE
		try:
			with transaction.atomic("clinic_billing_event"):
				if event.type in gateways.DISPUTE_TYPES and not event.dispute:
					outcome, detail, company = IGNORED, "No dispute id", None
				elif event.type in gateways.DISPUTE_TYPES:
					# Recorded and told whatever the customer: money is at stake either way (specs/044).
					outcome, detail, company = _apply_dispute(gateway, event, told)
				elif not profile_name:
					outcome, detail, company = IGNORED, "Unknown gateway customer", None
				else:
					# Locking read: the latest committed profile, not this transaction's snapshot.
					profile = frappe.get_doc(PROFILE, profile_name, for_update=True)
					company = profile.company
					outcome, detail = _apply(profile, event)
				_record(gateway, event, company, outcome, detail)
				if event.type == PAYMENT_SUCCEEDED and outcome in (REJECTED, IGNORED):
					_flag_unbooked(gateway, event, company, outcome, detail)
		except frappe.DuplicateEntryError:
			return DUPLICATE
	if event.refund_payment:  # money taken only to save a card: given back once this commits
		frappe.enqueue(
			"clinic_network.billing.refund_setup_charge",
			gateway=gateway,
			payment=event.refund_payment,
			enqueue_after_commit=True,
		)
	return outcome


# --- disputes (specs/044-paystack-disputes) ----------------------------------------------------------
# Decided by a person (2026-12-05): a dispute is recorded and every Platform Billing and Platform Admin
# user is told (in the desk and by email); nothing else changes. Answering it, a lost dispute's refund,
# the invoice's Payment Entry and the clinic's status stay a person's call.

DISPUTE = "Clinic Billing Dispute"
DISPUTE_OPEN, DISPUTE_CLOSED = "Open", "Resolved"
DISPUTE_ROLES = ("Platform Billing", "Platform Admin")


def _apply_dispute(gateway: str, event, told: list[str], again: bool = True) -> tuple[str, str, str | None]:
	"""The dispute's row, created by whichever of its events comes first and updated by each, then
	the alert. Runs as the system (apply_event's `_system`), after the webhook's signature verified.
	Its clinic and invoice come from this site's own record of the charge, never from the payload
	alone: one Paystack account (one webhook URL) may serve other sites too (review of 044, M2)."""
	ours = _our_charge(gateway, event.payment)
	company, invoice = ours or (None, None)
	doc = _dispute_row(gateway, event.dispute)
	if doc.status == DISPUTE_CLOSED and event.type != gateways.DISPUTE_RESOLVED:
		# A late reminder or create (retried after an outage): the resolved state stands, and no
		# "respond by" alert goes out for a closed dispute (review of 044, L1).
		doc.last_event = event.type
		doc.save()
		return APPLIED, "Dispute already resolved; no one told", doc.company or None
	for field, value in (
		("company", company),
		("invoice", invoice),
		("payment", event.payment),
		("amount", event.amount),
		("currency", event.currency),
		("gateway_status", event.dispute_status),
		("category", event.dispute_category),
		("respond_by", _from_epoch(event.respond_by)),
	):
		if value not in (None, ""):
			doc.set(field, value)
	doc.last_event = event.type
	if event.type == gateways.DISPUTE_RESOLVED:
		doc.status = DISPUTE_CLOSED
		doc.resolution = event.dispute_resolution
		doc.resolved_at = now_datetime()
	else:
		doc.status = DISPUTE_OPEN
	if not _save_dispute(doc):
		if not again:  # can't happen twice: the row is committed now, and read with a lock
			raise frappe.ValidationError("Clinic Billing Dispute: inserted concurrently twice")
		return _apply_dispute(gateway, event, told, again=False)
	_tell_about_dispute(doc, event.type, ours is not None or bool(doc.company), told)
	if ours is None and not doc.company:
		return APPLIED, "Dispute recorded (not a charge this site made); platform billing told", None
	return APPLIED, "Dispute recorded; platform billing told", doc.company


def _dispute_row(gateway: str, dispute: str):
	"""The dispute's row, locked; a new one if none is committed. The locking read sees the latest
	row, not this transaction's snapshot (two events of one dispute may arrive together)."""
	name = f"{gateway}:{dispute}"
	if frappe.db.get_value(DISPUTE, name, "name", for_update=True):
		return frappe.get_doc(DISPUTE, name, for_update=True)
	doc = frappe.get_doc({"doctype": DISPUTE, "gateway": gateway, "dispute_id": dispute})
	doc.opened_at = now_datetime()
	return doc


def _save_dispute(doc) -> bool:
	"""Insert or save. False when a concurrent event of the same dispute inserted the row first (its
	own savepoint undoes the attempt): the caller applies the event again to that row. Never lets
	DuplicateEntryError out, which apply_event would read as this event's duplicate (review of 044,
	M1)."""
	if doc.get("creation"):  # read from the database (a new one has none until inserted)
		doc.save()
		return True
	try:
		with transaction.atomic("clinic_billing_dispute"):
			doc.insert()
	except frappe.DuplicateEntryError:
		return False
	return True


def _our_charge(gateway: str, payment: str | None) -> tuple[str | None, str | None] | None:
	"""(clinic, invoice) of a charge this site made, from its own records: the platform's Payment
	Entry booked for it, or the charge attempt it started. None for a charge this site didn't make."""
	if not payment:
		return None
	platform = settings().platform_company
	entries = frappe.get_all(
		"Payment Entry",
		filters={"reference_no": payment, "docstatus": 1, "company": platform, "party_type": "Customer"},
		fields=["name", "party"],
		limit=1,
	)
	if entries:
		company = frappe.db.get_value(PROFILE, {"gateway": gateway, "customer": entries[0].party}, "company")
		invoice = frappe.db.get_value(
			"Payment Entry Reference",
			{"parent": entries[0].name, "reference_doctype": "Sales Invoice"},
			"reference_name",
		)
		return company, invoice
	attempt = frappe.db.get_value(ATTEMPT, {"gateway": gateway, "payment": payment}, ["company", "invoice"])
	return tuple(attempt) if attempt else None


def _from_epoch(value: int | None):
	"""Unix time as the site's naive local datetime (Datetime fields)."""
	if not value:
		return None
	utc = datetime.fromtimestamp(value, UTC).replace(tzinfo=None)
	return convert_utc_to_system_timezone(utc).replace(tzinfo=None)


def _dispute_recipients() -> list[str]:
	"""Enabled Platform Billing and Platform Admin users acting as platform staff (a clinic member
	holding a platform role anyway never gets an alert naming a clinic: PR #49 review L1). Called
	outside `api.cross_clinic`, where tenancy.access tells the two apart."""
	holders = frappe.get_all(
		"Has Role", filters={"role": ["in", DISPUTE_ROLES], "parenttype": "User"}, pluck="parent"
	)
	if not holders:
		return []
	users = frappe.get_all("User", filters={"name": ["in", list(set(holders))], "enabled": 1}, pluck="name")
	return sorted(tenancy.platform_staff(users))


def _tell_about_dispute(doc, event_type: str, ours: bool, users: list[str]) -> None:
	"""An alert in the desk and an email, linked to the dispute. Names the clinic, the invoice and
	the gateway payment: never the card or the card holder. `ours`: this site has a record of the
	charge (otherwise it may be another site's on the same gateway account)."""
	clinic = (doc.company and frappe.db.get_value("Clinic Account", doc.company, "clinic_name")) or (
		doc.company or _("an unknown clinic")
	)
	respond_by = format_datetime(doc.respond_by) if doc.respond_by else _("not given")
	if event_type == gateways.DISPUTE_RESOLVED:
		subject = _("{0} dispute resolved: {1}, {2}").format(doc.gateway, clinic, doc.resolution or "")
	elif event_type == gateways.DISPUTE_REMINDER:
		subject = _("Reminder: {0} dispute, {1}, respond by {2}").format(doc.gateway, clinic, respond_by)
	else:
		subject = _("{0} dispute: {1}, respond by {2}").format(doc.gateway, clinic, respond_by)
	amount = f"{doc.amount / 100:.2f} {doc.currency or ''}".strip() if doc.amount else ""
	lines = (
		[]
		if ours
		else [
			_(
				"This site has no record of this charge: it may be another site's on the same {0} "
				"account. No clinic is named."
			).format(doc.gateway),
			"",
		]
	)
	lines += [
		_("Clinic: {0}").format(clinic),
		_("Invoice: {0}").format(doc.invoice or _("not given")),
		_("Gateway payment: {0}").format(doc.payment or _("not given")),
		_("Amount in dispute: {0}").format(amount or _("not given")),
		_("Category: {0}").format(doc.category or _("not given")),
		_("Status at the gateway: {0}").format(doc.gateway_status or _("not given")),
		_("Respond by: {0}").format(respond_by),
	]
	if doc.resolution:
		lines.append(_("Resolution: {0}").format(doc.resolution))
	lines += [
		"",
		_(
			"Answer the dispute in the {0} dashboard before it is due. If it is lost, decide the "
			"invoice's Payment Entry and the clinic's status by hand: billing changes neither."
		).format(doc.gateway),
	]
	message = "<br>".join(escape_html(line) for line in lines)
	if not users:
		frappe.log_error(
			title=_("Clinic billing: a dispute and no one to tell"),
			message=_("{0}. No enabled Platform Billing or Platform Admin user.").format(subject),
			reference_doctype=DISPUTE,
			reference_name=doc.name,
		)
		return
	for user in users:
		# Inserted as the system (apply_event's _system), after the webhook's signature verified.
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": escape_html(subject),  # the clinic's name is the clinic's own text
				"email_content": message,
				"document_type": DISPUTE,
				"document_name": doc.name,
			}
		).insert()
	try:
		frappe.sendmail(
			recipients=users,
			subject=subject,
			message=message,
			reference_doctype=DISPUTE,
			reference_name=doc.name,
		)
	except Exception as error:  # no outgoing email account: the desk alert stands
		frappe.log_error(
			title=f"Clinic billing: dispute mail not sent: {type(error).__name__}",
			reference_doctype=DISPUTE,
			reference_name=doc.name,
		)
		frappe.clear_messages()


def _flag_unbooked(gateway: str, event, company: str | None, outcome: str, detail: str) -> None:
	"""Money moved at the gateway and a person must act: it wasn't booked (refund it or book it by
	hand), or it was booked for a clinic it can't reactivate (refund it, or reactivate the clinic)."""
	entries = event.payment and frappe.get_all(
		"Payment Entry",
		filters={"reference_no": event.payment, "docstatus": 1, "company": settings().platform_company},
		pluck="name",
	)
	if not entries:
		booking = "not booked"
	elif frappe.db.exists(
		"Payment Entry Reference",
		{"parent": ["in", entries], "reference_doctype": "Sales Invoice", "reference_name": event.invoice},
	):
		booking = "booked, clinic not reactivated"
	else:
		booking = "already booked against another invoice: possible double charge"
	frappe.log_error(
		title=_("Clinic billing: a gateway payment needs a person"),
		message=(
			f"{outcome}: {detail}\n"
			f"{booking}\n"
			f"clinic: {company}\ngateway: {gateway}\nevent: {event.id}\n"
			f"payment: {event.payment}\ninvoice: {event.invoice}\namount: {event.amount} {event.currency}"
		),
	)


def _apply(profile, event) -> tuple[str, str]:
	if event.type == PAYMENT_METHOD_ATTACHED:
		adapter = gateways.GATEWAYS.get(profile.gateway)
		if event.payment_method:
			profile.gateway_payment_method = event.payment_method  # Password field: encrypted
			profile.payment_method_label = event.payment_method_label
		elif adapter and adapter.needs_payment_method:
			return IGNORED, "The gateway can't charge this payment method again"
		profile.payment_method_on_file = 1
		profile.save()
		_queue_unpaid(profile)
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
	else:
		# A failure counts unless its own invoice is paid by now (read under the lock): a stale
		# "failed" after that invoice's "succeeded" can't move the clinic to Past due, while a
		# real failure of another unpaid invoice always does, whatever the event times.
		if flt(inv.outstanding_amount) <= 0:
			return STALE, "The invoice is already paid"
		if _of_cancelled_subscription(inv):
			return IGNORED, "Old debt of a cancelled subscription; for a person"
	# Event times only decide which result the profile shows as the last payment status.
	key = (event.created, 1 if succeeded else 0)
	if not profile.last_event_id or key > (cint(profile.last_event_created), cint(profile.last_event_rank)):
		_remember(profile, *key, event.id, "Succeeded" if succeeded else "Failed")
	if succeeded and _open_invoices(profile.customer):
		# Paying an old invoice while newer ones are open doesn't make the clinic Active (that
		# would restart the grace period every month).
		return APPLIED, "Other platform invoices are still unpaid; status unchanged"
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
	# Locking read: a concurrent webhook may have just paid it.
	inv = frappe.db.get_value("Sales Invoice", name, INVOICE_FIELDS, as_dict=True, for_update=True)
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
	# Only the platform's own entries for this clinic's Customer count (a clinic can't create those;
	# an entry of another Company that happens to carry the same reference is no evidence).
	booked = frappe.get_all(
		"Payment Entry",
		filters={
			"reference_no": event.payment,
			"docstatus": 1,
			"company": inv.company,
			"party_type": "Customer",
			"party": inv.customer,
		},
		pluck="name",
	)
	if booked:
		if frappe.db.exists(
			"Payment Entry Reference",
			{"parent": ["in", booked], "reference_doctype": "Sales Invoice", "reference_name": inv.name},
		):
			return None  # booked by an earlier event for the same payment
		return REJECTED, "This gateway payment is already booked against another invoice"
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
