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

No link at all for a user whose mailbox is on a clinic domain that has stopped verifying or was
withdrawn for it (`domains.suspect_domains`): that mail may be in other hands.
"""

from urllib.parse import urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.utils.data import sha256_hash

from clinic_network import domains, tenancy


def platform_subdomain(company: str) -> str | None:
	"""The clinic's verified `<slug>.<platform domain>` (Clinic Provisioning Settings), or None: no
	platform domain set, or a clinic without one. Its members then get upstream's link, which
	fails closed. Stricter than `domains._primary_after_withdrawal`, which falls back to any
	verified domain for a clinic set up by hand. The one helper for links that carry a secret
	(password reset, activation)."""
	base = domains.platform_domain()
	if not base:
		return None
	names = frappe.get_all(
		"Clinic Domain",
		filters={"company": company, "dns_verified": 1},
		pluck="domain",
		order_by="creation asc",
	)
	for domain in (domains.normalise(n) for n in names):
		label = domains.platform_label(domain)
		if label and domain == f"{label}.{base}":
			return domain
	return None


def held_domain(user: str) -> str | None:
	"""The clinic domain that the user's mailbox (or this address) is on and that has stopped
	verifying or was withdrawn for it (`domains.suspect_domains`), or None. Such a domain may have
	changed hands, and its mail with it: a set-password link sent there could hand the account to
	someone else, on any host where the user may sign in."""
	suspect = domains.suspect_domains()
	if not suspect:
		return None
	address = frappe.db.get_value("User", user, "email") or user
	return next((domain for domain in sorted(suspect) if domains.on_domain(address, domain)), None)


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


def clinic_reset_link(user: str, link: str) -> str:
	"""`link` (built by upstream for the site's address) moved to the platform subdomain of the
	clinic of `user`, if they are a member of exactly one clinic that has one. Scheme as for
	provisioning's links (`url_scheme`, else https: the site's own scheme is http unless
	`ssl_certificate` is set, which a site behind a TLS proxy doesn't need); no port; path and
	query kept."""
	clinic = _clinic_of(user)
	domain = platform_subdomain(clinic) if clinic else None
	if not domain:
		return link
	scheme = domains.settings().url_scheme or "https"
	return urlunsplit(urlsplit(link)._replace(scheme=scheme, netloc=domain))


class ClinicUserMixin:
	"""`extend_doctype_class["User"]`: Forgot Password, the welcome email, the expired-password
	link at sign-in and user invitations all build their link here."""

	def _reset_password(self, send_email=False, password_expired=False):
		if domain := held_domain(self.name):
			if send_email:
				# Forgot Password: no key and no email, and upstream's one answer for everyone
				return None
			frappe.throw(
				_(
					"Set-password links are on hold for addresses on {0}. A platform administrator has"
					" to confirm the address first."
				).format(domain)
			)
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
	"""override_whitelisted_methods: refuse a key on a host its user can't sign in on, or of a user
	whose mailbox is on a withdrawn domain (`held_domain`), before upstream writes the password,
	clears sessions or reads the redirect cache. Upstream would otherwise fail only at the sign-in
	(after logging the user out elsewhere), or succeed without a sign-in when two-factor
	authentication is on."""
	from frappe.core.doctype.user import user as upstream

	user = key and frappe.db.get_value("User", {"reset_password_key": sha256_hash(key)}, "name")
	if user:
		wrong_host = tenancy.in_request() and tenancy.sign_in_refusal(user, frappe.local.request.host)
		# held: also a key that was sent before the user's domain was withdrawn
		if wrong_host or held_domain(user):
			frappe.local.response.http_status_code = 410
			# Upstream's answer for an unknown or used key: no hint which host the key belongs to.
			return _("The reset password link has either been used before or is invalid")
	return upstream.update_password(
		new_password, logout_all_sessions=logout_all_sessions, key=key, old_password=old_password
	)


# Reviewed guest endpoints (specs/003, review of the domain hold): the same guest methods upstream
# exposes ("Login with email link"); each only adds a refusal before calling upstream unchanged.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
def send_login_link(email: str):
	"""override_whitelisted_methods: no sign-in link, and no key, for an address on a clinic domain
	that stopped verifying (`held_domain`). The key in that email signs its user in, with no
	password, on any host where they may sign in. Upstream's silent answer either way."""
	from frappe.www import login as upstream

	if held_domain(email):
		return None
	return upstream.send_login_link(email)


@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
def login_via_key(key: str):
	"""override_whitelisted_methods: a sign-in key sent before its user's domain stopped verifying
	is refused (and spent), with upstream's answer for an invalid key."""
	from frappe.www import login as upstream

	cache_key = f"one_time_login_key:{key}"
	email = frappe.cache.get_value(cache_key)
	if email and held_domain(email):
		frappe.cache.delete_value(cache_key)
		frappe.respond_as_web_page(
			_("Not Permitted"),
			_("The link you trying to login is invalid or expired."),
			http_status_code=403,
			indicator_color="red",
		)
		return None
	return upstream.login_via_key(key)
