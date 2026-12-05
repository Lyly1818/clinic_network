"""The WhatsApp provider (contract §5, review H1; spec-a3b): an Outgoing frappe_whatsapp message from
the clinic's account, with the clinic's approved copy of the template.

Upstream posts the message to the Graph API in the controller's before_insert and turns every
failure into `frappe.throw`, so the outcome is read from the exception chain: the HTTP error, the
timeout or the connection error that caused it.
"""

import frappe
import requests

from clinic_network import api
from clinic_network.messaging import templates, whatsapp
from clinic_network.messaging.providers import PermanentError, ProviderTimeout, TemporaryError

SAVEPOINT = "clinic_whatsapp_send"
# Meta error codes worth another try: throttling, rate limits, a temporary service error
TEMPORARY_CODES = frozenset({1, 2, 4, 17, 341, 80007, 130429, 131000, 131016, 131048, 131056})


class WhatsAppProvider:
	channel = "whatsapp"

	def available(self, company: str, contact: dict, template=None, language=None) -> bool:
		"""The clinic's account is Active, its copy of the template for the language is approved,
		and the contact has a number. A copy not yet approved is no channel: email may go instead."""
		if not company or not contact.get("whatsapp"):
			return False
		return whatsapp.approved_copy(company, template, language) is not None

	def deliver(self, log, contact: dict, rendered) -> str:
		if not whatsapp.http_allowed():
			raise PermanentError("closed_in_tests", "WhatsApp is closed in tests")
		entry = templates.get(log.template)
		copy = whatsapp.approved_copy(log.company, log.template, log.language)
		if not entry or not copy:
			raise PermanentError("not_approved", "the template isn't approved for this clinic")
		row, account = copy
		with api.cross_clinic("messaging delivery"):
			message = frappe.get_doc(
				{
					"doctype": whatsapp.MESSAGE,
					"type": "Outgoing",
					"message_type": "Template",
					"content_type": "text",
					"to": contact["whatsapp"],
					"template": row,
					"whatsapp_account": account,
					"body_param": whatsapp.as_body_param(entry, rendered.values),
					"company": log.company,
					"clinic_message_log": log.name,
				}
			)
			message.flags.clinic_send = True
			frappe.flags.integration_request = None  # upstream reads it after a failed call
			frappe.db.savepoint(SAVEPOINT)
			try:
				message.insert(ignore_permissions=True)
				# The values were sent: the row keeps none (contract §1).
				frappe.db.set_value(
					whatsapp.MESSAGE,
					message.name,
					{"body_param": None, "template_parameters": None},
					update_modified=False,
				)
			except Exception as error:
				_undo()
				frappe.clear_messages()
				if message.message_id:
					# Meta accepted it and something failed after: it went, so it is Sent (a retry
					# would send it twice). The row is rolled back, so none keeps a value.
					return message.message_id
				raise classify(error, frappe.flags.get("integration_request")) from None
		return message.message_id


def _undo() -> None:
	"""Back to before the insert. After a deadlock the server has already rolled the transaction
	back and the savepoint is gone: then roll back all of it (the attempt was committed before)."""
	try:
		frappe.db.rollback(save_point=SAVEPOINT)
	except Exception:
		frappe.db.rollback()


def classify(error: BaseException, response=None):
	"""A DeliveryError for a failed send, from the exception chain and the last HTTP response
	(Frappe's flags.integration_request). Its text is the HTTP status or a fixed phrase, never
	Meta's message (it may quote a parameter). When the request may have reached Meta, the error is
	a ProviderTimeout: not retried, as the message may have gone (contract §1, decision 4)."""
	if response is not None and 200 <= getattr(response, "status_code", 0) < 300:
		# Meta answered yes, but the answer couldn't be read (no message id, not JSON)
		return ProviderTimeout("unreadable", "WhatsApp's answer could not be read")
	for cause in _chain(error):
		if isinstance(cause, requests.ConnectionError) and not isinstance(cause, requests.ReadTimeout):
			if _before_sending(cause):  # nothing was sent: try again later
				return TemporaryError("connection", "could not reach WhatsApp")
			return ProviderTimeout("connection_lost", "the connection to WhatsApp was lost")
		if isinstance(cause, requests.Timeout):  # it may have gone (decision 4)
			return ProviderTimeout("timeout", "WhatsApp did not answer in time")
		if isinstance(cause, requests.HTTPError) and cause.response is not None:
			status = cause.response.status_code
			code = _meta_code(cause.response)
			text = f"HTTP {status}"
			if status >= 500 or status == 429 or code in TEMPORARY_CODES:
				return TemporaryError(str(code or status), text)
			return PermanentError(str(code or status), text)
		if isinstance(cause, requests.RequestException):  # a broken answer: the request went
			return ProviderTimeout("connection_lost", "the connection to WhatsApp was lost")
	return TemporaryError("error", type(error).__name__)


def _before_sending(error: requests.ConnectionError) -> bool:
	"""Whether the connection failed before the request was sent: the host wasn't found, refused the
	connection, or didn't accept it in time. A connection dropped while reading the answer isn't."""
	from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NameResolutionError, NewConnectionError

	if isinstance(error, requests.ConnectTimeout):
		return True
	for cause in _chain(error):
		reason = cause.reason if isinstance(cause, MaxRetryError) else cause
		if isinstance(reason, NewConnectionError | ConnectTimeoutError | NameResolutionError):
			return True
		for arg in getattr(cause, "args", ()):
			inner = arg.reason if isinstance(arg, MaxRetryError) else arg
			if isinstance(inner, NewConnectionError | ConnectTimeoutError | NameResolutionError):
				return True
	return False


def _chain(error: BaseException):
	seen = set()
	while error is not None and id(error) not in seen:
		seen.add(id(error))
		yield error
		error = error.__cause__ or error.__context__


def _meta_code(response) -> int | None:
	try:
		code = ((response.json() or {}).get("error") or {}).get("code")
	except Exception:
		return None
	return code if isinstance(code, int) else None
