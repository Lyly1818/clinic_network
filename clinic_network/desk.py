"""Desk navigation: clinic_network has no rail of its own and mounts on Marley's (healthcare's) dock.

Its dock row opens the `Clinic Network` workspace, whose roles decide who gets the entry (review of
#52, M1).

`add_to_site_dock` puts the entry on Marley's rail on a site that had already saved its own
arrangement of that rail (review of #52, L2). Frappe resolves a site's arrangement with
`keep_unnamed=False`, so an entry added later stays off the rail until a Workspace Manager adds it
in Manage Dock. It runs from the patch `v2_0.add_clinic_network_to_site_dock`, for sites that
update, and from `after_install`, because installing an app marks all its patches as done without
running them.

The entry is added only when the arrangement doesn't name it, hidden or not: the site's order and
its hidden entries are kept, and a site that hid it on purpose keeps it hidden. A site with no
arrangement already shows the entry and is left alone. This is the shape of Frappe's own
`convert_custom_sidebars.add_to_site_dock`; like it, the arrangement is saved from its resolved
rail, so a row that names nothing any more is dropped with the save.

Where it goes. Under #52 the entry was the module's `Sidebar`, so a site that saved its arrangement
then holds a `Sidebar → Clinic Network` row: a reference the resolved rail no longer shows, or a
row the site added itself before #52, which it still shows to every desk user. The entry takes that
row's place and its hidden flag, and the old row is dropped; with no such row it goes at the end
(review of merged #53, L1). A layer in which nothing but the old row still resolves has no opinion,
so the rail is the base; it is left alone rather than saved, which would freeze the base as the
site's arrangement (review of #58, Nit 1). The patch is registered twice in `patches.txt`, so that
sites which ran it under #53, before the carry-over existed, run it again (review of #58, L1).

The dock caches are dropped first. `mounted_apps()` is memoised per process, and only a `Dock`
save resets it, so an install of several apps in one process could otherwise read a memo taken
before this app was installed (dock reviews of 2026-12-03, Nit 2).

A user who saved their own arrangement of the rail still has to add the entry in Manage Dock: a
user's layer is theirs, and nothing here writes it.

`hide_healthcare_sidebar_items` takes Practitioner, Service Unit, Nursing and Reports off Marley's
Healthcare sidebar for the whole site (decided by a person, 2026-12-04). It runs from the patch
`v2_0.hide_healthcare_sidebar_items` and from `after_install`, for the same reason as above. Hiding
is the site's layer, the one a Workspace Manager edits, so it applies to every desk user and they
can bring a row back in the sidebar editor. It is not a permission: the lists and reports still
open by URL and search, and Practitioner and Service Unit from the Healthcare home's shortcuts.
Marley lists some of them in other sidebars too (Service Unit, Nursing Task, Patient Appointment
Analytics), which keep them, and which those pages now open under.

The layer is saved as the sidebar editor saves it: the whole arrangement the site has, with these
rows hidden in place. A layer naming only them would be an arrangement that puts what it names
first, so a workspace added later, or a row brought back in the editor, would go above Home and
become what the module opens on (review of 040, H1). The cost is the editor's: a row Marley adds
in a later release goes at the end of the sidebar until a Workspace Manager places it.

The links are named by what they open. A section is named by Marley's label, through the key
Frappe gives a row that links nowhere, so a site that relabelled one is still matched, and every
row in it goes with it, one the site put there included. A site's own order, labels and hidden
rows are kept. A user's own layer is theirs: one saved before this keeps the rows it shows.
"""

import frappe
from frappe.desk.doctype.dock.dock import (
	dock_key,
	drop_dock_caches,
	get_dock,
	get_site_dock,
	mounted_apps,
	resolve_app_dock,
	save_site_dock,
)

APP = "clinic_network"
ENTRY = {"link_type": "Workspace", "link_to": "Clinic Network"}
# what #52 shipped as the entry
FORMER_KEY = dock_key({"link_type": "Sidebar", "link_to": "Clinic Network"})


def add_to_site_dock() -> None:
	drop_dock_caches(None)
	host = mounted_apps().get(APP)
	if not host or not get_dock(host):
		return

	stored = get_site_dock(host)
	former = next((i for i, row in enumerate(stored) if dock_key(row) == FORMER_KEY), None)
	rail = [e for e in resolve_app_dock(host, upto="site", gated=False) if dock_key(e) != FORMER_KEY]

	if any(dock_key(e) == dock_key(ENTRY) for e in rail):
		named = {dock_key(row) for row in stored} - {FORMER_KEY}
		if former is not None and any(dock_key(e) in named for e in rail):
			save_site_dock(host, rail)
		return

	if former is None:
		save_site_dock(host, [*rail, {**ENTRY, "hidden": 0}])
		return

	# the rail is in stored order, so the entries before the former row are a prefix of it
	earlier = {dock_key(row) for row in stored[:former]}
	at = sum(1 for e in rail if dock_key(e) in earlier)
	save_site_dock(host, [*rail[:at], {**ENTRY, "hidden": stored[former]["hidden"]}, *rail[at:]])


SIDEBAR = "Healthcare"
HIDDEN_SECTIONS = ("Nursing", "Reports")
HIDDEN_LINKS = (
	("DocType", "Healthcare Practitioner"),
	("DocType", "Healthcare Service Unit"),
	("DocType", "Nursing Task"),
	("Report", "Patient Appointment Analytics"),
	("Report", "Lab Test Report"),
	("Report", "Diagnosis Trends"),
)


def hide_healthcare_sidebar_items() -> None:
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import layer_arrangement, save_site_sidebar
	from frappe.desk.doctype.sidebar.sidebar import get_module_base, item_key

	if not frappe.db.exists("Sidebar", SIDEBAR):
		return

	sections, links = set(), set()
	for row in get_module_base(SIDEBAR).rows:
		if row.get("type") == "Section Break" and row.get("label") in HIDDEN_SECTIONS:
			sections.add(item_key(row))
		elif row.get("type") == "Link" and (row.get("link_type"), row.get("link_to")) in HIDDEN_LINKS:
			links.add(item_key(row))

	arrangement = layer_arrangement(SIDEBAR, None)
	changed, in_hidden_section = False, False
	for row in arrangement:
		if row.get("type") == "Section Break":
			in_hidden_section = item_key(row) in sections
			hide = in_hidden_section
		else:
			in_hidden_section = in_hidden_section and bool(row.get("child"))
			hide = in_hidden_section or item_key(row) in links
		if hide and not row["hidden"]:
			row["hidden"] = 1
			changed = True

	if changed:
		save_site_sidebar(SIDEBAR, arrangement)
