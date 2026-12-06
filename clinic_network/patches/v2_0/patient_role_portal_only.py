"""Patients are portal-only (specs/049): the Patient role loses desk access, and the patient logins it
made System Users become Website Users. Staff who also hold the role are listed in the Error Log.

See `clinic_network.patient_portal.make_patient_role_portal_only`, which `after_install` also runs.
"""

from clinic_network.patient_portal import make_patient_role_portal_only


def execute():
	make_patient_role_portal_only()
