"""Helpers for the export and purge tests (synthetic data only; constitution V)."""

import io
import json
import zipfile
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.query_builder import Table
from frappe.tests.classes.context_managers import freeze_time, set_user
from frappe.utils import add_days, today

from clinic_network import lifecycle, tenancy
from clinic_network.tests.fixtures import grant_clinic, make_company, make_user

CLINIC_ADMIN = "Clinic Admin"


def ensure_clinic_admin_role():
	if not frappe.db.exists("Role", CLINIC_ADMIN):
		frappe.get_doc({"doctype": "Role", "role_name": CLINIC_ADMIN, "desk_access": 1}).insert()


def make_admin(key: str, company: str) -> str:
	ensure_clinic_admin_role()
	user = make_user(f"admin-{key.lower()}@clinic-{key.lower()}.test", [CLINIC_ADMIN])
	grant_clinic(user, company)
	tenancy.clear_membership_cache()
	return user


@contextmanager
def on_host(company: str | None, user: str):
	"""Act as `user` on `company`'s address (api.current_clinic())."""
	with set_user(user), patch.object(tenancy, "in_request", return_value=True):
		frappe.local.clinic_company = company
		try:
			yield
		finally:
			frappe.local.clinic_company = None


def attach_file(doctype: str, name: str, file_name: str, content: bytes) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": doctype,
			"attached_to_name": name,
			"content": content,
			"is_private": 1,
		}
	).insert()
	return doc.name


def read_zip(path: str) -> zipfile.ZipFile:
	with open(path, "rb") as f:
		return zipfile.ZipFile(io.BytesIO(f.read()))


def zip_records(zf: zipfile.ZipFile) -> dict[str, list[dict]]:
	"""DocType -> records, from records/<DocType>.json."""
	out = {}
	for member in zf.namelist():
		if member.startswith("records/") and member.endswith(".json"):
			out[member[len("records/") : -len(".json")]] = json.loads(zf.read(member))
	return out


def throwaway_clinic(key: str, name: str, abbr: str, status: str = "Active") -> frappe._dict:
	"""A clinic of its own (Company, Clinic Account, admin, staff, portal client, patient,
	practitioner, vital signs, contact), for tests that change its status or delete it. It starts
	with no exports: a site where an earlier run committed this clinic's rows keeps them."""
	company = make_company(name, abbr)
	frappe.db.delete("Clinic Data Export", {"company": company})
	if not frappe.db.exists("Clinic Account", company):
		frappe.get_doc(
			{"doctype": "Clinic Account", "clinic_name": name, "company": company, "status": status}
		).insert()
	slug = key.lower()
	admin = make_admin(key, company)
	staff = make_user(f"staff-{slug}@clinic-{slug}.test", ["Healthcare Administrator", "Physician"])
	grant_clinic(staff, company)
	client = make_user(f"client-{slug}@clinic-{slug}.test", [], user_type="Website User")
	tenancy.clear_membership_cache()
	practitioner = frappe.get_doc(
		{"doctype": "Healthcare Practitioner", "first_name": f"Practitioner {key}", "company": company}
	).insert()
	patient = frappe.get_doc(
		{"doctype": "Patient", "first_name": f"Patient {key}", "sex": "Female", "company": company}
	).insert()
	portal_patient = frappe.get_doc(
		{
			"doctype": "Patient",
			"first_name": f"Portal Patient {key}",
			"sex": "Female",
			"company": company,
			"user_id": client,
		}
	).insert()
	vitals = frappe.get_doc(
		{"doctype": "Vital Signs", "patient": patient.name, "company": company, "temperature": "37"}
	).insert()
	contact = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": f"Contact of Patient {key}",
			"links": [{"link_doctype": "Patient", "link_name": patient.name}],
		}
	).insert()
	return frappe._dict(
		key=key,
		company=company,
		admin=admin,
		staff=staff,
		client=client,
		practitioner=practitioner.name,
		patient=patient.name,
		portal_patient=portal_patient.name,
		vitals=vitals.name,
		contact=contact.name,
	)


def archive(company: str):
	"""Cancel, then run the daily job through the notices to Archived (frozen time). Leaves the
	clock at the purge date: call inside `freeze_time(purge_date(company))` to purge."""
	lifecycle.cancel(company, "synthetic: clinic cancelled", "Clinic")
	purge_due = frappe.db.get_value("Clinic Account", company, "purge_due_on")
	for days in (30, 7, 0):
		with freeze_time(add_days(purge_due, -days)):
			lifecycle.daily()
	return purge_due


def no_commits():
	"""lifecycle.daily commits per account; tests roll back instead."""
	return patch.object(lifecycle, "_commit")


def days_ago(days: int):
	return add_days(today(), -days)


def table_rows(table: str, doctype: str, names) -> list[dict]:
	"""Rows of a framework table keyed by (doctype, name): `__global_search`, `__Auth`."""
	if not names:
		return []
	t = Table(table)
	query = frappe.qb.from_(t).select("*").where((t.doctype == doctype) & t.name.isin(list(names)))
	return query.orderby(t.name).run(as_dict=True)


def planted_file(doctype: str, name: str, field: str, url: str) -> str:
	"""A File of the clinic whose path was later changed, as an update would leave it. Written
	directly: the File update check (clinic_network.data.files) now refuses such a save."""
	# unique content: Frappe gives a new upload of known content the URL of the row that has it
	key = frappe.generate_hash(length=8)
	file = attach_file(doctype, name, f"planted-{key}.txt", f"synthetic planted {key}".encode())
	frappe.db.set_value("File", file, field, url, update_modified=False)
	return file
