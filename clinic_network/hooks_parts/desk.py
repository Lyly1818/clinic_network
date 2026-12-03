"""Desk navigation: the Clinic Network entry on Marley's rail (review of #52 L2, #37 L4)."""

# Installing an app marks its patches as done without running them, so a site that arranged
# Marley's rail before installing clinic_network gets the entry here instead.
after_install = "clinic_network.desk.add_to_site_dock"
