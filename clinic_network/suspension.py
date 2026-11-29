"""Enforce the Clinic Account capability matrix across the site, and show banners (spec 3.6).

`lifecycle.can()` answers what a clinic may do in its current status; this module makes every
path respect it: sign-in (login and every request), reads, writes, new appointments, exports and
the signing of notes that were already started. Contract:
specs/005-suspension/contracts/suspension.md.

Enforcement only adds refusals to Wave 1's isolation; it never allows anything Wave 1 refuses.
Actors of access class `all` (Administrator, scheduler jobs, `api.cross_clinic`) and Companies that
aren't clinics are never restricted.
"""

import frappe
from frappe import _
from frappe.utils import date_diff, formatdate, getdate, today
from werkzeug.exceptions import HTTPException
from werkzeug.utils import redirect

from clinic_network import api, lifecycle, tenancy
from clinic_network.scope import DIRECT, VIA_PARENT, scope_of
from clinic_network.tenancy import ALL, CLINIC


class ClinicLifecycleError(frappe.PermissionError):
	"""A clinic's subscription status doesn't allow this (HTTP 403)."""


EXPORT_PAGE = "/clinic-export"

# Requests a signed-in member reaches without `read` (a Cancelled clinic).
REACHABLE_WITHOUT_READ = frozenset(
	{
		"login",
		"logout",
		"frappe.auth.get_logged_user",
		"clinic_network.suspension.banner",
	}
)
REACHABLE_PAGES_WITHOUT_READ = frozenset({EXPORT_PAGE, "/login", "/logout"})

# Upstream methods that hand records out of the system: need `read` and `export`.
EXPORT_METHODS = frozenset(
	{
		"frappe.desk.reportview.export_query",
		"frappe.desk.query_report.export_query",
		"frappe.core.doctype.data_export.exporter.export_data",
		"frappe.utils.print_format.download_pdf",
		"frappe.utils.print_format.download_multi_pdf",
		"frappe.utils.print_format.download_multi_pdf_async",
		"frappe.utils.print_format.report_to_pdf",
		"frappe.www.printview.get_html_and_style",
		"frappe.www.printview.get_rendered_raw_commands",
	}
)
EXPORT_PAGES = frozenset({"/printview", "/printpreview"})

# Whitelisted Marley methods that write clinic records with db.set_value / db_set, which fire no
# document hooks: they need `write` at the request. test_suspension scans Marley for new ones.
WRITES_WITHOUT_HOOKS = frozenset(
	{
		"healthcare.controllers.service_request_controller.set_request_status",
		"healthcare.healthcare.utils.get_drugs_to_invoice",  # sets Patient.customer
		"healthcare.healthcare.doctype.clinical_procedure_template.clinical_procedure_template.change_item_code_from_template",
		"healthcare.healthcare.doctype.healthcare_service_unit_type.healthcare_service_unit_type.change_item_code",
		"healthcare.healthcare.doctype.inpatient_record.inpatient_record.schedule_discharge",
		"healthcare.healthcare.doctype.inpatient_record.inpatient_record.set_ip_order_cancelled",
		"healthcare.healthcare.doctype.lab_test.lab_test.update_status",
		"healthcare.healthcare.doctype.lab_test_template.lab_test_template.change_test_code_from_template",
		"healthcare.healthcare.doctype.medication.medication.change_item_code_from_medication",
		"healthcare.healthcare.doctype.medication_request.medication_request.set_medication_request_status",
		"healthcare.healthcare.doctype.observation.observation.add_note",
		"healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_status",
		"healthcare.healthcare.doctype.patient_encounter.patient_encounter.create_service_request",
		"healthcare.healthcare.doctype.service_request.service_request.make_observation",
		"healthcare.healthcare.doctype.therapy_type.therapy_type.change_item_code_from_therapy",
		"healthcare.healthcare.doctype.treatment_counselling.treatment_counselling.create_ip_from_treatment_counselling",
	}
)
# Whitelisted document methods (run_doc_method) of Marley DocTypes that write the same way.
WRITE_DOC_METHODS = frozenset(
	{
		"Clinical Procedure.complete_procedure",
		"Clinical Procedure.start_procedure",
		"Emergency Record.create_insurance_coverage",
		"Emergency Record.create_sales_invoice",
		"Emergency Record.merge_patient",
		"Inpatient Record.create_insurance_coverage",
	}
)
RUN_DOC_METHOD = frozenset({"run_doc_method", "runserverobj", "frappe.handler.run_doc_method"})
# Whitelisted Marley methods the scan flags that were reviewed as not writing clinic records.
REVIEWED_NOT_CLINIC_WRITES: frozenset[str] = frozenset()

