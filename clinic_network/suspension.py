"""Enforce the Clinic Account capability matrix across the site, and show banners (spec 3.6).

`lifecycle.can()` answers what a clinic may do in its current status; this module makes every
path respect it: sign-in (login and every request), reads, writes, new appointments, exports and
the signing of notes that were already started. Contract:
specs/005-suspension/contracts/suspension.md.

Enforcement only adds refusals to Wave 1's isolation; it never allows anything Wave 1 refuses.
Actors of access class `all` (Administrator, scheduler jobs, `api.cross_clinic`) and Companies that
aren't clinics are never restricted.
"""

import datetime

import frappe
from frappe import _
from frappe.utils import date_diff, formatdate, getdate, today
from werkzeug.exceptions import HTTPException
from werkzeug.utils import redirect

from clinic_network import api, dispatch, lifecycle, tenancy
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

# Whitelisted upstream methods (Frappe, ERPNext, Marley) that write with db.set_value / db_set /
# SQL or a status update, which fire no document hooks: they need `write` at the request.
# test_suspension scans the installed apps for new ones (a heuristic; see the contract's limits).
WRITES_WITHOUT_HOOKS = frozenset(
	{
		# found by review, not by the scan (they write through a helper)
		"healthcare.healthcare.doctype.patient_appointment.patient_appointment.update_fee_validity",
		"healthcare.healthcare.doctype.service_request.service_request.set_service_request_status",
		"erpnext.accounts.doctype.account.account.merge_account",
		"erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.clear_clearing_date",
		"erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.update_clearance_date",
		"erpnext.accounts.doctype.cheque_print_template.cheque_print_template.create_or_update_cheque_print_format",
		"erpnext.accounts.doctype.process_payment_reconciliation.process_payment_reconciliation.pause_job_for_doc",
		"erpnext.accounts.doctype.process_payment_reconciliation.process_payment_reconciliation.trigger_job_for_doc",
		"erpnext.accounts.doctype.process_period_closing_voucher.process_period_closing_voucher.schedule_next_date",
		"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_emails",
		# calls send_emails(from_scheduler=True) for every auto-email statement (PR #50 post-merge L1)
		"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_auto_email",
		"erpnext.accounts.doctype.repost_payment_ledger.repost_payment_ledger.start_payment_ledger_repost",
		"erpnext.accounts.doctype.sales_invoice.sales_invoice.get_loyalty_programs",
		"erpnext.accounts.utils.update_cost_center",
		"erpnext.assets.doctype.asset.depreciation.restore_asset",
		"erpnext.assets.doctype.asset.depreciation.scrap_asset",
		"erpnext.buying.doctype.purchase_order.purchase_order.close_or_unclose_purchase_orders",
		"erpnext.buying.doctype.purchase_order.purchase_order.update_status",
		"erpnext.buying.report.supplier_quotation_comparison.supplier_quotation_comparison.set_default_supplier",
		"erpnext.controllers.accounts_controller.update_child_qty_rate",
		"erpnext.controllers.accounts_controller.update_company_master_and_address",
		"erpnext.manufacturing.doctype.work_order.work_order.close_work_order",
		"erpnext.manufacturing.doctype.work_order.work_order.stop_unstop",
		"erpnext.projects.doctype.project.project.create_duplicate_project",
		"erpnext.projects.doctype.project.project.update_costing_and_billing",
		"erpnext.selling.doctype.proforma_invoice.proforma_invoice.send_proforma_email",
		"erpnext.selling.doctype.sales_order.sales_order.close_or_unclose_sales_orders",
		"erpnext.selling.doctype.sales_order.sales_order.update_status",
		"erpnext.setup.doctype.employee.employee.create_user",
		"erpnext.setup.doctype.employee.employee.deactivate_sales_person",
		"erpnext.stock.doctype.delivery_note.delivery_note.update_delivery_note_status",
		"erpnext.stock.doctype.delivery_trip.delivery_trip.notify_customers",
		"erpnext.stock.doctype.material_request.material_request.update_status",
		"erpnext.stock.doctype.purchase_receipt.purchase_receipt.update_purchase_receipt_status",
		"erpnext.stock.report.stock_qty_vs_batch_qty.stock_qty_vs_batch_qty.update_batch_qty",
		"erpnext.support.doctype.issue.issue.set_multiple_status",
		"erpnext.support.doctype.issue.issue.set_status",
		"erpnext.utilities.doctype.video.video.batch_update_youtube_data",
		"frappe.automation.doctype.auto_repeat.auto_repeat.update_reference",
		"frappe.core.doctype.communication.email.undo_email_send",
		"frappe.core.doctype.data_import.data_import.stop_data_import",
		"frappe.core.doctype.deleted_document.deleted_document.restore",
		"frappe.core.doctype.prepared_report.prepared_report.stop_prepared_report",
		"frappe.core.doctype.user_permission.user_permission.clear_user_permissions",
		"frappe.custom.doctype.custom_field.custom_field.rename_fieldname",
		"frappe.desk.doctype.event.event.update_attending_status",
		"frappe.desk.form.assign_to.close",
		"frappe.email.relink",  # frappe/email/__init__.py
		"frappe.email.inbox.create_email_flag_queue",
		"frappe.flow.api.api.set_general_access",
		"frappe.flow.api.api.submit_feedback",
		"frappe.integrations.doctype.google_calendar.google_calendar.authorize_access",
		"frappe.integrations.doctype.google_calendar.google_calendar.google_callback",
		"frappe.printing.doctype.print_format.print_format.discard_draft",
		"frappe.printing.doctype.print_format.print_format.restore_version",
		"frappe.printing.doctype.print_format.print_format.save_draft",
		"frappe.printing.doctype.print_settings.print_settings.follow_print_settings_pdf_generator",
		"frappe.templates.includes.comments.comments.add_comment",
		"frappe.website.doctype.help_article.help_article.add_feedback",
		"frappe.website.doctype.web_form.web_form.accept",
		"frappe.website.doctype.web_form.web_form.delete",
		"healthcare.controllers.service_request_controller.set_request_status",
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
		"healthcare.healthcare.doctype.sample_collection.collection_consumables.issue_collection_consumables",
		"healthcare.healthcare.doctype.service_request.service_request.make_observation",
		"healthcare.healthcare.doctype.therapy_type.therapy_type.change_item_code_from_therapy",
		"healthcare.healthcare.doctype.treatment_counselling.treatment_counselling.create_ip_from_treatment_counselling",
		"healthcare.healthcare.utils.get_drugs_to_invoice",
	}
)
# Whitelisted document methods (run_doc_method, v1 run_method, v2 document/.../method/...) that
# write the same way, as "DocType.method".
WRITE_DOC_METHODS = frozenset(
	{
		"Attachment Queue.link_to_document",
		"BOM Creator.enqueue_create_boms",
		"Bank Clearance.update_clearance_date",
		"Batch.recalculate_batch_qty",
		"Bisect Accounting Statements.build_tree",
		"Clinical Procedure.complete_procedure",
		"Clinical Procedure.start_procedure",
		"Customize Form.reset_layout",
		"Document Naming Settings.update_amendment_rule",
		"Emergency Record.create_insurance_coverage",
		"Emergency Record.create_sales_invoice",
		"Emergency Record.merge_patient",
		"Flow Knowledge Source.resync",
		"Import Supplier Invoice.process_file_data",
		"Inpatient Record.create_insurance_coverage",
		"Job Card.pause_job",
		"Job Card.resume_job",
		"Module Onboarding.reset_progress",
		"POS Invoice.update_payments",
		"Personal Data Deletion Request.put_on_hold",
		"Production Plan.set_status",
		"Purchase Invoice.block_invoice",
		"Purchase Invoice.change_release_date",
		"Purchase Invoice.unblock_invoice",
		"Purchase Order.update_dropship_received_qty",
		"Quotation.declare_enquiry_lost",
		"Report.set_print_defaults",  # Frappe v16.63: db_set after a write permission check
		"Report.toggle_disable",
		"Repost Accounting Ledger.start_repost",
		"Repost Item Valuation.restart_reposting",
		"Stock Closing Entry.enqueue_job",
		"Stock Reposting Settings.convert_to_item_wh_reposting",
		"Studio App.disable_app_export",
		"Studio App.enable_app_export",
	}
)
# Whitelisted methods that call another whitelisted method named in one of their arguments: the
# request needs what that method needs.
DISPATCHER_ARGS = {
	"frappe.model.mapper.make_mapped_doc": "method",
	"frappe.model.mapper.map_docs": "method",
	"frappe.desk.treeview.get_all_nodes": "tree_method",
	"frappe.desk.search.search_widget": "query",
	"frappe.desk.search.search_link": "query",
}
# Frappe Flow's tools call any whitelisted method the model picks, after the request checks.
# tenancy.check_request closes Flow to clinic members in every status; this is defence in depth.
DISPATCHER_PREFIXES = ("frappe.flow.",)
# Flagged by the scan but reviewed: they change only the acting user's own state, not clinic data.
REVIEWED_NOT_CLINIC_WRITES = frozenset(
	{
		"frappe.apps.set_app_as_default",  # the user's own default app
		"frappe.core.doctype.user.user.set_first_password",  # the user's own first password
		"frappe.core.doctype.user.user.switch_theme",  # the user's own theme
		"frappe.core.doctype.user.user.update_password",  # the user's own password (spec gap 4)
		"frappe.desk.desktop.update_onboarding_step",  # Desk onboarding progress
		"frappe.desk.doctype.dashboard_settings.dashboard_settings.save_chart_config",  # the user's own chart layout
		"frappe.desk.doctype.form_tour.form_tour.reset_tour",  # the user's own form tour progress
		"frappe.desk.doctype.form_tour.form_tour.update_user_status",  # the user's own form tour progress
		"frappe.desk.doctype.notification_log.notification_log.mark_all_as_read",  # the user's own notifications
		"frappe.desk.doctype.notification_log.notification_log.mark_as_read",  # the user's own notifications
		"frappe.desk.doctype.notification_settings.notification_settings.set_seen_value",  # the user's own notification settings
		"frappe.onboarding.update_user_onboarding_status",  # the user's own onboarding status
		"frappe.utils.change_log.update_last_known_versions",  # the user's own 'what's new' marker
	}
)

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


