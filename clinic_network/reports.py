"""Hide reports that can't be restricted to one clinic (research R5).

Query and Script reports run their own SQL, so permission hooks don't filter them. Every report
entry point (run, script, export, prepared and auto-email reports) calls Report.is_permitted()
through frappe.desk.query_report.get_report_doc; this mixin refuses clinic members any such report
that isn't declared safe in a `clinic_safe_reports` hook. Report Builder reports use get_list and
stay available.
"""

import frappe

from clinic_network import tenancy

OPEN_REPORT_TYPES = frozenset({"Report Builder"})


def safe_reports() -> set[str]:
	return set(frappe.get_hooks("clinic_safe_reports") or [])


def report_allowed(report, user: str | None = None) -> bool:
	if report.report_type in OPEN_REPORT_TYPES:
		return True
	kind, _clinic = tenancy.access(user)
	if kind == tenancy.ALL:
		return True
	return report.name in safe_reports()


class ClinicReportMixin:
	def is_permitted(self):
		return super().is_permitted() and report_allowed(self)
