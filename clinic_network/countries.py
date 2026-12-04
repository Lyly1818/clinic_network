"""Country profiles, the clinic's Information Officer (spec 1 "per-country review", 5.1, 7;
specs/037-za-country).

- Clinic Country Profile (`platform`): one per country, the legal values a clinic there inherits
  (law, regulator, authority deadline, minor age, time zone, currency, retention defaults). Every
  value is data a Platform Admin can change once counsel has reviewed the country: none is fixed
  in code beyond the shipped starting values (`SHIPPED`), which migrate creates once and never
  overwrites.
- A new Clinic Account gets Retention Rules from its Company's country profile; apps add defaults
  for their own DocTypes through the `clinic_retention_defaults` hook, and a profile row wins.
- Clinic Account.information_officer: named by the clinic's admin; the primary contact stands in
  while it is empty or no longer an enabled staff member.
"""

import zoneinfo

import frappe
from frappe import _
from frappe.utils import cint

from clinic_network import api, lifecycle, tenancy, transaction
from clinic_network.data import clinic_doctypes
from clinic_network.transaction import TransactionLost

PROFILE = "Clinic Country Profile"
DEFAULT_ROW = "Clinic Country Retention Default"
RETENTION = "Retention Rule"
ACCOUNT = "Clinic Account"
CLINIC_ADMIN = "Clinic Admin"
DEFAULT_AUTHORITY_HOURS = 72  # GDPR Art. 33(1): a clinic whose country has no profile
COUNTED_FROM = ("Record created", "Patient's last record")  # Retention Rule.counted_from
MAX_MINOR_AGE = 21
_PLATFORM_CALLERS = frozenset({"Platform Admin", "System Manager", "Administrator"})
# Never a clinic's officer: platform staff, superusers and support accounts (as staff._member).
_NOT_STAFF = tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES | {tenancy.SUPPORT_ROLE}

_HPCSA = (
	"HPCSA Booklet 9 (keeping of patient records): at least 6 years from the last record. "
	"A guideline, to confirm in the country review."
)
# Starting values, created by migrate if the profile is missing. The legal readings are
# engineering's, for South African counsel to confirm before launch (Change 6).
SHIPPED = {
	"South Africa": {
		"law_name": "POPIA",
		"regulator_name": "Information Regulator (South Africa)",
		# An internal target: POPIA s22 says "as soon as reasonably possible".
		"authority_notice_hours": 72,
		"currency": "ZAR",
		"time_zone": "Africa/Johannesburg",
		"minor_age": 18,
		"consent_template_set": "ZA",
		"retention_defaults": [
			{
				"document_type": doctype,
				"retention_years": 6,
				"counted_from": "Patient's last record",
				"legal_basis": _HPCSA,
			}
			for doctype in (
				"Patient Encounter",
				"Patient Appointment",
				"Vital Signs",
				"Lab Test",
				"Clinical Procedure",
			)
		],
	},
}


# --- the profile -----------------------------------------------------------------------------------


def ensure_profiles() -> None:
	"""after_install / after_migrate: create each shipped profile that is missing; never update one."""
	known = set(clinic_doctypes())
	for country, values in SHIPPED.items():
		if frappe.db.exists(PROFILE, country):
			continue
		if not (frappe.db.exists("Country", country) and frappe.db.exists("Currency", values["currency"])):
			frappe.log_error(title=f"Country profile not created: {country} or its currency is missing")
			continue
		rows = [r for r in values["retention_defaults"] if r["document_type"] in known]
		frappe.get_doc(
			{"doctype": PROFILE, "country": country, **values, "retention_defaults": rows}
		).insert()


