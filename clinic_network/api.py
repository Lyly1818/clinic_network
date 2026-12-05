"""clinic_network.api v1.2: the only module other apps may import (contracts/api.md, ADR-002, ADR-005)."""

import sys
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
	"has_feature",
	"log_access",
	"registered_modules",
	"same_clinic_has_permission",
	"same_clinic_query",
	"send",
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


def has_feature(company: str, feature: str) -> bool:
	"""Whether the clinic's plan includes `feature` (ADR-005 §1-2; v1.1). Feature names:
	directory_profile, booking_page, messaging, reminders, checkins, clinical_records. An unknown
	name raises ValueError. A clinic member may ask only about their own clinic, a guest only about
	directory_profile and booking_page (PermissionError otherwise). Lifecycle isn't considered."""
	from clinic_network.billing import plans

	return plans.has_feature(company, feature)


def send(
	company: str,
	to: tuple[str, str],
	purpose: str,
	template: str,
	context: dict,
	*,
	channel: str | None = None,
	key: str | None = None,
	reference: tuple[str, str] | None = None,
) -> str:
	"""Queue a message to a person of a clinic; returns the Clinic Message Log name (ADR-005 §1, §3-5;
	v1.2). `to` and `reference` are (doctype, name) of the clinic; `purpose` is reminder, booking,
	checkin or followup; `template` a registered template of that purpose whose variables are exactly
	`context`'s keys; `channel` None, "whatsapp" or "email"; `key` makes the call idempotent per
	clinic. Class `all` may name any clinic, a clinic member only their own; platform staff and
	guests are refused (PermissionError). A message the clinic's lifecycle, plan, consent or channels
	don't allow is logged Skipped with its reason; delivery failures never raise."""
	from clinic_network import messaging

	return messaging.send(
		company, to, purpose, template, context, channel=channel, key=key, reference=reference
	)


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
	caller = sys._getframe(2)  # 0: this generator, 1: contextlib's __enter__, 2: the caller
	audit.log_cross_clinic(reason, f"{caller.f_globals.get('__name__')}.{caller.f_code.co_name}")
	depth = frappe.flags.get("cross_clinic") or 0
	frappe.flags.cross_clinic = depth + 1
	try:
		yield
	finally:
		frappe.flags.cross_clinic = depth
