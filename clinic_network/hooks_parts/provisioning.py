"""Signup, provisioning and clinic domains (spec 3.1, 3.5; specs/003-provisioning)."""

clinic_scope = {
	"platform": ["Clinic Signup", "Clinic Provisioning Settings", "Clinic Domain Claim", "Clinic Reset Hold"]
}

after_install = "clinic_network.provisioning.ensure_setup"
after_migrate = "clinic_network.provisioning.ensure_setup"

doc_events = {
	"Healthcare Practitioner": {"before_validate": "clinic_network.provisioning.validate_practitioner_user"},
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
