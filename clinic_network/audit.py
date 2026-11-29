"""Read audit and tamper evidence (spec 7; research R10).

`enqueue` queues Clinic Audit Log rows so the user's request doesn't wait. `seal_all` (daily)
chains each clinic's new rows: chain_hash = sha256(previous chain hash + row digest), and records
the chain head and row count in a Clinic Audit Seal. `verify_chain` recomputes the chain and
compares it with the latest seal, so an edited, inserted or removed row is reported.
"""

import hashlib
import hmac
import json
import os

import frappe
from frappe import _
from frappe.utils import now_datetime, today
from frappe.utils.synchronization import filelock

from clinic_network import crypto

ACTIONS = ("read", "print", "export", "api_read", "cross_clinic", "staff")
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


def log_cross_clinic(reason: str, function: str) -> None:
	"""Queue the Cross Clinic Access Log row: written outside the caller's transaction, so it survives
	if the cross-clinic block fails and rolls back (FR-021)."""
	frappe.enqueue(
		"clinic_network.audit.write_cross_clinic_log",
		queue="short",
		user=frappe.session.user,
		reason=reason,
		function=function,
		now=bool(frappe.flags.in_test),
	)


def write_cross_clinic_log(user: str, reason: str, function: str) -> None:
	row = frappe.get_doc(
		{"doctype": "Cross Clinic Access Log", "user": user, "reason": reason, "function": function}
	)
	row.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic


# --- append-only controllers -----------------------------------------------------------------------


def refuse_change(doc, method=None):
	if not doc.is_new():
		frappe.throw(_("{0} entries can't be changed.").format(_(doc.doctype)), frappe.PermissionError)


def refuse_delete(doc, method=None):
	frappe.throw(_("{0} entries can't be deleted.").format(_(doc.doctype)), frappe.PermissionError)


# --- hash chain ------------------------------------------------------------------------------------
#
# Rows are chained with HMAC-SHA256 under a key derived from the master key, which is never in the
# database: someone who can write the database can't recompute the chain after an edit. Each seal
# is chained to the previous one, and its head is also appended to an anchor file outside the
# database, so removing the latest seal together with its rows is detected too.


def _chain_key() -> bytes:
	return crypto.derived_key("audit-chain:v1")


def row_digest(row) -> str:
	payload = json.dumps({f: str(row.get(f) or "") for f in DIGEST_FIELDS}, sort_keys=True)
	return hashlib.sha256(payload.encode()).hexdigest()


def chain(previous: str, digest: str, key: bytes | None = None) -> str:
	return hmac.new(key or _chain_key(), f"{previous}:{digest}".encode(), hashlib.sha256).hexdigest()


def seal_digest(company: str, previous_seal_hash: str, head_hash: str, row_count: int, key=None) -> str:
	return chain(previous_seal_hash, f"{company}:{head_hash}:{row_count}", key)


def anchor_path() -> str:
	return frappe.conf.get("clinic_audit_anchor_path") or frappe.get_site_path(
		"logs", "clinic_audit_anchor.jsonl"
	)


def _write_anchor(company: str, row_count: int, seal_hash: str) -> None:
	path = anchor_path()
	os.makedirs(os.path.dirname(path), exist_ok=True)
	# The path comes from site config (set by the operator), never from a request.
	with open(path, "a") as f:  # nosemgrep: frappe-security-file-traversal
		f.write(json.dumps({"company": company, "row_count": row_count, "seal_hash": seal_hash}) + "\n")


def latest_anchor(company: str) -> dict | None:
	try:
		with open(anchor_path()) as f:  # nosemgrep: frappe-security-file-traversal
			entries = [json.loads(line) for line in f if line.strip()]
	except FileNotFoundError:
		return None
	mine = [e for e in entries if e.get("company") == company]
	return max(mine, key=lambda e: e["row_count"]) if mine else None


