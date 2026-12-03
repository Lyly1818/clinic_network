"""Put Clinic Network on Marley's rail on sites that had already arranged it (review of #52, L2).

clinic_network mounts on Marley's (healthcare's) dock. A site that saved its own arrangement of
that rail in Manage Dock doesn't pick up entries added later (Frappe resolves the site layer with
`keep_unnamed=False`), so on those sites the Clinic Network entry would stay off the rail until a
Workspace Manager added it by hand.

The entry is appended to the end of the site's arrangement, and only when the arrangement doesn't
name it, hidden or not: the site's order and its hidden entries are kept, and a site that hid it on
purpose keeps it hidden. A site with no arrangement already shows the entry and is left alone. This
is the shape of Frappe's own `convert_custom_sidebars.add_to_site_dock`. The arrangement is saved
from its resolved rail, so a row that names nothing in the base any more (the `Sidebar` row #52's
description told operators to add, now that the entry opens the `Clinic Network` workspace) is
dropped with the save.

Who gets the entry is still decided by the workspace's roles. A user who saved their own
arrangement of the rail still has to add it in Manage Dock: a user's layer is theirs.
"""

from frappe.desk.doctype.dock.dock import get_dock, mounted_apps, resolve_app_dock, save_site_dock

APP = "clinic_network"
ENTRY = ("Workspace", "Clinic Network")


def execute():
	host = mounted_apps().get(APP)
	if not host or not get_dock(host):
		return

	rail = resolve_app_dock(host, upto="site", gated=False)
	if any((entry.get("link_type"), entry.get("link_to")) == ENTRY for entry in rail):
		return

	save_site_dock(host, [*rail, {"link_type": ENTRY[0], "link_to": ENTRY[1], "hidden": 0}])
