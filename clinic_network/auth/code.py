"""A8: a clinic's portal clients sign in with a 6-digit code (specs/050-code-sign-in; change spec
Change 7).

- `request_code(identifier)` (Guest, POST): the client's email address or mobile number. When it names
  exactly one portal client of the clinic of the request's address, a new code goes to their login's
  email (messaging contract §8 decision 1: email only at launch). The answer is the same whoever it
  names, and the work runs after the response is sent, so neither tells whether the client exists.
- `verify_code(identifier, code, shared_device=0)` (Guest, POST): the right code, within 10 minutes and
  before 3 wrong ones, on the same clinic's address, signs the client in. A shared device gets a
  session-only cookie and is signed out after 15 minutes without a request.

Who: an enabled Website User whose only clinic is the request's (a Patient of that clinic links it,
`Patient.user_id`), with no clinic membership as staff and no platform role. Staff never sign in this
way. Frappe's own sign-in checks (`on_login`: tenancy.check_login, and any clinical app's) run as for
a password.

No code is readable anywhere (spec 7): it exists in clear only in this request and in the email, whose
queue row is redacted once sent (or closed and redacted when it fails); the Clinic Message Log keeps
no value; Clinic Auth Code keeps keyed hashes (HMAC-SHA256, key derived from the clinic master key and
never stored) of the identifier and of the code; the code and identifier are dropped from the request's
form data before anything could log it; nothing is cached or queued as a job. A code isn't made at all
while an email would wait in the queue or be copied (sending suspended or muted, an Always BCC, an
automation on Email Queue).

Limits (review of #050, M1, M2): per client, whatever identifier they typed, one live code, at most 5
codes an hour and 10 a day; per client and asking address, at most 2 codes an hour and 3 a day, so
one address can't spend a client's budget; 3 wrong codes lock a code. Per address, 20 requests and 30
checks an hour. A code signs in only the client it was sent to (L2).
"""

import hashlib
import hmac
import secrets
from functools import partial, wraps

import frappe
from frappe import _
from frappe.database.utils import commit_after_response
from frappe.email.doctype.email_queue.email_queue import REDACTED_MESSAGE
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, get_datetime, now_datetime, time_diff_in_seconds

from clinic_network import api, crypto, lifecycle, messaging, tenancy

DOCTYPE = "Clinic Auth Code"
TEMPLATE = "sign_in_code"
CODE_DIGITS = 6
CODE_MINUTES = 10
WRONG_CODES = 3
CODES_PER_HOUR = 5  # per client and clinic
CODES_PER_DAY = 10  # per client and clinic
CODES_PER_ADDRESS = 2  # per hour, per client and asking address
CODES_PER_ADDRESS_DAY = 3  # per client and asking address
REQUESTS_PER_IP = 20  # per hour, request_code
VERIFIES_PER_IP = 30  # per hour, verify_code
SHARED_IDLE_MINUTES = 15
KEEP_HOURS = 24  # codes are counted for a day, then deleted
SHARED_FLAG = "clinic_shared_device"
ACTIVE, USED, LOCKED, REPLACED, EXPIRED = "Active", "Used", "Locked", "Replaced", "Expired"
# The kinds of automation that would get an Email Queue row, message included (as for reset links).
EMAIL_QUEUE_AUTOMATIONS = {
	"Webhook": {"webhook_doctype": "Email Queue", "enabled": 1},
	"Notification": {"document_type": "Email Queue", "enabled": 1},
	"Flow Trigger": {"target_doctype": "Email Queue", "enabled": 1},
	"Server Script": {"reference_doctype": "Email Queue", "disabled": 0},
}
SECRET_FIELDS = ("identifier", "code")
SEND_LOCK_SECONDS = 60  # held through the send; a lock older than this lapses


# --- endpoints -------------------------------------------------------------------------------------


def _without_secrets(fn):
	"""Drops the identifier and the code from the request's form data before anything else runs
	(review L3: the rate limiter, which can fail with an Error Log, runs before the method). Frappe
	has already passed them to the method as arguments, and records the form data with any Error Log
	made during the request."""

	@wraps(fn)
	def wrapper(*args, **kwargs):
		for key in SECRET_FIELDS:
			frappe.form_dict.pop(key, None)
		return fn(*args, **kwargs)

	return wrapper


