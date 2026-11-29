"""Set-password links for clinic members lead to their clinic's address (spec 3.2; specs/012).

Frappe builds every set-password link in `User._reset_password` with
`get_url(..., allow_header_override=False)`: the site's address, which is the platform. A clinic
member can't sign in there (`tenancy.check_login`), so `update_password`'s sign-in would fail and
roll the new password back. The link is rebuilt on the member's clinic domain instead, and a key
used on a host its user can't sign in on is refused before anything changes.
"""

from urllib.parse import urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.utils.data import sha256_hash

from clinic_network import tenancy


def clinic_domain(company: str) -> str | None:
	"""The clinic's primary verified domain, else its oldest verified one."""
	domains = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="domain",
		order_by="is_primary desc, creation asc",
		limit=1,
	)
	return tenancy.normalise_host(domains[0]) if domains else None


def _clinic_of(user: str) -> str | None:
	clinics = tenancy.user_clinics(user)
	if clinics:
		return next(iter(clinics)) if len(clinics) == 1 else None
	# A user who joins a clinic in this very request: Marley's "Invite as User" sets Patient.user_id
	# only after the new user's welcome email is built. The request's clinic is the one they join.
	# Platform users and superusers keep the site's address.
	if set(frappe.get_roles(user)) & (tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES):
		return None
	return tenancy.request_clinic() if tenancy.in_request() else None


def clinic_reset_link(user: str, link: str) -> str:
	"""`link` (built by upstream for the site's address) moved to the clinic domain of `user`, if
	they are a member of exactly one clinic that has one; the scheme, port and path are kept. The
	host comes from Clinic Domain, never from the Host header itself."""
	clinic = _clinic_of(user)
	domain = clinic_domain(clinic) if clinic else None
	if not domain:
		return link
	parts = urlsplit(link)
	netloc = f"{domain}:{parts.port}" if parts.port else domain
	return urlunsplit(parts._replace(netloc=netloc))


class ClinicUserMixin:
	"""`extend_doctype_class["User"]`: Forgot Password, the welcome email, the expired-password
	link at sign-in and user invitations all build their link here."""

	def _reset_password(self, send_email=False, password_expired=False):
		link = clinic_reset_link(self.name, super()._reset_password(password_expired=password_expired))
		if send_email:
			self.password_reset_mail(link)
		return link


@frappe.whitelist(allow_guest=True, methods=["POST"])
def update_password(
	new_password: str, logout_all_sessions: int = 0, key: str | None = None, old_password: str | None = None
):
	"""override_whitelisted_methods: refuse a key on a host its user can't sign in on, before
	upstream writes the password, clears sessions or reads the redirect cache. Upstream would
	otherwise fail only at the sign-in (after logging the user out elsewhere), or succeed without a
	sign-in when two-factor authentication is on."""
	from frappe.core.doctype.user import user as upstream

	if key and tenancy.in_request():
		user = frappe.db.get_value("User", {"reset_password_key": sha256_hash(key)}, "name")
		if user and tenancy.sign_in_refusal(user, frappe.local.request.host):
			frappe.local.response.http_status_code = 410
			# Upstream's answer for an unknown or used key: no hint which host the key belongs to.
			return _("The reset password link has either been used before or is invalid")
	return upstream.update_password(
		new_password, logout_all_sessions=logout_all_sessions, key=key, old_password=old_password
	)
