"""Set-password links for clinic members lead to their clinic's address (spec 3.2; specs/012).

Frappe builds every set-password link in `User._reset_password` with
`get_url(..., allow_header_override=False)`: the site's address, which is the platform. A clinic
member can't sign in there (`tenancy.check_login`), so `update_password`'s sign-in would fail and
roll the new password back. The link is rebuilt on the clinic's platform subdomain
(`<slug>.<platform domain>`) instead, and a key used on a host its user can't sign in on is
refused before anything changes.

Only the platform subdomain, never a clinic's own domain: whoever controls that domain's DNS
could point it at their own server and collect every reset key of the clinic's staff and
patients, and a key works on any host where its user may sign in.
"""

from urllib.parse import urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.utils.data import sha256_hash

from clinic_network import tenancy

# Provisioning's settings (specs/003-provisioning); used once that feature is installed.
PROVISIONING_SETTINGS = "Clinic Provisioning Settings"


def _provisioning_setting(fieldname: str) -> str | None:
	if not frappe.db.exists("DocType", PROVISIONING_SETTINGS):
		return None
	return frappe.db.get_single_value(PROVISIONING_SETTINGS, fieldname) or None


def platform_domain() -> str | None:
	"""The domain the platform's DNS and certificates control, with one subdomain per clinic:
	Clinic Provisioning Settings.platform_domain, else the site config `clinic_platform_domain`."""
	value = _provisioning_setting("platform_domain") or frappe.conf.get("clinic_platform_domain")
	return tenancy.normalise_host(value) or None


def platform_subdomain(company: str) -> str | None:
	"""The clinic's verified `<slug>.<platform domain>`, or None (no platform domain configured, or
	a clinic without one: its members then get upstream's link, which fails closed)."""
	base = platform_domain()
	if not base:
		return None
	domains = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="domain",
		order_by="creation asc",
	)
	for domain in (tenancy.normalise_host(d) for d in domains):
		label = domain[: -len(base) - 1] if domain.endswith("." + base) else ""
		if label and "." not in label:
			return domain
	return None


def _clinic_of(user: str) -> str | None:
	clinics = tenancy.user_clinics(user)
	if clinics:
		return next(iter(clinics)) if len(clinics) == 1 else None
	# A user who joins a clinic in this very request: Marley's "Invite as User" (staff, signed in
	# on their clinic's address) sets Patient.user_id only after the new user's welcome email is
	# built. Never for a guest, who could otherwise pick the clinic by the host they ask on; never
	# for platform users and superusers.
	if not tenancy.in_request() or frappe.session.user in (None, "", "Guest"):
		return None
	if set(frappe.get_roles(user)) & (tenancy.PLATFORM_ROLES | tenancy.SUPERUSER_ROLES):
		return None
	return tenancy.request_clinic()


def _scheme(upstream: str) -> str:
	"""Provisioning's url_scheme; else https, except in developer mode (upstream's scheme). The
	site's own scheme is http unless `ssl_certificate` is set, which a site behind a TLS proxy
	doesn't need: the key would travel in clear text."""
	return _provisioning_setting("url_scheme") or (upstream if frappe.conf.get("developer_mode") else "https")


def clinic_reset_link(user: str, link: str) -> str:
	"""`link` (built by upstream for the site's address) moved to the platform subdomain of the
	clinic of `user`, if they are a member of exactly one clinic that has one. The path and query
	are kept; the port only in developer mode."""
	clinic = _clinic_of(user)
	domain = platform_subdomain(clinic) if clinic else None
	if not domain:
		return link
	parts = urlsplit(link)
	dev = frappe.conf.get("developer_mode")
	netloc = f"{domain}:{parts.port}" if parts.port and dev else domain
	return urlunsplit(parts._replace(scheme=_scheme(parts.scheme), netloc=netloc))


class ClinicUserMixin:
	"""`extend_doctype_class["User"]`: Forgot Password, the welcome email, the expired-password
	link at sign-in and user invitations all build their link here."""

	def _reset_password(self, send_email=False, password_expired=False):
		link = clinic_reset_link(self.name, super()._reset_password(password_expired=password_expired))
		if send_email:
			self.password_reset_mail(link)
		return link


# Reviewed guest endpoint (specs/012 US1): the same guest method upstream exposes; it only adds a
# refusal (upstream's own invalid-link answer) before calling upstream with the same arguments.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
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