# Reviewed guest endpoints (specs/050): same answer for anyone, rate-limited by address.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
@_without_secrets
@rate_limit(limit=REQUESTS_PER_IP, seconds=60 * 60)
def request_code(identifier: str | None = None) -> dict:
	clinic, address = tenancy.request_clinic(), frappe.local.request_ip
	commit_after_response(partial(send_code, clinic, identifier, address))
	return {"status": "sent"}


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
@_without_secrets
@rate_limit(limit=VERIFIES_PER_IP, seconds=60 * 60)
def verify_code(identifier: str | None = None, code: str | None = None, shared_device: int = 0) -> dict:
	user = check_code(tenancy.request_clinic(), identifier, code)
	# The attempt is on record whatever follows: the refusal below rolls the request back.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	if not user:
		frappe.throw(_("That code didn't work. Check it, or ask for a new one."), frappe.AuthenticationError)
	frappe.local.login_manager.login_as(user)
	if frappe.utils.cint(shared_device):
		_share_session()
	return {"status": "signed_in"}


# --- sending ---------------------------------------------------------------------------------------


def send_code(clinic: str | None, identifier: str | None, address: str | None = None) -> None:
	"""A new code for the one portal client of `clinic` that `identifier` names, by email; nothing
	otherwise. `address` is the asking address (`request_code` always gives it; without one, every
	such call shares one address's limits). Never raises for who it is."""
	if not clinic or not lifecycle.can(clinic, "sign_in"):
		return
	if reason := email_unsafe():
		# Checked before anyone is looked up: the log says nothing of who asked.
		frappe.log_error(title="Code sign-in: no code sent", message=reason)
		return
	normalised = _normalise(identifier, clinic)
	if not normalised:
		return
	client = _client(clinic, normalised)
	if not client:
		return
	user_hash = _hash("user", f"{clinic}\n{client}")
	address_hash = _hash("address", f"{clinic}\n{address or ''}")
	# One request at a time per client (review L5): the limits are counted, and the new code is
	# committed (by send_account), before the next request counts. Nothing commits here: Frappe runs
	# this after the response inside a savepoint it rolls back on failure (review N2). The lock's name
	# holds only the keyed hash.
	with frappe.cache.lock(
		frappe.cache.make_key(f"code-sign-in:{user_hash}"),
		timeout=SEND_LOCK_SECONDS,
		blocking_timeout=SEND_LOCK_SECONDS,
	):
		today = _codes_today(clinic, user_hash, address_hash)
		if today is None:
			return
		code = _new_code()
		salt = secrets.token_hex(16)
		with api.cross_clinic("code sign-in: new code"):
			_close_active(clinic, user_hash, REPLACED)
			frappe.get_doc(
				{
					"doctype": DOCTYPE,
					"company": clinic,
					"identifier_hash": _hash("identifier", f"{clinic}\n{normalised}"),
					"user_hash": user_hash,
					"address_hash": address_hash,
					"salt": salt,
					"code_hash": _hash("code", f"{salt}\n{code}"),
					"expires_at": add_to_date(now_datetime(), minutes=CODE_MINUTES),
					"status": ACTIVE,
				}
			).insert(ignore_permissions=True)
		if today + 1 == CODES_PER_DAY:
			# Once, when the day's last code goes: a person may see an attack. Names nobody.
			frappe.log_error(
				title="Code sign-in: a client reached the day's code limit",
				message=f"A portal client of {clinic} was sent {CODES_PER_DAY} sign-in codes in 24 hours. "
				"No more are sent to them until the oldest is a day old.",
			)
		messaging.send_account(clinic, ("User", client), TEMPLATE, {"code": code})


def _new_code() -> str:
	return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def email_unsafe() -> str | None:
	"""Why a code email would wait readable in the queue or be copied elsewhere, or None."""
	if frappe.are_emails_muted():
		return "Email is muted on this site."
	if frappe.utils.cint(frappe.db.get_default("suspend_email_queue")):
		return "Email Queue sending is suspended."
	if frappe.db.exists("Email Account", {"enable_outgoing": 1, "always_bcc": ["is", "set"]}):
		return "An outgoing Email Account copies every email to its Always BCC address."
	if frappe.db.exists(
		"Email Account",
		{"enable_outgoing": 1, "append_emails_to_sent_folder": 1, "enable_incoming": 1, "use_imap": 1},
	):
		return "An outgoing Email Account copies every email to its mailbox's Sent folder."
	if frappe.get_hooks("override_email_send"):
		return "An installed app sends emails itself (override_email_send)."
	for doctype, filters in EMAIL_QUEUE_AUTOMATIONS.items():
		if frappe.db.table_exists(doctype) and frappe.db.exists(doctype, filters):
			return f"An enabled {doctype} runs on Email Queue."
	return None