def _write_clinic(doc, user: str | None = None) -> str | None:
	"""The clinic whose capabilities govern this write, or None (unrestricted)."""
	kind, clinic = tenancy.access(user)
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


PREPARED_REPORT_JOB = "frappe.core.doctype.prepared_report.prepared_report.generate_report"


def _prepared_report_job_write(doc, ptype: str) -> bool:
	"""What Frappe's prepared-report job writes while it runs as the member who queued it: the
	Prepared Report's status, the result File attached to it, and the "Attachment" comment Frappe
	adds for that File. `frappe.local.job` is set by the worker
	(frappe.utils.background_jobs.execute_job) and can't come from a request."""
	job = getattr(frappe.local, "job", None)
	if ptype not in ("create", "write") or not job or job.get("method") != PREPARED_REPORT_JOB:
		return False
	if doc.doctype == "Prepared Report":
		return True
	if doc.doctype == "File":
		return doc.get("attached_to_doctype") == "Prepared Report"
	return (
		doc.doctype == "Comment"
		and ptype == "create"
		and doc.get("comment_type") == "Attachment"
		and doc.get("reference_doctype") == "Prepared Report"
	)


def required_capability(doc, ptype: str) -> str | None:
	"""The one capability a write of `doc` needs (contracts/suspension.md); None if exempt."""
	if _prepared_report_job_write(doc, ptype):
		return None  # reading a report is allowed while Suspended; its background run must finish
	if ptype == "create" and doc.doctype in READ_SIDE_EFFECTS:
		return None  # inserting the row a read leaves behind; changing or deleting one isn't
	if ptype == "write" and _own_contact(doc):
		return None  # the profile sync updates it; deleting it isn't covered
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
	clinic = _write_clinic(doc)
	if clinic:
		capability = required_capability(doc, ptype)
		if capability and not lifecycle.can(clinic, capability):
			raise ClinicLifecycleError(_refusal_message(clinic, capability))
	doc.flags.clinic_lifecycle_checked = True  # only once it has passed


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
	if doctype == STATEMENTS:
		if conditions := statements_job_conditions():
			return conditions
	clinic = _member_clinic(user)
	if not clinic or not doctype or lifecycle.can(clinic, "read"):
		return ""
	return "1=0" if scope_of(doctype) in (DIRECT, VIA_PARENT) else ""


