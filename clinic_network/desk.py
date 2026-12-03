"""Desk navigation: clinic_network has no rail of its own and mounts on Marley's (healthcare's) dock.

Its dock row opens the `Clinic Network` workspace, whose roles decide who gets the entry (review of
#52, M1).

`add_to_site_dock` puts the entry on Marley's rail on a site that had already saved its own
arrangement of that rail (review of #52, L2). Frappe resolves a site's arrangement with
`keep_unnamed=False`, so an entry added later stays off the rail until a Workspace Manager adds it
in Manage Dock. It runs from the patch `v2_0.add_clinic_network_to_site_dock`, for sites that
update, and from `after_install`, because installing an app marks all its patches as done without
running them.

The entry is appended to the end of the site's arrangement, and only when the arrangement doesn't
name it, hidden or not: the site's order and its hidden entries are kept, and a site that hid it on
purpose keeps it hidden. A site with no arrangement already shows the entry and is left alone. This
is the shape of Frappe's own `convert_custom_sidebars.add_to_site_dock`. The arrangement is saved
from its resolved rail, so a row that names nothing in the base any more (the `Sidebar` row #52's
description told operators to add) is dropped with the save.

A user who saved their own arrangement of the rail still has to add the entry in Manage Dock: a
user's layer is theirs, and nothing here writes it.
"""

from frappe.desk.doctype.dock.dock import get_dock, mounted_apps, resolve_app_dock, save_site_dock

APP = "clinic_network"
ENTRY = ("Workspace", "Clinic Network")


def add_to_site_dock() -> None:
	host = mounted_apps().get(APP)
	if not host or not get_dock(host):
		return

	rail = resolve_app_dock(host, upto="site", gated=False)
	if any((entry.get("link_type"), entry.get("link_to")) == ENTRY for entry in rail):
		return

	save_site_dock(host, [*rail, {"link_type": ENTRY[0], "link_to": ENTRY[1], "hidden": 0}])
