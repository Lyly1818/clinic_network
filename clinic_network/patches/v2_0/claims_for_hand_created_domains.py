"""Clinic domains created by hand get a claim (specs/003-provisioning, review decision 21).

Until now only a domain a clinic claimed and verified itself was re-checked daily. A verified
domain of a clinic's own without a claim gets a Verified one here, as `Clinic Domain.on_update`
does from now on. No failure count and no clock is set: the claim starts its notice period
(`domains.HAND_SET_NOTICE_DAYS`), and the clinic and the Platform Admins are told which record
to publish. Safe to run again: a domain that has a claim is left alone.
"""

import frappe

from clinic_network import domains


def execute():
	for name in frappe.get_all("Clinic Domain", filters={"dns_verified": 1}, pluck="name"):
		domains.ensure_claim(frappe.get_doc("Clinic Domain", name))