# has_permission ptypes that change a record, and the write they amount to (required_capability)
WRITE_PTYPE_ACTIONS = {
	"create": "create",
	"amend": "create",
	"import": "create",
	"write": "write",
	"submit": "submit",
	"cancel": "cancel",
	"delete": "delete",
}


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""Deny what the clinic's status doesn't allow. Writes are denied here as well as in the
	document hooks: every upstream method that checks permission before writing (including the
	ones that then write with db.set_value, and dispatchers that call them) is covered, whatever
	route reached it. The document hooks still catch writes made with ignore_permissions, with a
	message that names the suspension."""
	if ptype in WRITE_PTYPE_ACTIONS:
		clinic = _write_clinic(doc, user)
		if not clinic:
			return True
		capability = required_capability(doc, WRITE_PTYPE_ACTIONS[ptype])
		return not capability or lifecycle.can(clinic, capability)
	if ptype not in READ_PTYPES:
		return True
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


def request_needs(
	path: str, cmd: str | None = None, args: dict | None = None, http_method: str = "GET"
) -> tuple[str, ...]:
	"""Capabilities a request to `path` needs (the order is the order they are checked in)."""
	if cmd:  # frappe.app dispatches on form_dict.cmd before looking at the path, so cmd wins
		args = {**(args or {}), "cmd": cmd}
	method, doc_method = dispatch.requested_method(path, args, http_method)
	page = "/" + path.strip("/")
	if method == dispatch.UNRESOLVED:  # an API route the resolver doesn't know may run anything
		return ("sign_in", "read", "write", "export")
	if doc_method in WRITE_DOC_METHODS:
		return ("sign_in", "read", "write")
	if method:
		needs = _method_needs(method)
		target = (args or {}).get(DISPATCHER_ARGS.get(method) or "")
		if isinstance(target, str) and target:
			needs = _merge(needs, ("sign_in", "read"), _method_needs(target))
		return needs
	if page in REACHABLE_PAGES_WITHOUT_READ:
		return ("sign_in",)
	if page in EXPORT_PAGES:
		return ("sign_in", "read", "export")
	return ("sign_in", "read")


def _method_needs(method: str) -> tuple[str, ...]:
	if method in REACHABLE_WITHOUT_READ:
		return ("sign_in",)
	if method in export_methods():
		return ("sign_in", "export")
	if method in EXPORT_METHODS:
		return ("sign_in", "read", "export")
	if method in WRITES_WITHOUT_HOOKS or method.startswith(DISPATCHER_PREFIXES):
		return ("sign_in", "read", "write")
	return ("sign_in", "read")


def _merge(*needs: tuple[str, ...]) -> tuple[str, ...]:
	merged = {c for n in needs for c in n}
	return tuple(c for c in ("sign_in", "read", "write", "export") if c in merged)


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
	needs = request_needs(request.path, form_dict.get("cmd"), form_dict, request.method)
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


# --- recurring jobs (wave 2 isolation review M2; specs/030-suspension-recurring) -------------------
# Frappe's Auto Repeat and ERPNext's Subscription create documents from the scheduler, which runs as
# Administrator (access class `all`), so none of the checks above restrict them: an Auto Repeat set
# up while Active kept creating (and submitting, and emailing) Journal Entries, Service Requests and
# Medication Requests after the clinic was Suspended, and a Subscription kept invoicing. A clinic
# that can't `write` gets no new recurring documents and nothing is disabled. An Auto Repeat's
# schedule moves on as if the run had happened; a Subscription resumes where it stopped (see
# specs/030).


def recurring_allowed(company: str | None) -> bool:
	"""lifecycle.can answers True for a non-clinic, comparing as the database does (PR #50 review L2)."""
	return lifecycle.can(company, "write")


class ClinicAutoRepeatMixin:
	"""Auto Repeat (extend_doctype_class). Its clinic is the reference document's, else its own."""

	def create_documents(self):
		from clinic_network.scope import company_of

		company = company_of(self.reference_doctype, self.reference_document) or self.get("company")
		if not recurring_allowed(company):
			return None
		return super().create_documents()


class ClinicSubscriptionMixin:
	"""Subscription (extend_doctype_class): no invoices, period changes or status changes for a
	clinic that can't `write`. Its clinic is the company ERPNext invoices under: its own, else the
	default company (create_invoice; PR #50 post-merge review L2)."""

	@frappe.whitelist()  # as upstream: the form's "Fetch Subscription Updates" (PR #50 review M2)
	def process(self, posting_date: str | datetime.date | None = None) -> bool:  # upstream's hint
		import erpnext

		if not recurring_allowed(self.get("company") or erpnext.get_default_company()):
			return False
		return super().process(posting_date)


# ERPNext's daily send_auto_email lists every Process Statement Of Accounts set to auto-email, as
# Administrator, and emails each customer's statement: one a clinic set up while Active kept
# emailing after suspension (PR #50 review M1). In that job only, a clinic that can't `write` has
# none. Hidden rather than refused: send_auto_email has no try/except, so one refusal would stop
# every later clinic's statements.
STATEMENTS = "Process Statement Of Accounts"
STATEMENTS_JOB = (
	"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_auto_email"
)
# Frappe's scheduler queues every scheduler_events method through this wrapper, so the worker sets
# frappe.local.job.method to the wrapper's name; the method it runs is the Scheduled Job Type's
# (frappe ScheduledJobType.enqueue / run_scheduled_job; PR #50 post-merge review H1).
SCHEDULED_JOB = "frappe.core.doctype.scheduled_job_type.scheduled_job_type.run_scheduled_job"


def job_method() -> str | None:
	"""The method the current background job runs; for a scheduled job, its Scheduled Job Type's.
	`frappe.local.job` is set by the worker (execute_job) and can't come from a request."""
	job = getattr(frappe.local, "job", None)
	if not job:
		return None
	if job.get("method") != SCHEDULED_JOB:
		return job.get("method")
	scheduled = (job.get("kwargs") or {}).get("scheduled_job_type")
	return frappe.db.get_value("Scheduled Job Type", scheduled, "method") if scheduled else None


def statements_job_conditions() -> str:
	if job_method() != STATEMENTS_JOB:
		return ""
	blocked = sorted(c for c in tenancy.clinic_companies() if not recurring_allowed(c))
	if not blocked:
		return ""
	names = ", ".join(frappe.db.escape(c) for c in blocked)
	return f"`tab{STATEMENTS}`.`company` not in ({names})"
