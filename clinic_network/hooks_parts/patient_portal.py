"""Patients are portal-only (specs/049-patient-portal-only): the Patient role gets no desk access."""

# Installing an app marks its patches as applied without running them, so a site that had patients
# before installing clinic_network gets the patch's change here.
after_install = "clinic_network.patient_portal.make_patient_role_portal_only"

doc_events = {"Role": {"validate": "clinic_network.patient_portal.keep_patient_role_portal_only"}}
