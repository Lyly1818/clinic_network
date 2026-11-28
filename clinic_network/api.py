"""clinic_network.api v1: the only module other apps may import (contracts/api.md, ADR-002)."""

import inspect
from contextlib import contextmanager

import frappe
from frappe import _

from clinic_network import audit, crypto, tenancy
from clinic_network.crypto import ClinicDecryptionError

# Re-exported so clinical apps can register them as hooks on their own DocTypes.
from clinic_network.scope import has_permission as same_clinic_has_permission
from clinic_network.scope import query_conditions as same_clinic_query

__all__ = [
	"ClinicDecryptionError",
	"assert_same_clinic",
	"cross_clinic",
	"current_clinic",
	"decrypt",
	"encrypt",
	"log_access",
	"registered_modules",
	"same_clinic_has_permission",
	"same_clinic_query",
]


def current_clinic() -> str | None:
	return tenancy.current_clinic()


def assert_same_clinic(doc) -> None:
	clinic = current_clinic()
	if (
		clinic
		and doc.get("company")
		and doc.get("company") != clinic
		and not frappe.flags.get("cross_clinic")
	):
		frappe.throw(_("This record belongs to another clinic."), frappe.PermissionError)


def encrypt(text: str | None, company: str) -> str | None:
	return crypto.encrypt(text, company)


def decrypt(value: str | None, company: str) -> str | None:
	return crypto.decrypt(value, company)


def log_access(doc, action: str, reason: str | None = None) -> None:
	audit.enqueue(doc, action, reason)


def registered_modules(company: str) -> list[dict]:
	modules = []
	for module in frappe.get_hooks("clinic_modules") or []:
		active = bool(frappe.get_attr(module["is_active"])(company))
		modules.append({**module, "active": active})
	return modules


@contextmanager
def cross_clinic(reason: str):
	"""Lift clinic filtering for a block of code; every use is logged with user, reason and caller."""
	if not (reason or "").strip():
		frappe.throw(_("A reason is required to work across clinics."))
	caller = inspect.stack()[2]
	entry = frappe.get_doc(
		{
			"doctype": "Cross Clinic Access Log",
			"user": frappe.session.user,
			"reason": reason,
			"function": f"{caller.frame.f_globals.get('__name__')}.{caller.function}",
		}
	)
	# The log must be written whatever the caller may read.
	entry.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	depth = frappe.flags.get("cross_clinic") or 0
	frappe.flags.cross_clinic = depth + 1
	try:
		yield
	finally:
		frappe.flags.cross_clinic = depth
