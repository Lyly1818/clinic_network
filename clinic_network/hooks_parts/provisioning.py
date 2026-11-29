"""Signup, provisioning and clinic domains (spec 3.1, 3.5; specs/003-provisioning)."""

clinic_scope = {"platform": ["Clinic Signup", "Clinic Provisioning Settings"]}

after_install = "clinic_network.provisioning.ensure_setup"
after_migrate = "clinic_network.provisioning.ensure_setup"

scheduler_events = {
	"daily": ["clinic_network.provisioning.expire_signups"],
	"hourly": ["clinic_network.domains.verify_pending"],
}

# TLS for clinics' own domains (contracts/provisioning.md): an app may register
# clinic_tls_issuer = "<module>.issue"; without one, domains.manual_tls_issuer asks a person.
# clinic_dns_resolver = "<module>.txt_records" replaces the dnspython lookup.
