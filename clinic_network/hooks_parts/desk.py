"""Desk navigation: the Clinic Network entry on Marley's rail (review of #52 L2, #37 L4), and the
rows hidden in Marley's Healthcare sidebar."""

# Installing an app marks its patches as done without running them, so a site that arranged
# Marley's rail before installing clinic_network gets the entry here instead, and a new site gets
# the Healthcare sidebar its patch gives an existing one.
after_install = ["clinic_network.desk.add_to_site_dock", "clinic_network.desk.hide_healthcare_sidebar_items"]
