# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from clinic_network import directory


class ClinicDirectoryListing(Document):
	"""What a clinic chooses to publish in the public directory (spec 3.5; specs/007-directory).
	A `direct` clinic record: stamped, filtered and kept inside the clinic by the generic hooks.
	A provider row is the clinic's proposal; the provider is published only with their own consent
	(Clinic Directory Consent)."""

	def validate(self):
		if not self.company:
			frappe.throw(_("A directory listing must belong to a clinic."), frappe.MandatoryError)
		directory.check_may_list(self)
		self.booking_link = (self.booking_link or "").strip() or None
		directory.validate_booking_link(self.booking_link, _("Booking link"))
		self.languages = directory.normalise_languages(self.languages) or None
		seen = set()
		for row in self.providers:
			if row.practitioner in seen:
				frappe.throw(_("Row {0}: {1} is already in this listing.").format(row.idx, row.practitioner))
			seen.add(row.practitioner)
			row.booking_link = (row.booking_link or "").strip() or None
			directory.validate_booking_link(row.booking_link, _("Row {0}: Booking link").format(row.idx))
			row.languages = directory.normalise_languages(row.languages) or None
			row.display_name = (row.display_name or "").strip() or None
			directory.fill_provider_specialty(row)
		directory.validate_profiles(self)