APPOINTMENT_DOCTYPES = ("Patient Appointment",)
# Records written as a side effect of reading (the read audit of a print, a cached report run).
READ_SIDE_EFFECTS = frozenset({"Clinic Audit Log", "Prepared Report"})
# What a clinical app's classifier may ask for instead of `write`.
WRITE_CAPABILITIES = ("write", "create_appointments", "sign_started_notes")
READ_PTYPES = frozenset({"read", "select", "report", "print", "export", "email", "share"})
EXPORT_PTYPES = frozenset({"print", "export"})


# --- which clinic an actor is restricted by ------------------------------------------------------


def _member_clinic(user: str | None = None) -> str | None:
	kind, clinic = tenancy.access(user)
	return clinic if kind == CLINIC else None


def _write_clinic(doc) -> str | None:
	"""The clinic whose capabilities govern this write, or None (unrestricted)."""
	kind, clinic = tenancy.access()
	if kind == ALL:
		return None
	if not _is_clinic_data(doc):
		return None
	if kind == CLINIC:
		return clinic
	company = doc.get("company")
	return company if company in tenancy.clinic_companies() else None


def _is_clinic_data(doc) -> bool:
	if doc.doctype == "Data Import":
		return scope_of(doc.get("reference_doctype") or "") == DIRECT
	return scope_of(doc.doctype) == DIRECT


# --- writes (doc_events "*") ---------------------------------------------------------------------


def appointment_doctypes() -> set[str]:
	doctypes = set(APPOINTMENT_DOCTYPES)
	for module in frappe.get_hooks("clinic_modules") or []:
		doctypes.update(module.get("appointment_doctypes") or [])
	return doctypes


def _classifiers(doctype: str) -> list[str]:
	paths = (frappe.get_hooks("clinic_write_capability") or {}).get(doctype) or []
	return [paths] if isinstance(paths, str) else list(paths)


def _own_contact(doc) -> bool:
	"""The acting user's own Contact, which Frappe syncs when they edit their profile."""
	return doc.doctype == "Contact" and bool(doc.get("user")) and doc.get("user") == frappe.session.user


def required_capability(doc, ptype: str) -> str | None:
	"""The one capability a write of `doc` needs (contracts/suspension.md); None if exempt."""
	if doc.doctype in READ_SIDE_EFFECTS or _own_contact(doc):
		return None
	for path in _classifiers(doc.doctype):
		capability = frappe.get_attr(path)(doc, ptype)
		if capability is None:
			continue
		if capability not in WRITE_CAPABILITIES:
			raise ValueError(f"{path} returned {capability!r}; expected one of {WRITE_CAPABILITIES}")
		if capability == "sign_started_notes" and ptype == "create":
			return "write"  # only a note that already exists can be "started"
		return capability
	if ptype == "create" and doc.doctype in appointment_doctypes():
		return "create_appointments"
	return "write"


def _check_write(doc, ptype: str) -> None:
	doc.flags.clinic_lifecycle_checked = True
	clinic = _write_clinic(doc)
	if not clinic:
		return
	capability = required_capability(doc, ptype)
	if capability and not lifecycle.can(clinic, capability):
		raise ClinicLifecycleError(_refusal_message(clinic, capability))


def check_insert(doc, method=None):
	_check_write(doc, "create")


def check_save(doc, method=None):
	"""validate: runs on insert too, which check_insert already covered."""
	if doc.is_new():
		return
	_check_write(doc, "submit" if getattr(doc, "_action", None) == "submit" else "write")


def check_cancel(doc, method=None):
	_check_write(doc, "cancel")


def check_update_after_submit(doc, method=None):
	_check_write(doc, "write")


def check_delete(doc, method=None):
	_check_write(doc, "delete")


def check_rename(doc, method=None, *args, **kwargs):
	_check_write(doc, "write")


def backstop(doc, method=None):
	"""on_update / on_cancel / on_update_after_submit: `flags.ignore_validate` skips the before-hooks;
	refuse here instead (the request's transaction is rolled back)."""
	if not doc.flags.get("clinic_lifecycle_checked"):
		_check_write(doc, "write")
	doc.flags.clinic_lifecycle_checked = False


DOC_EVENTS = {
	"before_insert": "check_insert",
	"validate": "check_save",
	"before_cancel": "check_cancel",
	"before_update_after_submit": "check_update_after_submit",
	"on_trash": "check_delete",
	"before_rename": "check_rename",
	"on_update": "backstop",
	"on_cancel": "backstop",
	"on_update_after_submit": "backstop",
}


