"""Clinic Billing Plan rows, a clinic's `plan_code` and its features (A1a; specs/034-solo-plans,
data-model.md; ADR-005 §1-2).

Clinic Billing Settings holds one row per plan (Profile, Practice, Clinic). A row says what the plan
costs, whether it is on sale, how long its trial is, and which features it includes: one Check per
ADR-005 feature name. A clinic's Clinic Account names its row in `plan_code`, which changes only
through billing (the `plan_change` flag): the patch, `change_plan` (A1b) and signup (A1c).
"""

import frappe
from frappe import _
from frappe.utils import cint, flt

from clinic_network import tenancy

SETTINGS = "Clinic Billing Settings"
PROFILE, PRACTICE, CLINIC = "Profile", "Practice", "Clinic"
PLAN_CODES = (PROFILE, PRACTICE, CLINIC)
# ADR-005 §2: part of the api contract. Adding one is a minor version (and a column on the row).
FEATURES = ("directory_profile", "booking_page", "messaging", "reminders", "checkins", "clinical_records")
PUBLIC_FEATURES = frozenset({"directory_profile", "booking_page"})
PLAN_FIELDS = ("plan_code", "pending_plan_code", "plan_changes_on")
# An account inserted without a plan (not by signup: the desk, fixtures) keeps today's paid plan.
INSERT_DEFAULT = CLINIC
SUBSCRIPTION_PLAN_PREFIX = "Clinic Network "
LEGACY_PLAN_NAME = "Clinic Network Monthly"  # the Clinic row's plan: current subscriptions keep it


# --- reading rows --------------------------------------------------------------------------------


def settings():
	return frappe.get_cached_doc(SETTINGS)


def row(plan_code: str | None, s=None):
	"""The settings' row for `plan_code`, or None."""
	if not plan_code:
		return None
	for r in (s or settings()).get("plans") or []:
		if r.plan_code == plan_code:
			return r
	return None


def plan_code_of(company: str) -> str | None:
	return frappe.db.get_value("Clinic Account", company, "plan_code")


def is_paid(plan_code: str | None) -> bool:
	"""A plan priced above 0. An empty `plan_code` (an account from before the patch) or a code with
	no row counts as paid: billing and lifecycle then behave as before plans (data model, "Billed")."""
	r = row(plan_code)
	if not plan_code or r is None:
		return True
	return flt(r.monthly_price) > 0


def trial_days(plan_code: str | None) -> int | None:
	"""Days in Trial for a new account on the plan; None when the row can't be read."""
	r = row(plan_code)
	return None if r is None else cint(r.trial_days)


def on_sale(s=None) -> list[dict]:
	"""The plans a clinic may choose (signup, Change Plan): code, label, price, currency, features."""
	return [
		{
			"plan_code": r.plan_code,
			"label": r.label,
			"monthly_price": r.monthly_price,
			"currency": r.currency,
			"features": [f for f in FEATURES if cint(r.get(f))],
		}
		for r in (s or settings()).get("plans") or []
		if cint(r.on_sale)
	]


def default_for_signup(s=None) -> str | None:
	"""The row marked default for signup; None on a site without rows (before the A1a patch)."""
	return next(
		(r.plan_code for r in (s or settings()).get("plans") or [] if cint(r.is_default_for_signup)),
		None,
	)


def for_signup(plan_code: str | None) -> str | None:
	"""The plan a new clinic gets (A1c): `plan_code` while it is on sale, otherwise the default."""
	r = row(plan_code)
	return r.plan_code if r is not None and cint(r.on_sale) else default_for_signup()


# --- settings validation (Clinic Billing Settings validate) ---------------------------------------


def validate_settings(s) -> None:
	rows = s.get("plans") or []
	codes = [r.plan_code for r in rows]
	_refuse_removing_used_rows(s, set(codes))
	if not rows:
		return  # a site from before the plan rows: the seeding adds them
	for code in set(codes):
		if codes.count(code) > 1:
			frappe.throw(_("The {0} plan has more than one row.").format(_(code)))
	defaults = [r for r in rows if cint(r.is_default_for_signup)]
	if len(defaults) != 1:
		frappe.throw(_("Exactly one plan is the default for signup."))
	if not cint(defaults[0].on_sale):
		frappe.throw(_("The default plan for signup must be on sale."))
	for r in rows:
		_validate_row(s, r)


def _validate_row(s, r) -> None:
	price, label = flt(r.monthly_price), _(r.plan_code)
	if r.plan_code == PROFILE:
		if price:
			frappe.throw(_("The Profile plan is free: its monthly price is 0."))
	elif price <= 0 and cint(r.on_sale):
		frappe.throw(_("The {0} plan is on sale, so its monthly price must be above 0.").format(label))
	if price <= 0 and cint(r.trial_days):
		frappe.throw(_("A free plan has no trial: set Trial Days to 0 on {0}.").format(label))
	if price > 0:
		if not r.currency:
			frappe.throw(_("Set a currency on the {0} plan.").format(label))
		if cint(r.on_sale) and s.currency and r.currency != s.currency:
			frappe.throw(
				_("Plans on sale are priced in the billing currency ({0}); {1} is in {2}.").format(
					s.currency, label, r.currency
				)
			)
	before = r.name and frappe.db.get_value(
		"Clinic Billing Plan", r.name, ["plan_code", "currency"], as_dict=True
	)
	if before and before.plan_code != r.plan_code:
		# a row is its plan: swapping codes would move every clinic to another price
		frappe.throw(_("A plan row's plan code can't change; add a row for the other plan."))
	if r.plan_code != PROFILE and price <= 0 and _code_in_use(r.plan_code):
		# a free row isn't billed: the daily job would cancel every clinic's Subscription on it
		frappe.throw(_("Clinics are on the {0} plan, so it keeps a monthly price.").format(label))
	if r.subscription_plan and before and before.currency and r.currency != before.currency:
		if _plan_in_use(r.subscription_plan):
			frappe.throw(
				_("Clinics are subscribed to the {0} plan, so its currency can't change.").format(label)
			)


