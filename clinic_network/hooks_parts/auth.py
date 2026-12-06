"""Code sign-in for a clinic's portal clients (specs/050-code-sign-in; change spec Change 7)."""

clinic_scope = {"platform": ["Clinic Auth Code"]}  # keyed hashes only; no clinic member reads it

# A shared device's session ends 15 minutes after its last request.
before_request = ["clinic_network.auth.code.end_idle_shared_session"]

scheduler_events = {"hourly": ["clinic_network.auth.code.clean_up"]}