# --- reads (permission hooks "*"; can only deny) --------------------------------------------------


def query_conditions(user: str | None = None, doctype: str | None = None) -> str:
	clinic = _member_clinic(user)
	if not clinic or not doctype or lifecycle.can(clinic, "read"):
		return ""
	return "1=0" if scope_of(doctype) in (DIRECT, VIA_PARENT) else ""


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	if ptype not in READ_PTYPES:
		return True  # writes are refused by the document hooks, with a message that says why
	clinic = _member_clinic(user)
	if not clinic or scope_of(doc.doctype) != DIRECT:
		return True
	if not lifecycle.can(clinic, "read"):
		return False
	return ptype not in EXPORT_PTYPES or lifecycle.can(clinic, "export")


# --- sign-in and requests -------------------------------------------------------------------------


def check_login(login_manager):
	"""on_login: a member of a clinic that can't sign in (Archived) is refused."""
	clinics = tenancy.user_clinics(login_manager.user)
	if len(clinics) == 1 and not lifecycle.can(next(iter(clinics)), "sign_in"):
		frappe.throw(_refusal_message(next(iter(clinics)), "sign_in"), frappe.AuthenticationError)


def export_methods() -> set[str]:
	return set(frappe.get_hooks("clinic_export_methods") or [])


def _json(value) -> dict:
	if isinstance(value, str):
		try:
			value = frappe.parse_json(value)
		except ValueError:
			return {}
	return value if isinstance(value, dict) else {}


def _controller_module(doctype: str) -> str | None:
	from frappe.model.base_document import get_controller

	try:
		return get_controller(doctype).__module__
	except Exception:
		return None


def requested_method(path: str, args: dict | None = None) -> tuple[str | None, str | None]:
	"""(dotted method, "DocType.method") a request calls; either may be None."""
	args = args or {}
	parts = [p for p in path.split("/") if p]
	if parts[:1] != ["api"]:
		return None, None
	if parts[1:2] in (["v1"], ["v2"]):
		parts = parts[:1] + parts[2:]
	if parts[1:2] == ["document"] and len(parts) >= 6 and parts[4] == "method":
		return None, f"{parts[2]}.{parts[5]}"  # /api/v2/document/<doctype>/<name>/method/<method>
	if parts[1:2] != ["method"] or len(parts) < 3:
		return None, None
	if len(parts) >= 4:  # /api/v2/method/<doctype>/<method>: a function of the DocType's module
		module = _controller_module(parts[2])
		return (f"{module}.{parts[3]}" if module else None), None
	method = parts[2]
	if method in RUN_DOC_METHOD:
		doc = _json(args.get("docs")) or _json(args.get("document"))
		doctype = args.get("dt") or doc.get("doctype")
		return method, (f"{doctype}.{args.get('method')}" if doctype and args.get("method") else None)
	return method, None


def request_needs(path: str, cmd: str | None = None, args: dict | None = None) -> tuple[str, ...]:
	"""Capabilities a request to `path` needs (the order is the order they are checked in)."""
	# frappe.app dispatches on form_dict.cmd before looking at the path, so cmd wins
	method, doc_method = requested_method(f"/api/method/{cmd}", args) if cmd else requested_method(path, args)
	page = "/" + path.strip("/")
	if doc_method in WRITE_DOC_METHODS:
		return ("sign_in", "read", "write")
	if method:
		if method in REACHABLE_WITHOUT_READ:
			return ("sign_in",)
		if method in export_methods():
			return ("sign_in", "export")
		if method in EXPORT_METHODS:
			return ("sign_in", "read", "export")
		if method in WRITES_WITHOUT_HOOKS:
			return ("sign_in", "read", "write")
		return ("sign_in", "read")
	if page in REACHABLE_PAGES_WITHOUT_READ:
		return ("sign_in",)
	if page in EXPORT_PAGES:
		return ("sign_in", "read", "export")
	return ("sign_in", "read")


def _is_page(request) -> bool:
	path = request.path
	return request.method in ("GET", "HEAD") and not path.startswith(("/api/", "/private/files/"))