def _plan_in_use(subscription_plan: str) -> bool:
	return bool(frappe.db.exists("Subscription Plan Detail", {"plan": subscription_plan}))


def _code_in_use(plan_code: str) -> bool:
	return bool(
		frappe.db.exists("Clinic Account", {"plan_code": plan_code})
		or frappe.db.exists("Clinic Account", {"pending_plan_code": plan_code})
	)


def _refuse_removing_used_rows(s, kept: set[str]) -> None:
	before = s.get_doc_before_save()
	removed = {r.plan_code for r in (before.get("plans") if before else []) or []} - kept
	for code in removed:
		if _code_in_use(code):
			frappe.throw(_("Clinics use the {0} plan, so its row can't be removed.").format(_(code)))


# --- seeding (after_install, after_migrate, the patch) -------------------------------------------


def ensure_plans_seeded() -> None:
	"""When the settings have no plan rows: Profile (default for signup), Practice (off sale, price
	unset) and Clinic (from the settings' price and currency: the old values on an existing site,
	the defaults, 25 USD, on a new one; off sale and unset only if the price was cleared). Never
	changes existing rows. Only the rows are validated: install, migrate and the patch must not
	fail on another setting that changed since the settings were last saved (review of #68, 4)."""
	s = frappe.get_doc(SETTINGS)
	if s.get("plans"):
		return
	from clinic_network import lifecycle

	every = dict.fromkeys(FEATURES, 1)
	old_price = flt(s.monthly_price)
	s.append(
		"plans",
		{
			"plan_code": PROFILE,
			"label": _("Profile"),
			"monthly_price": 0,
			"on_sale": 1,
			"is_default_for_signup": 1,
			"trial_days": 0,
			"directory_profile": 1,
			"booking_page": 1,
		},
	)
	s.append("plans", {"plan_code": PRACTICE, "label": _("Practice"), "on_sale": 0, **every})
	s.append(
		"plans",
		{
			"plan_code": CLINIC,
			"label": _("Clinic"),
			"monthly_price": old_price or None,
			"currency": s.currency if old_price else None,
			"subscription_plan": s.plan if old_price else None,
			"gateway": s.gateway,
			"on_sale": 1 if old_price else 0,
			"trial_days": lifecycle.setting("trial_days") if old_price else 0,
			**every,
		},
	)
	validate_settings(s)
	s.flags.ignore_validate = True  # the controller's other checks; the rows were checked above
	s.save()  # as Administrator: install, migrate and the patch


# --- Clinic Account (validate, db_set) -----------------------------------------------------------


def guard_account(doc) -> None:
	"""The plan fields change only through billing, as the lifecycle fields do (data model, review
	L8): a form's read-only setting doesn't stop REST or Data Import."""
	if doc.flags.get("plan_change"):
		return
	if doc.is_new():
		if doc.plan_code and doc.plan_code != INSERT_DEFAULT:
			frappe.throw(_("A clinic's plan is set by signup or Change Plan."), frappe.PermissionError)
		if doc.get("pending_plan_code") or doc.get("plan_changes_on"):
			frappe.throw(_("A clinic's plan is set by signup or Change Plan."), frappe.PermissionError)
		doc.plan_code = INSERT_DEFAULT
		return
	before = doc.get_doc_before_save()
	if [f for f in PLAN_FIELDS if doc.has_value_changed(f) and (doc.get(f) or before.get(f))]:
		frappe.throw(_("A clinic's plan changes only through Change Plan."), frappe.PermissionError)


def refuse_db_set(doc, fields) -> None:
	if set(fields) & set(PLAN_FIELDS) and not doc.flags.get("plan_change"):
		frappe.throw(_("A clinic's plan changes only through Change Plan."), frappe.PermissionError)


# --- features (api.has_feature) ------------------------------------------------------------------

_CACHE = "clinic_plan_features"


def clear_feature_cache(doc=None, method=None) -> None:
	"""Clinic Account on_update and Clinic Billing Settings on_update. The cache lives on
	frappe.local (one request or job), so another process never keeps an old answer for long."""
	tenancy.clear_local_cache(_CACHE)


def has_feature(company: str, feature: str) -> bool:
	"""ADR-005 §1-2. See api.has_feature."""
	if feature not in FEATURES:
		raise ValueError(f"Unknown feature {feature!r}")
	kind, clinic = tenancy.access()
	if kind == tenancy.CLINIC and company != clinic:
		frappe.throw(_("You can only ask about your own clinic."), frappe.PermissionError)
	if kind == tenancy.NOBODY and feature not in PUBLIC_FEATURES:
		frappe.throw(_("Not permitted."), frappe.PermissionError)
	if not tenancy.clinic_companies():
		return True  # a site that hosts no clinics: upstream single-company behaviour
	cache = tenancy.local_cache(_CACHE)
	if company not in cache:
		cache[company] = _features_of(company)
	return feature in cache[company]


def _features_of(company: str) -> frozenset[str]:
	if company not in tenancy.clinic_companies():
		return frozenset()
	plan_code = plan_code_of(company)
	r = row(plan_code)
	if r is None:
		# Never every feature by default (ADR-005 §2): an account the patch missed, or a removed row.
		frappe.log_error(
			title=_("Clinic plan: no plan row"),
			message=f"{company}: plan_code {plan_code!r} has no Clinic Billing Plan row.",
		)
		return frozenset()
	return frozenset(f for f in FEATURES if cint(r.get(f)))
