# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import hashlib

from frappe.model.document import Document


class ClinicDomainClaim(Document):
	"""A clinic's claim on one of its own domains (specs/003-provisioning): Pending until its TXT
	record verifies, then Verified and re-checked daily. Several clinics may claim the same domain;
	the first to verify gets the Clinic Domain. Changed only by clinic_network.domains."""

	def autoname(self):
		# one claim per (clinic, domain)
		self.name = claim_name(self.company, self.domain)

	def on_trash(self):
		from clinic_network import domains

		domains.hold_on_removal(self)


def claim_name(company: str, domain: str) -> str:
	return hashlib.sha256(f"{company}\n{domain}".encode()).hexdigest()[:24]