def validate_profile(doc) -> None:
	"""Clinic Country Profile.validate"""
	if (doc.time_zone or "") not in zoneinfo.available_timezones():
		frappe.throw(_("{0} isn't a time zone.").format(frappe.bold(doc.time_zone or "")))
	if not 0 <= cint(doc.minor_age) <= MAX_MINOR_AGE:
		frappe.throw(_("The minor age must be from 0 to {0}.").format(MAX_MINOR_AGE))
	if cint(doc.authority_notice_hours) <= 0:
		frappe.throw(_("The hours for notifying the regulator must be above 0."))
	known, seen = set(clinic_doctypes()), set()
	for row in doc.retention_defaults:
		if row.document_type not in known:
			frappe.throw(_("{0} doesn't hold clinic records.").format(row.document_type))
		if row.document_type in seen:
			frappe.throw(_("{0} has more than one retention default.").format(row.document_type))
		seen.add(row.document_type)
		if cint(row.retention_years) < 0:
			frappe.throw(_("The retention period can't be negative."))


def profile_of(company: str | None):
	"""The country profile of a clinic's Company, or None."""
	country = company and frappe.db.get_value("Company", company, "country")
	if not country or not frappe.db.exists(PROFILE, country):
		return None
	return frappe.get_doc(PROFILE, country)


def authority_hours(company: str | None) -> int:
	country = company and frappe.db.get_value("Company", company, "country")
	hours = country and frappe.db.get_value(PROFILE, country, "authority_notice_hours")
	return cint(hours) or DEFAULT_AUTHORITY_HOURS


# --- retention defaults ----------------------------------------------------------------------------


def _hook_rows(country: str) -> list:
	hook = frappe.get_hooks("clinic_retention_defaults") or {}
	return hook.get(country, []) if isinstance(hook, dict) else []


def retention_defaults(country: str) -> dict[str, dict]:
	"""{DocType: Retention Rule values} for a country with a profile: the apps' hook rows, then the
	profile's rows, which win. A country without a profile has none."""
	if not country or not frappe.db.exists(PROFILE, country):
		return {}
	profile = frappe.get_doc(PROFILE, country)
	known = set(clinic_doctypes())
	defaults = {}
	for row in _hook_rows(country):
		row = row if isinstance(row, dict) else {}
		doctype, years = row.get("document_type"), cint(row.get("retention_years"))
		counted_from = row.get("counted_from") or COUNTED_FROM[0]
		if doctype not in known or years < 0 or counted_from not in COUNTED_FROM:
			frappe.log_error(title=f"clinic_retention_defaults: row skipped for {country}: {doctype}")
			continue
		defaults[doctype] = {
			"document_type": doctype,
			"retention_years": years,
			"counted_from": counted_from,
			"legal_basis": row.get("legal_basis") or profile.law_name,
		}
	for row in profile.retention_defaults:
		if row.document_type not in known:  # a DocType uninstalled since the row was saved (review L1)
			frappe.log_error(title=f"Country profile row skipped for {country}: {row.document_type}")
			continue
		defaults[row.document_type] = {
			"document_type": row.document_type,
			"retention_years": cint(row.retention_years),
			"counted_from": row.counted_from,
			"legal_basis": row.legal_basis,
		}
	return defaults


def apply_profile(company: str) -> list[str]:
	"""Give the clinic a Retention Rule for each default of its country that it has no active rule
	for. Idempotent; the clinic's own rules are never changed. Returns the rules made."""
	country = frappe.db.get_value("Company", company, "country")
	defaults = retention_defaults(country)
	if not defaults:
		return []
	# One apply at a time per clinic (two clicks on "Apply Country Profile": review L6).
	frappe.db.get_value(ACCOUNT, company, "name", for_update=True)
	# Any rule counts, disabled too: a rule the clinic turned off stays off (review M2).
	existing = set(frappe.get_all(RETENTION, filters={"company": company}, pluck="document_type"))
	made = []
	with api.cross_clinic("retention rules from the clinic's country profile"):
		for doctype, values in defaults.items():
			if doctype in existing:
				continue
			rule = frappe.get_doc(
				{
					"doctype": RETENTION,
					"company": company,
					"country": country,
					"notes": _("From the {0} country profile.").format(country),
					**values,
				}
			)
			# A platform write: the clinic's admin may not have created it, and the rule is the clinic's.
			rule.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
			made.append(rule.name)
	return made


