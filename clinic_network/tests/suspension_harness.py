"""Suspension harness: one test clinic driven through every lifecycle status, and probes that try
each capability through each path (spec 3.6; specs/005-suspension SC-001).

The expected matrix is copied from spec 3.6 / contracts/lifecycle.md, not imported from code, so a
change on either side fails the suite. A probe returns True when the action got past the lifecycle
enforcement. A write probe that fails for another reason (Marley's own validation) still counts as
allowed: only `ClinicLifecycleError` (or, for reads, any PermissionError) counts as refused.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests.classes.context_managers import freeze_time, set_user
from frappe.utils import add_days

from clinic_network import lifecycle, tenancy
from clinic_network.tests.fixtures import (
	STAFF_ROLES,
	_get_or_insert,
	ensure_master_key,
	grant_clinic,
	make_company,
	make_user,
)

STATUSES = ["Trial", "Active", "Past due", "Suspended", "Cancelled", "Archived"]
_ALL = {"sign_in", "read", "write", "create_appointments", "export", "sign_started_notes"}
EXPECTED = {
	"Trial": _ALL,
	"Active": _ALL,
	"Past due": _ALL,
	"Suspended": {"sign_in", "read", "export", "sign_started_notes"},
	"Cancelled": {"sign_in", "export"},
	"Archived": set(),
}

CLINIC_S = {"company": "Clinic S (Test)", "abbr": "CST", "domain": "clinic-s.test"}


def make_clinic_s() -> frappe._dict:
	"""A third clinic whose status the suspension tests change (A and B stay Active)."""
	ensure_master_key()
	company = make_company(CLINIC_S["company"], CLINIC_S["abbr"])
	if not frappe.db.exists("Clinic Account", company):
		frappe.get_doc(
			{"doctype": "Clinic Account", "clinic_name": "Clinic S", "company": company, "status": "Active"}
		).insert()
	_get_or_insert(
		"Clinic Domain",
		CLINIC_S["domain"],
		{"domain": CLINIC_S["domain"], "company": company, "is_primary": 1, "dns_verified": 1},
	)
	staff = make_user("staff-s@clinic-s.test", STAFF_ROLES)
	grant_clinic(staff, company)
	patient = _get_or_insert(
		"Patient",
		None,
		{"first_name": "Patient S", "sex": "Female", "company": company},
		filters={"first_name": "Patient S"},
	)
	client = make_user("client-s@clinic-s.test", [], user_type="Website User")
	_get_or_insert(
		"Patient",
		None,
		{"first_name": "Portal Patient S", "sex": "Female", "company": company, "user_id": client},
		filters={"first_name": "Portal Patient S"},
	)
	practitioner = _get_or_insert(
		"Healthcare Practitioner",
		None,
		{"first_name": "Practitioner S", "company": company},
		filters={"first_name": "Practitioner S"},
	)
	tenancy.clear_membership_cache()
	return frappe._dict(
		company=company,
		domain=CLINIC_S["domain"],
		staff=staff,
		client=client,
		patient=patient.name,
		practitioner=practitioner.name,
	)


def _reset(company: str, status: str = "Active"):
	"""Test set-up only: replace the account with a fresh one (as test_lifecycle.new_account). The
	exports a cancellation queued go too: modules that commit would otherwise keep them."""
	frappe.db.delete("Clinic Lifecycle Event", {"company": company})
	frappe.db.delete("Clinic Data Export", {"company": company})
	frappe.db.delete("Clinic Account", {"company": company})
	frappe.clear_document_cache("Clinic Account", company)
	frappe.get_doc(
		{
			"doctype": "Clinic Account",
			"clinic_name": f"Clinic {company}",
			"company": company,
			"status": status,
		}
	).insert()
	tenancy.clear_membership_cache()


def put_in(company: str, status: str):
	"""Drive the clinic to `status` through real lifecycle transitions (time frozen where the
	lifecycle guards a transition by date). Touches no other account."""
	_reset(company, "Trial" if status == "Trial" else "Active")
	if status in ("Trial", "Active"):
		return
	if status in ("Past due", "Suspended"):
		lifecycle.payment_failed(company, "synthetic: payment failed")
		if status == "Suspended":
			grace_end = frappe.db.get_value("Clinic Account", company, "grace_ends_on")
			with freeze_time(grace_end):
				lifecycle.transition(company, lifecycle.SUSPENDED, "synthetic: grace ended", "Scheduler")
		return
	lifecycle.cancel(company, "synthetic: clinic cancelled", "Clinic")
	if status == "Archived":
		# daily() lists Cancelled and Archived accounts with ["in", (...)]: let it see only this one
		only_this = lambda wanted, **filters: [company] if isinstance(wanted, list) else []  # noqa: E731
		purge_due = frappe.db.get_value("Clinic Account", company, "purge_due_on")
		with patch.object(lifecycle, "_accounts", side_effect=only_this), patch.object(lifecycle, "_commit"):
			for days in (30, 7, 0):
				with freeze_time(add_days(purge_due, -days)):
					lifecycle.daily()
	frappe.clear_document_cache("Clinic Account", company)
	assert lifecycle.status_of(company) == status, (status, lifecycle.status_of(company))


@contextmanager
def as_user(user: str):
	with set_user(user):
		try:
			yield
		finally:
			frappe.clear_messages()


def lifecycle_refused(fn, hooks_only: bool = False) -> bool:
	"""Refused: by the document hooks (ClinicLifecycleError) or by has_permission (a plain
	PermissionError). In a status that allows the action the probe must not be refused at all, so a
	PermissionError from anything else fails the test too. Other errors (Marley's own validation)
	don't count as refusals. `hooks_only`: count only the document hooks' ClinicLifecycleError (for
	probes that bypass permission checks, where a role check would mean something else)."""
	from clinic_network.suspension import ClinicLifecycleError

	try:
		fn()
	except ClinicLifecycleError:
		return True
	except frappe.PermissionError:
		return not hooks_only
	except Exception:
		return False
	finally:
		frappe.clear_messages()
	return False


def read_refused(fn) -> bool:
	try:
		return not fn()
	except frappe.PermissionError:
		return True
	finally:
		frappe.clear_messages()
