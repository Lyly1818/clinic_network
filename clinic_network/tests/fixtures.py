"""Two-clinic test fixture (synthetic data only; constitution V).

make_two_clinics() builds, idempotently, two clinics with an account, a verified domain, staff,
a portal client, a practitioner, a service unit, patients and a few related records, plus a
platform operator. Records are returned by clinic so isolation tests can try every pair.
"""

import base64
import os
from contextlib import contextmanager

import frappe


@contextmanager
def whitelisted_for_test(fn, methods=("GET", "POST")):
	"""Whitelist `fn` only while a test runs: a test module is importable in production, so a
	`@frappe.whitelist()` there would be a live endpoint (Semgrep: clinic-whitelist-in-tests).
	Frappe's own registries are changed in place (never swapped for copies), so a module imported
	meanwhile keeps the endpoints it registers."""
	registered = fn in frappe.whitelisted
	frappe.whitelisted.add(fn)
	frappe.allowed_http_methods_for_whitelisted_func[fn] = list(methods)
	try:
		yield
	finally:
		if not registered:
			frappe.whitelisted.discard(fn)
			frappe.allowed_http_methods_for_whitelisted_func.pop(fn, None)


CLINICS = {
	"A": {"company": "Clinic A (Test)", "abbr": "CAT", "domain": "clinic-a.test"},
	"B": {"company": "Clinic B (Test)", "abbr": "CBT", "domain": "clinic-b.test"},
}
# Physician and Nursing User read clinical records; Sales User reads Contacts.
STAFF_ROLES = ["Healthcare Administrator", "Physician", "Nursing User", "Sales User"]
PLATFORM_USER = "platform-admin@platform.test"


def ensure_master_key():
	if not (os.environ.get("CLINIC_MASTER_KEY") or frappe.conf.get("clinic_master_key")):
		frappe.local.conf["clinic_master_key"] = base64.b64encode(os.urandom(32)).decode()


def _get_or_insert(doctype: str, name: str | None, values: dict, filters: dict | None = None):
	existing = frappe.db.get_value(doctype, filters or name, "name") if (filters or name) else None
	if existing:
		return frappe.get_doc(doctype, existing)
	return frappe.get_doc({"doctype": doctype, **values}).insert()


def _gender(name: str):
	if not frappe.db.exists("Gender", name):
		frappe.get_doc({"doctype": "Gender", "gender": name}).insert()


def make_user(email: str, roles: list[str], user_type: str = "System User") -> str:
	if not frappe.db.exists("User", email):
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
				"user_type": user_type,
			}
		)
		user.insert()
	missing = set(roles) - set(frappe.get_roles(email))
	if missing:
		frappe.get_doc("User", email).add_roles(*sorted(missing))
	return email


def give_role_past_guards(user: str, role: str):
	"""A role the User guards refuse through a normal save (e.g. a platform role on a clinic member,
	specs/029), written directly: the state a row left from before the guards would leave."""
	frappe.get_doc(
		{
			"doctype": "Has Role",
			"name": frappe.generate_hash(length=10),
			"parent": user,
			"parenttype": "User",
			"parentfield": "roles",
			"role": role,
		}
	).db_insert()
	frappe.clear_cache(user=user)
	from clinic_network import tenancy

	tenancy.clear_membership_cache()


def grant_clinic(user: str, company: str):
	if not frappe.db.exists("User Permission", {"user": user, "allow": "Company", "for_value": company}):
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "Company",
				"for_value": company,
				"apply_to_all_doctypes": 1,
			}
		).insert()


def ensure_erpnext_masters():
	"""The master data ERPNext's setup wizard installs (warehouse types, groups, UOMs, ...)."""
	if not frappe.db.exists("Warehouse Type", "Transit"):
		from erpnext.setup.setup_wizard.operations.install_fixtures import install

		install(country="United States")


def make_company(company: str, abbr: str) -> str:
	ensure_erpnext_masters()
	if not frappe.db.exists("Company", company):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": company,
				"abbr": abbr,
				"default_currency": "USD",
				"country": "United States",
				"create_chart_of_accounts_based_on": "Standard Template",
				"chart_of_accounts": "Standard",
			}
		).insert()
	return company


def make_clinic(key: str) -> frappe._dict:
	spec = CLINICS[key]
	company = make_company(spec["company"], spec["abbr"])
	_get_or_insert(
		"Clinic Account", company, {"clinic_name": f"Clinic {key}", "company": company, "status": "Active"}
	)
	_get_or_insert(
		"Clinic Domain",
		spec["domain"],
		{"domain": spec["domain"], "company": company, "is_primary": 1, "dns_verified": 1},
	)
	slug = key.lower()
	staff = make_user(f"staff-{slug}@clinic-{slug}.test", STAFF_ROLES)
	grant_clinic(staff, company)

	practitioner = _get_or_insert(
		"Healthcare Practitioner",
		None,
		{"first_name": f"Practitioner {key}", "company": company},
		filters={"first_name": f"Practitioner {key}"},
	)
	unit = _get_or_insert(
		"Healthcare Service Unit",
		None,
		{
			"healthcare_service_unit_name": f"Ward {key}",
			"is_group": 1,
			# Marley creates this root for every Company
			"parent_healthcare_service_unit": f"All Healthcare Service Units - {spec['abbr']}",
			"company": company,
		},
		filters={"healthcare_service_unit_name": f"Ward {key}", "company": company},
	)
	patient = _get_or_insert(
		"Patient",
		None,
		{"first_name": f"Patient {key}", "sex": "Female", "company": company},
		filters={"first_name": f"Patient {key}"},
	)
	client = make_user(f"client-{slug}@clinic-{slug}.test", [], user_type="Website User")
	portal_patient = _get_or_insert(
		"Patient",
		None,
		{"first_name": f"Portal Patient {key}", "sex": "Female", "company": company, "user_id": client},
		filters={"first_name": f"Portal Patient {key}"},
	)
	vitals = _get_or_insert(
		"Vital Signs",
		None,
		{"patient": patient.name, "company": company, "temperature": "37"},
		filters={"patient": patient.name},
	)
	contact = _get_or_insert(
		"Contact",
		None,
		{
			"first_name": f"Contact of Patient {key}",
			"links": [{"link_doctype": "Patient", "link_name": patient.name}],
		},
		filters={"first_name": f"Contact of Patient {key}"},
	)
	return frappe._dict(
		key=key,
		company=company,
		domain=spec["domain"],
		staff=staff,
		client=client,
		practitioner=practitioner.name,
		unit=unit.name,
		patient=patient.name,
		portal_patient=portal_patient.name,
		vitals=vitals.name,
		contact=contact.name,
	)


def make_two_clinics() -> frappe._dict:
	"""Clinic A, Clinic B and a platform operator. Safe to call repeatedly."""
	ensure_master_key()
	_gender("Female")
	a, b = make_clinic("A"), make_clinic("B")
	platform = make_user(PLATFORM_USER, ["Platform Admin"])
	return frappe._dict(A=a, B=b, platform=platform)


# Records each clinic owns, as (doctype, attribute on the clinic dict).
CLINIC_RECORDS = [
	("Patient", "patient"),
	("Healthcare Practitioner", "practitioner"),
	("Healthcare Service Unit", "unit"),
	("Vital Signs", "vitals"),
	("Contact", "contact"),
]