def on_account_created(doc, method=None) -> None:
	"""Clinic Account.after_insert: quick, and never blocks the clinic's creation for a profile
	problem (it is logged; a Platform Admin can apply the profile again)."""
	try:
		with transaction.atomic("clinic_country_profile"):
			apply_profile(doc.company)
	except TransactionLost:
		raise
	except Exception:
		frappe.log_error(title=f"Country profile not applied: {doc.company}")


@frappe.whitelist(methods=["POST"])
def reapply_profile(company: str) -> list[str]:
	"""Platform: apply the clinic's country profile again (rules it has are kept)."""
	tenancy.only_platform(_PLATFORM_CALLERS)
	if not isinstance(company, str) or not frappe.db.exists(ACCOUNT, company):
		frappe.throw(_("Clinic not found."), frappe.DoesNotExistError)
	if frappe.db.get_value(ACCOUNT, company, "purged_on"):
		return []
	return apply_profile(company)


# --- Information Officer ---------------------------------------------------------------------------


def _staff_of(user, company: str) -> bool:
	"""An enabled staff user of this clinic and of no other: not a portal client, not platform staff,
	a superuser or a support account."""
	if not isinstance(user, str) or user in ("Administrator", "Guest"):
		return False
	info = frappe.db.get_value("User", user, ["enabled", "user_type"], as_dict=True)
	if not info or not info.enabled or info.user_type != "System User":
		return False
	if tenancy.user_clinics(user) != {company}:
		return False
	if not frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": company}):
		return False
	return not set(frappe.get_roles(user)) & _NOT_STAFF


def _refuse_officer(user, company: str) -> None:
	if not _staff_of(user, company):
		frappe.throw(
			_("The Information Officer must be an enabled staff member of this clinic, and of no other.")
		)


def validate_account(doc, method=None) -> None:
	"""Clinic Account.validate: the officer is checked when it is set or changed, so an officer who
	is later deactivated doesn't stop the account from saving (information_officer() falls back)."""
	if doc.information_officer and (doc.is_new() or doc.has_value_changed("information_officer")):
		_refuse_officer(doc.information_officer, doc.company)


def _clinic_admin() -> str:
	"""The request's clinic, if the caller is its admin, staff of that clinic only (never from an
	argument), and the clinic may write."""
	company, user = api.current_clinic(), frappe.session.user
	kind, member_of = tenancy.access(user)
	if not (
		company
		and kind == tenancy.CLINIC
		and member_of == company
		and CLINIC_ADMIN in frappe.get_roles(user)
		and _staff_of(user, company)
	):
		frappe.throw(_("Only the clinic's admin can name its Information Officer."), frappe.PermissionError)
	if not lifecycle.can(company, "write"):
		frappe.throw(_("This clinic can't do this in its current state."), frappe.PermissionError)
	return company


@frappe.whitelist(methods=["POST"])
def set_information_officer(user: str) -> str:
	"""Clinic admin: name the clinic's Information Officer (POPIA s55), one of its staff."""
	company = _clinic_admin()
	_refuse_officer(user, company)
	with api.cross_clinic("the clinic's admin names its Information Officer"):
		account = frappe.get_doc(ACCOUNT, company)
		account.information_officer = user
		# Clinic Account is platform-only; the caller was checked as this clinic's admin above.
		account.save(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return user


def information_officer(company: str) -> str | None:
	"""Who acts as the clinic's Information Officer: the one named, while an enabled staff member of
	the clinic; otherwise the primary contact, on the same condition (a disabled or departed contact
	is told nothing: review M1). None when neither is."""
	values = frappe.db.get_value(ACCOUNT, company, ["information_officer", "primary_contact"], as_dict=True)
	if not values:
		return None
	for user in (values.information_officer, values.primary_contact):
		if user and _staff_of(user, company):
			return user
	return None
