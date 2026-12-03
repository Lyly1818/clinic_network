"""Put Clinic Network on Marley's rail on sites that had already arranged it (review of #52, L2).

See `clinic_network.desk.add_to_site_dock`, which `after_install` also runs.
"""

from clinic_network.desk import add_to_site_dock


def execute():
	add_to_site_dock()