def _seals(company: str) -> list:
	return frappe.get_all(
		"Clinic Audit Seal",
		filters={"company": company},
		fields=["name", "head_hash", "row_count", "last_log", "previous_seal_hash", "seal_hash"],
		order_by="row_count asc",
	)


def seal_company(company: str) -> int:
	"""Seal the clinic's unsealed rows; returns how many were sealed."""
	with filelock(f"clinic_audit_seal_{frappe.scrub(company)}"):
		return _seal_company(company)


def _seal_company(company: str) -> int:
	key = _chain_key()
	seals = _seals(company)
	seal = seals[-1] if seals else None
	previous, count = (seal.head_hash, seal.row_count) if seal else ("", 0)
	rows = frappe.get_all(
		"Clinic Audit Log",
		filters={"company": company, "chain_index": 0},
		fields=["*"],
		order_by="creation asc, name asc",
	)
	if not rows:
		return 0
	for row in rows:
		count += 1
		previous = chain(previous, row_digest(row), key)
		frappe.db.set_value(
			"Clinic Audit Log",
			row.name,
			{"chain_hash": previous, "chain_index": count, "sealed_on": today()},
			update_modified=False,
		)
	previous_seal_hash = seal.seal_hash if seal else ""
	seal_hash = seal_digest(company, previous_seal_hash, previous, count, key)
	seal_doc = frappe.get_doc(
		{
			"doctype": "Clinic Audit Seal",
			"company": company,
			"seal_date": today(),
			"head_hash": previous,
			"row_count": count,
			"last_log": rows[-1].name,
			"previous_seal_hash": previous_seal_hash,
			"seal_hash": seal_hash,
		}
	)
	# Sealing is a system job; no user holds create rights on seals.
	seal_doc.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
	# Anchor only what is committed: a rolled-back seal must not look like a removed one.
	frappe.db.after_commit.add(lambda: _write_anchor(company, count, seal_hash))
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
	"""Problems found in the clinic's sealed chain, seals and anchor; empty when intact."""
	key = _chain_key()
	problems = []

	seals, previous_seal_hash = _seals(company), ""
	for seal in seals:
		if seal.previous_seal_hash != previous_seal_hash or seal.seal_hash != seal_digest(
			company, previous_seal_hash, seal.head_hash, seal.row_count, key
		):
			problems.append(f"seal {seal.name}: doesn't chain to the previous seal")
			break
		previous_seal_hash = seal.seal_hash
	heads = {s.row_count: s.head_hash for s in seals}

	rows = frappe.get_all(
		"Clinic Audit Log",
		filters={"company": company, "chain_index": [">", 0]},
		fields=["*"],
		order_by="chain_index asc",
	)
	previous = ""
	for expected_index, row in enumerate(rows, start=1):
		if row.chain_index != expected_index:
			problems.append(f"row {row.name}: chain index {row.chain_index}, expected {expected_index}")
			break
		previous = chain(previous, row_digest(row), key)
		if row.chain_hash != previous:
			problems.append(f"row {row.name}: hash mismatch")
			break
		if expected_index in heads and heads[expected_index] != previous:
			problems.append(f"seal at row {expected_index}: head differs from the chain")
			break

	if seals and not problems and len(rows) != seals[-1].row_count:
		problems.append(f"{len(rows)} sealed rows, latest seal records {seals[-1].row_count}")
	anchor = latest_anchor(company)
	if seals and not anchor and not problems:
		problems.append(f"no anchor at {anchor_path()} for {len(seals)} seals: can't rule out removed seals")
	if anchor and not problems:
		latest = seals[-1] if seals else None
		if not latest or latest.row_count < anchor["row_count"]:
			problems.append(f"seals end before the anchored row {anchor['row_count']}: rows or seals removed")
		elif heads.get(anchor["row_count"]) is None or not any(
			s.seal_hash == anchor["seal_hash"] for s in seals
		):
			problems.append("the anchored seal is missing or altered")
	return problems
