"""Hide Practitioner, Service Unit, Nursing and Reports in Marley's Healthcare sidebar (decided by a
person, 2026-12-04).

See `clinic_network.desk.hide_healthcare_sidebar_items`, which `after_install` also runs.
"""

from clinic_network.desk import hide_healthcare_sidebar_items


def execute():
	hide_healthcare_sidebar_items()
