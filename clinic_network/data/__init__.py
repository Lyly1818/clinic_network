"""Per-clinic data tools: export, patient export, purge notices and purge (spec 3.5, 3.6, 7, 11).

Contract: specs/006-export-purge/contracts/export-purge.md. What a clinic's data is comes from
the scope registry at run time, so a DocType a clinical app declares later is covered with no
change here. The lifecycle decides when (purge_allowed, mark_purged, Purge notice events); this
package only reacts.
"""

import hashlib
import traceback

import frappe

from clinic_network import lifecycle, scope, transaction

BATCH = 500


def clinic_doctypes() -> list[str]:
	"""Every installed DocType whose records each belong to one clinic: scope `direct` with a
	`company` field (spec 3.3). Sorted, so exports and purges are reproducible."""
	names = frappe.get_all("DocType", filters={"istable": 0, "issingle": 0, "is_virtual": 0}, pluck="name")
	return sorted(
		dt
		for dt in names
		if scope.scope_of(dt) == scope.DIRECT and scope.has_company_field(dt) and frappe.db.table_exists(dt)
	)


def child_tables(doctype: str) -> list[tuple[str, str]]:
	"""(table fieldname, child DocType) of a DocType's `via_parent` rows."""
	return [(df.fieldname, df.options) for df in frappe.get_meta(doctype).get_table_fields()]


def rows(doctype: str, filters: dict, limit: int | None = None, after: str | None = None) -> list[dict]:
	"""Rows with every column, by name. Query builder, not get_all: get_all masks fields for the
	session user (the job may run as a clinic member), and no user permission applies here."""
	if after is not None:
		filters = {**filters, "name": [">", after]}
	return frappe.qb.get_query(doctype, fields=["*"], filters=filters, order_by="name asc", limit=limit).run(
		as_dict=True
	)


def batches(doctype: str, filters: dict, size: int | None = None):
	"""The rows matching `filters`, BATCH at a time, in name order."""
	after = None
	while chunk := rows(doctype, filters, limit=size or BATCH, after=after):
		yield chunk
		after = chunk[-1]["name"]


def child_rows(parent_doctype: str, fieldname: str, child: str, names: list[str]) -> list[dict]:
	if not names:
		return []
	return frappe.qb.get_query(
		child,
		fields=["*"],
		filters={"parenttype": parent_doctype, "parentfield": fieldname, "parent": ["in", names]},
		order_by="parent asc, idx asc",
	).run(as_dict=True)


def log_failure(title: str, error: BaseException, reference_doctype: str, reference_name: str | None):
	"""Error Log with the error class and the stack only: the message, and upstream's traceback
	with context, can quote record values, and the Error Log outlives the purge."""
	stack = "".join(traceback.format_tb(error.__traceback__))
	frappe.log_error(
		title=title,
		message=f"{type(error).__name__}\n{stack}",
		reference_doctype=reference_doctype,
		reference_name=reference_name,
	)


def company_folder(company: str) -> str:
	"""A clinic's folder name: a hash, so no Company name reaches a path."""
	return hashlib.sha256(company.encode()).hexdigest()[:16]


# --- reacting to the lifecycle (doc_events on Clinic Lifecycle Event) -----------------------------


def on_lifecycle_event(event, method=None):
	"""Runs inside the transition's transaction: quick, idempotent, no commit (lifecycle contract)."""
	if event.event == lifecycle.PURGE_NOTICE:
		frappe.enqueue(
			"clinic_network.data.notices.send_purge_notice",
			queue="short",
			event=event.name,
			enqueue_after_commit=True,
		)
	elif event.event == lifecycle.TRANSITION and event.to_status == lifecycle.CANCELLED:
		from clinic_network.data import export

		export.queue_cancellation_export(event.company)


def daily():
	"""Scheduler: expire old exports, retry lost ones, then start the purges that are due. Each
	step on its own, so a failure in one doesn't stop the others."""
	from clinic_network.data import export, purge

	for step in (export.expire_exports, export.check_exports, export.sweep_folders, purge.daily):
		try:
			with transaction.atomic("clinic_data_daily"):  # also drops what the step queued
				step()
		except transaction.TransactionLost as lost:
			if not lost.rolled_back:
				raise
			log_failure(f"Clinic data daily step failed: {step.__name__}", lost, "Scheduled Job Type", None)
		except Exception as error:
			log_failure(f"Clinic data daily step failed: {step.__name__}", error, "Scheduled Job Type", None)
