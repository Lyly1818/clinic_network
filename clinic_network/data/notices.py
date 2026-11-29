"""Purge notices (spec 3.6: "the clinic is notified at cancellation and 30 and 7 days before
purge"). The lifecycle records each notice as a Clinic Lifecycle Event; this sends it, from the
event's after-commit queue, once. No clinical content (spec 7, data minimisation).
"""

import frappe
from frappe import _
from frappe.utils import date_diff, formatdate, today

from clinic_network import domains, lifecycle, passwords, tenancy

EVENT = "Clinic Lifecycle Event"
ADMIN_ROLE = "Clinic Admin"


def recipients(company: str, primary_contact: str | None) -> list[str]:
	"""Enabled Clinic Admins who belong to this clinic only, and the account's primary contact."""
	members = frappe.get_all(
		"User Permission", filters={"allow": "Company", "for_value": company}, pluck="user", distinct=True
	)
	users = {u for u in members if tenancy.user_clinics(u) == {company} and ADMIN_ROLE in frappe.get_roles(u)}
	if primary_contact and tenancy.user_clinics(primary_contact) == {company}:
		users.add(primary_contact)
	if not users:
		return []
	return sorted(frappe.get_all("User", filters={"name": ["in", sorted(users)], "enabled": 1}, pluck="name"))


def export_url(company: str) -> str | None:
	"""The export page on the clinic's verified platform subdomain, or None. Never the clinic's own
	domain (a cancelled clinic lets it lapse, and whoever registers it next would receive the link
	and could phish its admins), and never the platform's host, where clinic members can't sign in
	(passwords.platform_subdomain)."""
	domain = passwords.platform_subdomain(company)
	if not domain:
		return None
	return f"{domains.settings().url_scheme or 'https'}://{domain}/clinic-export"


def send_purge_notice(event: str) -> None:
	ev = frappe.get_doc(EVENT, event)
	if ev.event != lifecycle.PURGE_NOTICE:
		return
	if frappe.db.exists("Email Queue", {"reference_doctype": EVENT, "reference_name": ev.name}):
		return  # already sent (a retried job)
	account = frappe.db.get_value(
		"Clinic Account",
		ev.company,
		["clinic_name", "purge_due_on", "primary_contact", "purged_on"],
		as_dict=True,
	)
	if not account or account.purged_on or not account.purge_due_on:
		return
	to = recipients(ev.company, account.primary_contact)
	if not to:
		frappe.log_error(
			title=f"Clinic purge notice has no recipient: {ev.company}",
			reference_doctype=EVENT,
			reference_name=ev.name,
		)
		return
	clinic = account.clinic_name or ev.company
	purge_on = formatdate(account.purge_due_on)
	days = max(date_diff(account.purge_due_on, today()), 0)
	url = export_url(ev.company)
	if not url:
		frappe.log_error(
			title=f"Clinic purge notice sent without a link: {ev.company}",
			message="The clinic has no verified platform subdomain.",
			reference_doctype=EVENT,
			reference_name=ev.name,
		)
	subject = _("{0}: your clinic's data will be deleted on {1}").format(clinic, purge_on)
	message = "".join(
		[
			"<p>",
			_("The subscription of {0} has ended.").format(frappe.utils.escape_html(clinic)),
			" ",
			_(
				"All of the clinic's records and files will be permanently deleted on {0} ({1} days from "
				"today). Only the access audit log, which the platform must keep, stays."
			).format(purge_on, days),
			"</p><p>",
			_("Download the clinic's full export before then:"),
			f' <a href="{url}">{url}</a></p><p>'
			if url
			else " " + _("sign in to your clinic's address and open the Clinic Export page.") + "</p><p>",
			_(
				"Your clinic is the data controller: keeping the records its law requires is the clinic's "
				"responsibility. After this date the platform can't recover them."
			),
			"</p>",
		]
	)
	frappe.sendmail(
		recipients=to,
		subject=subject,
		message=message,
		reference_doctype=EVENT,
		reference_name=ev.name,
		now=False,
	)
	for user in to:
		alert = frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
				"email_content": message,
			}
		)
		# The system notifies a clinic user about their clinic's own account; no clinic data involved.
		alert.insert(ignore_permissions=True)  # nosemgrep: clinic-ignore-permissions-outside-cross-clinic
