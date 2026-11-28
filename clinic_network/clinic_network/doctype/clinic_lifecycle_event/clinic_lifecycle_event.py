# Copyright (c) 2026, Lumen Network
# For license information, please see license.txt

from frappe.model.document import Document


class ClinicLifecycleEvent(Document):
	"""One Clinic Account transition, purge notice or purge (append-only; written by
	clinic_network.lifecycle). Other features react with doc_events after_insert."""
