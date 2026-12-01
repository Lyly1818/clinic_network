"""Signup, provisioning and clinic domains (spec 3.1, 3.5; specs/003-provisioning)."""

clinic_scope = {
	"platform": ["Clinic Signup", "Clinic Provisioning Settings", "Clinic Domain Claim", "Clinic Reset Hold"]
}

after_install = "clinic_network.provisioning.ensure_setup"
after_migrate = "clinic_network.provisioning.ensure_setup"

doc_events = {
	"Healthcare Practitioner": {"before_validate": "clinic_network.provisioning.validate_practitioner_user"},
	# every email the site sends: none goes to an address on a clinic domain that stopped verifying
	"Email Queue": {"before_insert": "clinic_network.domains.hold_mail"},
	# however a hold is made: the links already sent to the domain's mailboxes stop working
	"Clinic Reset Hold": {"after_insert": "clinic_network.domains.cancel_held_links"},
}

# Frappe's "Login with email link": no link and no sign-in for an address on such a domain.
override_whitelisted_methods = {
	"frappe.www.login.send_login_link": "clinic_network.passwords.send_login_link",
	"frappe.www.login.login_via_key": "clinic_network.passwords.login_via_key",
}

# Runs before Frappe's link validation, so every refused `user_id` gets one answer.
has_permission = {"Healthcare Practitioner": "clinic_network.provisioning.practitioner_has_permission"}

scheduler_events = {
	"daily": ["clinic_network.provisioning.expire_signups", "clinic_network.domains.recheck_verified"],
	"hourly": ["clinic_network.domains.verify_pending", "clinic_network.provisioning.requeue_stale"],
}

# Adapters (contracts/provisioning.md), registered by any app or a site's custom app:
# clinic_tls_issuer = "<module>.issue"              certificates for clinics' own domains
# clinic_dns_resolver = "<module>.txt_records"      replaces the dnspython TXT lookup
# clinic_signup_challenge = "<module>.verify"       CAPTCHA/Turnstile check of the signup form
