"""Read audit and tamper evidence (spec 7; research R10).

`enqueue` queues Clinic Audit Log rows so the user's request doesn't wait. `seal_all` (daily)
chains each clinic's new rows: chain_hash = sha256(previous chain hash + row digest), and records
the chain head and row count in a Clinic Audit Seal. `verify_chain` recomputes the chain and
compares it with the latest seal, so an edited, inserted or removed row is reported.
"""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import now_datetime, today

ACTIONS = ("read", "print", "export", "api_read", "cross_clinic")
DIGEST_FIELDS = (
	"name",
	"company",
	"user",
	"ip",
	"action",
	"reference_doctype",
	"reference_name",
	"patient",
	"reason",
	"timestamp",
)


def _entry(doc, action: str, reason: str | None) -> dict:
	if action not in ACTIONS:
		raise ValueError(f"Unknown audit action {action!r}")
	patient = doc.name if doc.doctype == "Patient" else doc.get("patient")
	return {
		"company": doc.get("company"),
		"user": frappe.session.user,
		"ip": getattr(frappe.local, "request_ip", None),
		"action": action,
		"reference_doctype": doc.doctype,
		"reference_name": doc.name,
		"patient": patient,
		"reason": reason,
		"timestamp": now_datetime(),
	}


def enqueue(doc, action: str, reason: str | None = None) -> None:
	entry = _entry(doc, action, reason)
	if not entry["company"]:
		return  # not clinic data
	try:
		frappe.enqueue(
			"clinic_network.audit.write_entries",
			queue="short",
			entries=[entry],
			now=bool(frappe.flags.in_test),
		)
	except Exception:
		# The read must not fail because the queue is down; the failure is logged for alerting.
		frappe.log_error(title="Clinic audit queue failure", reference_doctype=doc.doctype)


def write_entries(entries: list[dict]) -> None:
	for entry in entries:
		# The audit trail is written by the system, not the reading user.
		row = frappe.get_doc({"doctype": "Clinic Audit Log", **entry})
		row.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


# --- append-only controllers -----------------------------------------------------------------------


def refuse_change(doc, method=None):
	if not doc.is_new():
		frappe.throw(_("{0} entries can't be changed.").format(_(doc.doctype)), frappe.PermissionError)


def refuse_delete(doc, method=None):
	frappe.throw(_("{0} entries can't be deleted.").format(_(doc.doctype)), frappe.PermissionError)


# --- hash chain ------------------------------------------------------------------------------------


def row_digest(row) -> str:
	payload = json.dumps({f: str(row.get(f) or "") for f in DIGEST_FIELDS}, sort_keys=True)
	return hashlib.sha256(payload.encode()).hexdigest()


def chain(previous: str, digest: str) -> str:
	return hashlib.sha256(f"{previous}:{digest}".encode()).hexdigest()


def _latest_seal(company: str):
	seals = frappe.get_all(
		"Clinic Audit Seal",
		filters={"company": company},
		fields=["head_hash", "row_count", "last_log"],
		order_by="row_count desc",
		limit=1,
	)
	return seals[0] if seals else None


def seal_company(company: str) -> int:
	"""Seal the clinic's unsealed rows; returns how many were sealed."""
	seal = _latest_seal(company)
	previous, count, last = (seal.head_hash, seal.row_count, seal.last_log) if seal else ("", 0, None)
	rows = frappe.get_all(
		"Clinic Audit Log",
		filters={"company": company, "chain_index": 0},
		fields=["*"],
		order_by="creation asc, name asc",
	)
	for row in rows:
		count += 1
		previous = chain(previous, row_digest(row))
		frappe.db.set_value(
			"Clinic Audit Log",
			row.name,
			{"chain_hash": previous, "chain_index": count, "sealed_on": today()},
			update_modified=False,
		)
		last = row.name
	if rows:
		seal_doc = frappe.get_doc(
			{
				"doctype": "Clinic Audit Seal",
				"company": company,
				"seal_date": today(),
				"head_hash": previous,
				"row_count": count,
				"last_log": last,
			}
		)
		# Sealing is a system job; no user holds create rights on seals.
		seal_doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	return len(rows)


def seal_all() -> None:
	"""Daily: seal every clinic's new rows, then verify each chain."""
	companies = frappe.get_all("Clinic Audit Log", filters={"chain_index": 0}, pluck="company", distinct=True)
	for company in companies:
		seal_company(company)
	for company in frappe.get_all("Clinic Audit Seal", pluck="company", distinct=True):
		if problems := verify_chain(company):
			frappe.log_error(title=f"Clinic audit chain broken: {company}", message="\n".join(problems))


def verify_chain(company: str) -> list[str]:
	"""Problems found in the clinic's sealed chain; empty when intact."""
	seal = _latest_seal(company)
	rows = frappe.get_all(
		"Clinic Audit Log",
		filters={"company": company, "chain_index": [">", 0]},
		fields=["*"],
		order_by="chain_index asc",
	)
	problems, previous = [], ""
	for expected_index, row in enumerate(rows, start=1):
		if row.chain_index != expected_index:
			problems.append(f"row {row.name}: chain index {row.chain_index}, expected {expected_index}")
			break
		previous = chain(previous, row_digest(row))
		if row.chain_hash != previous:
			problems.append(f"row {row.name}: hash mismatch")
			break
	if seal and not problems:
		if len(rows) != seal.row_count:
			problems.append(f"{len(rows)} sealed rows, seal records {seal.row_count}")
		elif previous != seal.head_hash:
			problems.append("chain head differs from the latest seal")
	return problems