# --- checking --------------------------------------------------------------------------------------


def check_code(clinic: str | None, identifier: str | None, code: str | None) -> str | None:
	"""The client `code` signs in on `clinic`'s address, or None. Counts a wrong code."""
	normalised = clinic and _normalise(identifier, clinic)
	if not normalised:
		return None
	hashed = _hash("identifier", f"{clinic}\n{normalised}")
	rows = frappe.get_all(
		DOCTYPE,
		filters={"company": clinic, "identifier_hash": hashed, "status": ACTIVE},
		order_by="creation desc",
		limit=1,
		pluck="name",
	)
	if not rows:
		return None
	with api.cross_clinic("code sign-in: check"):
		row = frappe.get_doc(DOCTYPE, rows[0], for_update=True)
		if row.status != ACTIVE:
			return None
		if get_datetime(row.expires_at) <= now_datetime():
			row.db_set("status", EXPIRED)
			return None
		given = "".join(ch for ch in str(code or "") if ch.isdigit())
		if not hmac.compare_digest(_hash("code", f"{row.salt}\n{given}"), row.code_hash or ""):
			wrong = (row.wrong_codes or 0) + 1
			row.db_set({"wrong_codes": wrong, "status": LOCKED if wrong >= WRONG_CODES else ACTIVE})
			return None
		row.db_set("status", USED)
	client = _client(clinic, normalised)
	# Only the client it was sent to (review L2): the identifier may name someone else by now.
	if not client or not hmac.compare_digest(_hash("user", f"{clinic}\n{client}"), row.user_hash or ""):
		return None
	return client


# --- who -------------------------------------------------------------------------------------------


def _normalise(identifier: str | None, clinic: str) -> str | None:
	value = (identifier or "").strip()
	if "@" in value:
		return value.lower()
	return messaging.e164(value, clinic)


def _client(clinic: str, identifier: str) -> str | None:
	"""The one portal client of `clinic` with this email address or mobile number, or None."""
	if "@" in identifier:
		users = set(frappe.get_all("User", filters={"name": identifier}, pluck="name"))
		users |= set(frappe.get_all("User", filters={"email": identifier}, pluck="name"))
		linked = frappe.get_all(
			"Patient", filters={"company": clinic, "user_id": ["in", sorted(users) or [""]]}, pluck="user_id"
		)
	else:
		patients = frappe.get_all(
			"Patient",
			filters={"company": clinic, "user_id": ["is", "set"], "mobile": ["is", "set"]},
			fields=["user_id", "mobile"],
		)
		linked = [p.user_id for p in patients if messaging.e164(p.mobile, clinic) == identifier]
	candidates = set(linked)
	if len(candidates) != 1:
		return None
	user = candidates.pop()
	return user if _portal_client(user, clinic) else None


def _portal_client(user: str, clinic: str) -> bool:
	if user in ("Administrator", "Guest"):
		return False
	row = frappe.db.get_value("User", user, ["enabled", "user_type"], as_dict=True)
	if not row or not row.enabled or row.user_type != "Website User":
		return False
	if frappe.db.exists("User Permission", {"user": user, "allow": "Company"}):
		return False  # staff of some clinic
	if set(frappe.get_roles(user)) & (tenancy.PLATFORM_STAFF_ROLES | tenancy.SUPERUSER_ROLES):
		return False
	return tenancy.user_clinics(user) == {clinic} and tenancy.access(user) == (tenancy.CLINIC, clinic)


# --- records ---------------------------------------------------------------------------------------


def _hash(kind: str, value: str) -> str:
	key = crypto.derived_key(f"code-sign-in:{kind}")
	return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