def check_request():
	"""auth_hooks: every authenticated request (session cookie, API key, OAuth bearer)."""
	if not tenancy.in_request():
		return
	user = frappe.session.user
	if user in (None, "", "Guest"):
		return
	clinic = _member_clinic(user)
	if not clinic:
		return
	request = frappe.local.request
	form_dict = frappe.local.form_dict
	needs = request_needs(request.path, form_dict.get("cmd"), form_dict)
	missing = [c for c in needs if not lifecycle.can(clinic, c)]
	if not missing:
		return
	if missing[0] == "sign_in":
		frappe.throw(_refusal_message(clinic, "sign_in"), frappe.AuthenticationError)
	if missing[0] == "read" and _is_page(request):
		raise HTTPException(response=redirect(EXPORT_PAGE, 302))
	raise ClinicLifecycleError(_refusal_message(clinic, missing[0]))


# --- messages and banners -------------------------------------------------------------------------


def _refusal_message(clinic: str, capability: str) -> str:
	status = lifecycle.status_of(clinic)
	if capability == "sign_in":
		return _("This clinic's account is closed.")
	if status == lifecycle.CANCELLED:
		return _("This clinic's subscription has ended: only its data export is available.")
	if capability == "create_appointments":
		return _("This clinic is suspended: new appointments can't be booked until payment is made.")
	if capability == "export":
		return _("This clinic's data can't be exported in its current state.")
	if capability == "read":
		return _("This clinic's records aren't available in its current state.")
	return _(
		"This clinic is suspended: records can be read and exported but not changed until payment is made."
	)


def _days_left(date) -> int | None:
	return date_diff(getdate(date), getdate(today())) if date else None


def _staff_banner(info) -> dict | None:
	status = info.status
	if status == lifecycle.PAST_DUE:
		days = _days_left(info.grace_ends_on)
		return _payload(
			"billing",
			status,
			_("A payment failed. Update your payment details within {0} days to keep full access.").format(
				max(days or 0, 0)
			),
			days,
			info.grace_ends_on,
		)
	if status == lifecycle.SUSPENDED:
		return _payload(
			"suspended",
			status,
			_(
				"Your clinic is suspended for non-payment. You can read and export records and sign notes "
				"already started; new appointments and other changes are paused until payment."
			),
		)
	if status == lifecycle.CANCELLED:
		days = _days_left(info.purge_due_on)
		return _payload(
			"cancelled",
			status,
			_(
				"Your clinic's subscription is cancelled. Download your export before {0}: then its data is deleted."
			).format(formatdate(info.purge_due_on)),
			days,
			info.purge_due_on,
		)
	return None


def _notice(company: str) -> dict | None:
	if lifecycle.can(company, "create_appointments"):
		return None
	return _payload(
		"notice",
		None,
		_("Online booking and changes are not available at the moment. Please contact the clinic directly."),
	)


def _payload(kind, status, message, days_left=None, date=None) -> dict:
	return {
		"kind": kind,
		"status": status,
		"message": message,
		"days_left": days_left,
		"date": str(date) if date else None,
	}


def _is_staff(user: str) -> bool:
	return frappe.get_cached_value("User", user, "user_type") == "System User"


def banner_for(user: str, company: str | None) -> dict | None:
	"""The banner `user` sees on `company`'s address. Callers pass api.current_clinic()."""
	if not company:
		return None
	info = lifecycle.deadlines(company)
	if not info:
		return None
	kind, clinic = tenancy.access(user)
	if kind == CLINIC and clinic == company:
		return _staff_banner(info) if _is_staff(user) else _notice(company)
	if kind == CLINIC or kind == ALL or kind == tenancy.PLATFORM:
		return None  # another clinic's member, Administrator or a platform user: nothing to show
	return _notice(company)  # a visitor on the clinic's address


# Reviewed: guests on a clinic's address get only the neutral portal notice; the clinic comes from
# the address (api.current_clinic()), no argument is read, and nothing but the notice is returned.
@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def banner() -> dict | None:
	"""The current user's banner on this address. The clinic is never taken from an argument."""
	return banner_for(frappe.session.user, api.current_clinic())


def boot_session(bootinfo):
	bootinfo.clinic_banner = banner_for(frappe.session.user, api.current_clinic())


def export_page_context() -> dict:
	"""Context for /clinic-export: the clinic's notice and, for its staff, the export download."""
	user = frappe.session.user
	company = api.current_clinic()
	context = {"banner": banner_for(user, company), "download_url": None, "is_staff": False}
	if not company or _member_clinic(user) != company:
		return context
	context["is_staff"] = _is_staff(user)
	methods = sorted(export_methods())
	if context["is_staff"] and methods and lifecycle.can(company, "export"):
		context["download_url"] = f"/api/method/{methods[0]}"
	return context
