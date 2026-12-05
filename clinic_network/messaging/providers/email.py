"""The Email provider (contract §5, review M7).

Sends inside the delivery job, so Sent means the mail server accepted it (Frappe's `now=True` would
send only after the commit). The Email Queue row is redacted once sent, and on a failure it is
closed (status Error) and redacted too: retries are the log's own, so Frappe's queue must never
send it again. Sent from the platform's default outgoing address, with the clinic's name as the
display name.
"""

import smtplib
from email.utils import formataddr

import frappe
from frappe.utils import validate_email_address

from clinic_network.messaging.providers import PermanentError, ProviderTimeout, TemporaryError

LOG = "Clinic Message Log"


class EmailProvider:
	channel = "email"

	def available(self, company: str, contact: dict) -> bool:
		return bool(contact.get("email") and validate_email_address(contact["email"]))

	def deliver(self, log, contact: dict, rendered) -> str:
		queue = None
		try:
			queue = frappe.sendmail(
				recipients=[contact["email"]],
				sender=_sender(log.company),
				subject=rendered.subject,
				message=rendered.html,
				reference_doctype=LOG,
				reference_name=log.name,
				redact_message_after_send=True,
				now=False,
			)
			if not queue:
				raise PermanentError("no_recipient", "the address was refused")
			queue.send()
		except PermanentError:
			raise
		except Exception as error:
			if queue:
				_close(queue)
			frappe.clear_messages()
			raise _classified(error) from None
		return queue.name


def _sender(company: str | None) -> str | None:
	address = frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "email_id")
	if not address or not company:
		return None  # Frappe's own default
	name = frappe.get_cached_value("Company", company, "company_name") or company
	return formataddr((name, address))


def _close(queue) -> None:
	"""A failed Email Queue row: never retried by Frappe, its body dropped."""
	frappe.db.set_value("Email Queue", queue.name, "status", "Error", update_modified=False)
	queue.reload()
	queue.redact_message()


def _classified(error: Exception):
	if isinstance(error, TimeoutError):  # socket.timeout too
		return ProviderTimeout("timeout", type(error).__name__)
	if isinstance(error, smtplib.SMTPRecipientsRefused):
		return PermanentError("recipient_refused", "SMTP")
	if isinstance(error, smtplib.SMTPResponseException):
		code = int(error.smtp_code or 0)
		kind = PermanentError if 500 <= code < 600 else TemporaryError
		return kind(str(code), "SMTP")
	if isinstance(error, frappe.OutgoingEmailError):
		return PermanentError("no_outgoing_account", "email isn't set up")
	return TemporaryError(type(error).__name__, "")