def _codes_today(clinic: str, user_hash: str, address_hash: str) -> int | None:
	"""The client's codes of the last day, or None when another is over a limit. Per client: 5 an
	hour, 10 a day. Per client and asking address: 2 an hour, 3 a day, so one address can't spend
	the client's budget (review M2). A locking read: under the lock it sees the codes other requests
	committed after this transaction began (REPEATABLE READ; review N1)."""
	now = now_datetime()
	hour_ago = add_to_date(now, hours=-1)
	rows = frappe.db.get_values(
		DOCTYPE,
		{"company": clinic, "user_hash": user_hash, "creation": [">", add_to_date(now, hours=-KEEP_HOURS)]},
		["creation", "address_hash"],
		as_dict=True,
		for_update=True,
	)
	recent = [r for r in rows if get_datetime(r.creation) > hour_ago]
	from_address = [r for r in rows if r.address_hash == address_hash]
	if (
		len(recent) >= CODES_PER_HOUR
		or len(rows) >= CODES_PER_DAY
		or sum(1 for r in from_address if get_datetime(r.creation) > hour_ago) >= CODES_PER_ADDRESS
		or len(from_address) >= CODES_PER_ADDRESS_DAY
	):
		return None
	return len(rows)


def _close_active(clinic: str, user_hash: str, status: str) -> None:
	"""A client has one live code: a new one replaces it, whichever identifier either named."""
	for name in frappe.get_all(
		DOCTYPE, filters={"company": clinic, "user_hash": user_hash, "status": ACTIVE}, pluck="name"
	):
		frappe.db.set_value(DOCTYPE, name, "status", status, update_modified=False)


# --- shared devices --------------------------------------------------------------------------------


def _share_session() -> None:
	"""A session-only cookie, and a 15-minute idle sign-out (`end_idle_shared_session`)."""
	session = frappe.local.session_obj
	session.data.data.update({SHARED_FLAG: 1, "session_expiry": f"00:{SHARED_IDLE_MINUTES:02d}:00"})
	session.update(force=True)
	frappe.local.cookie_manager.set_cookie("sid", session.sid, httponly=True)


def end_idle_shared_session() -> None:
	"""before_request: a shared device's session ends 15 minutes after its last request (Frappe's own
	check covers a session found in the cache; this one also a session read back from the table)."""
	data = getattr(frappe.local, "session", None) and frappe.session.data
	if not data or not data.get(SHARED_FLAG) or frappe.session.user == "Guest":
		return
	last = data.get("last_updated")
	if last and time_diff_in_seconds(now_datetime(), get_datetime(last)) > SHARED_IDLE_MINUTES * 60:
		from frappe.sessions import delete_session

		delete_session(frappe.session.sid, user=frappe.session.user, reason="Session Expired")
		frappe.local.login_manager.clear_cookies()
		frappe.local.login_manager.login_as_guest()
		return
	# Frappe writes a session's last request back at most every 10 minutes; a shared device's every time.
	frappe.local.session_obj._update_in_cache = True
	# Frappe sets the sid cookie again on every request, with System Settings' expiry: a shared
	# device's stays a session cookie (review H1).
	frappe.local.cookie_manager.set_cookie("sid", frappe.session.sid, httponly=True)


# --- clean-up --------------------------------------------------------------------------------------


def clean_up() -> None:
	"""Every 10 minutes: codes older than a day are deleted (only their hashes ever existed). An
	account email still holding its body once its code has expired is redacted (review L6): a send
	that never finished (a worker that died mid-send leaves the row "Sending", body and all) is also
	closed, and a Sent row whose redaction failed is redacted."""
	with api.cross_clinic("code sign-in: clean-up"):
		frappe.db.delete(DOCTYPE, {"creation": ["<", add_to_date(now_datetime(), hours=-KEEP_HOURS)]})
		logs = frappe.get_all(
			messaging.LOG,
			filters={
				"purpose": messaging.ACCOUNT,
				"creation": [
					"between",
					[
						add_to_date(now_datetime(), hours=-KEEP_HOURS),
						add_to_date(now_datetime(), minutes=-CODE_MINUTES),
					],
				],
			},
			pluck="name",
		)
		if not logs:
			return
		for row in frappe.get_all(
			"Email Queue",
			filters={
				"reference_doctype": messaging.LOG,
				"reference_name": ["in", logs],
				"message": ["not like", f"%{REDACTED_MESSAGE}%"],
			},
			fields=["name", "status"],
		):
			if row.status not in ("Sent", "Error"):
				frappe.db.set_value("Email Queue", row.name, "status", "Error", update_modified=False)
			frappe.get_doc("Email Queue", row.name).redact_message()
