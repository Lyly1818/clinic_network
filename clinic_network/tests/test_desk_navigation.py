"""Desk navigation for the Clinic Network module (review of #52: M1, M2, L1, L2).

clinic_network mounts on Marley's (healthcare's) dock. Its dock row opens the `Clinic Network`
workspace, and the workspace's roles decide who gets the rail entry: the server drops a Workspace
row the user isn't permitted (`dock.is_reachable`), and so does the desk (`sidebar.js` `dock_entry`).
The module's `clinic-billing` Page has no roles, by design: a clinic's primary contact without the
Clinic Admin role uses billing too (`billing.portal._clinic_for_admin`), and Stripe returns there.
So a clinic's staff may still have a Clinic Network sidebar holding only that page; what they no
longer get is a button on the rail that leads to it (M1).

The curated `Clinic Network` sidebar lists every non-table DocType of the module, so none is cut by
Frappe's 15-DocType limit on a computed sidebar (M2).
"""

import json
from pathlib import Path

import frappe
from frappe.boot import get_module_sidebars
from frappe.tests import IntegrationTestCase

from clinic_network import tenancy
from clinic_network.tests.data_helpers import make_admin
from clinic_network.tests.fixtures import grant_clinic, make_two_clinics, make_user

MODULE = "Clinic Network"
WORKSPACE = "Clinic Network"
ENTRY = ("Workspace", WORKSPACE)
HOST = "healthcare"
ROLES = {"Clinic Admin", "Clinic Auditor", "Platform Admin", "Platform Billing", "System Manager"}


def shipped_doctypes() -> set[str]:
	"""The module's non-table DocTypes as the app ships them: its JSON files, not the site's database,
	so a custom DocType a site or a test run left behind doesn't change the expected set."""
	shipped = set()
	for path in Path(frappe.get_module_path(MODULE), "doctype").glob("*/*.json"):
		if path.stem != path.parent.name:
			continue
		meta = json.loads(path.read_text())
		if meta.get("doctype") == "DocType" and not meta.get("istable"):
			shipped.add(meta["name"])
	return shipped


def clear_request_caches():
	from frappe.desk.doctype.dock.dock import drop_dock_caches

	# workspace and permission lookups are request-cached, and the cache isn't keyed by user
	getattr(frappe.local, "request_cache", {}).clear()
	drop_dock_caches(None)


def as_user(user: str, fn):
	frappe.set_user(user)
	clear_request_caches()
	try:
		return fn()
	finally:
		frappe.set_user("Administrator")
		clear_request_caches()


def rail_for(user: str) -> list[tuple[str, str]]:
	"""Marley's rail as `user` gets it (gated by reach), without any site arrangement."""
	from frappe.desk.doctype.dock.dock import resolve_app_dock

	return as_user(user, lambda: [(e["link_type"], e["link_to"]) for e in resolve_app_dock(HOST)])


def sidebar_doctypes_for(user: str) -> set[str]:
	sidebar = as_user(user, lambda: get_module_sidebars().get(MODULE)) or {"items": []}
	return {i["link_to"] for i in sidebar["items"] if i.get("type") == "Link" and i["link_type"] == "DocType"}


def remove_site_arrangement():
	from frappe.desk.doctype.dock.dock import get_dock

	site = get_dock(HOST)
	if site:
		frappe.delete_doc("Dock", site.name, force=True, ignore_permissions=True)
	clear_request_caches()


class TestShippedNavigation(IntegrationTestCase):
	def test_every_doctype_of_the_module_is_in_the_sidebar(self):
		doctypes = shipped_doctypes()
		rows = frappe.get_doc("Sidebar", MODULE).items
		listed = {r.link_to for r in rows if r.type == "Link" and r.link_type == "DocType"}
		self.assertEqual(listed, doctypes, "a DocType is missing from the sidebar (or listed and gone)")
		self.assertIn(("Page", "clinic-billing"), [(r.link_type, r.link_to) for r in rows])

	def test_the_dock_row_opens_the_role_gated_workspace(self):
		dock = frappe.get_doc("Dock", "clinic_network")
		self.assertEqual([(r.link_type, r.link_to) for r in dock.items], [ENTRY])
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		self.assertEqual((workspace.module, workspace.public), (MODULE, 1))
		self.assertEqual({r.role for r in workspace.roles}, ROLES)

	def test_the_billing_page_stays_open_to_a_primary_contact(self):
		"""The page keeps no roles: the server decides (`_clinic_for_admin`), and a primary contact
		without Clinic Admin must reach it, Stripe's return included."""
		self.assertEqual(frappe.get_all("Has Role", {"parenttype": "Page", "parent": "clinic-billing"}), [])


class TestWhoGetsTheEntry(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()
		cls.admin = make_admin("A", cls.f.A.company)
		cls.auditor = make_user("auditor-a@clinic-a.test", ["Clinic Auditor"])
		grant_clinic(cls.auditor, cls.f.A.company)
		cls.billing = make_user("platform-billing@platform.test", ["Platform Billing"])
		tenancy.clear_membership_cache()

	def setUp(self):
		# rolled back with the class's other writes
		remove_site_arrangement()

	def tearDown(self):
		clear_request_caches()

	def test_clinic_staff_get_no_entry(self):
		"""Healthcare Administrator, Physician, Nursing User, Sales User: no Clinic Network role."""
		self.assertNotIn(ENTRY, rail_for(self.f.A.staff))

	def test_clinic_admin_gets_the_entry_and_the_gdpr_tools(self):
		self.assertIn(ENTRY, rail_for(self.admin))
		gdpr = {
			"Data Subject Request",
			"Processing Record",
			"Retention Rule",
			"Breach Record",
			"Clinic Data Export",
		}
		self.assertLessEqual(gdpr, sidebar_doctypes_for(self.admin))

	def test_clinic_auditor_gets_the_entry(self):
		self.assertIn(ENTRY, rail_for(self.auditor))
		self.assertIn("Clinic Audit Log", sidebar_doctypes_for(self.auditor))

	def test_platform_roles_get_the_entry(self):
		for user in (self.f.platform, self.billing):
			with self.subTest(user=user):
				self.assertIn(ENTRY, rail_for(user))
		self.assertIn("Clinic Account", sidebar_doctypes_for(self.f.platform))
		self.assertIn("Clinic Billing Event", sidebar_doctypes_for(self.billing))

	def test_clinic_members_never_see_a_platform_doctype(self):
		platform_only = {"Clinic Account", "Clinic Domain", "Support Access Grant", "Clinic Billing Event"}
		for user in (self.f.A.staff, self.admin, self.auditor):
			with self.subTest(user=user):
				self.assertFalse(sidebar_doctypes_for(user) & platform_only)


class TestSiteDockPatch(IntegrationTestCase):
	"""patches.v2_0.add_clinic_network_to_site_dock (review of #52, L2)."""

	def setUp(self):
		remove_site_arrangement()

	def tearDown(self):
		frappe.db.rollback()
		clear_request_caches()

	def arrange(self, rows: list[dict]):
		from frappe.desk.doctype.dock.dock import save_site_dock

		save_site_dock(HOST, rows)
		clear_request_caches()

	def site_rail(self) -> list[tuple[str, str, int]]:
		from frappe.desk.doctype.dock.dock import get_dock, resolve_app_dock

		clear_request_caches()
		if not get_dock(HOST):
			return []
		return [
			(e["link_type"], e["link_to"], e["hidden"])
			for e in resolve_app_dock(HOST, upto="site", gated=False)
		]

	def run_patch(self):
		from clinic_network.patches.v2_0.add_clinic_network_to_site_dock import execute

		execute()

	def test_appended_to_an_arrangement_that_lacks_it(self):
		self.arrange(
			[
				{"link_type": "Sidebar", "link_to": "Outpatient", "hidden": 0},
				{"link_type": "Sidebar", "link_to": "Healthcare", "hidden": 0},
				{"link_type": "Sidebar", "link_to": "Diagnostics", "hidden": 1},
			]
		)
		before = self.site_rail()
		# a row whose sidebar is gone is dropped on save, and an empty layer falls back to the base,
		# which already ends with Clinic Network: check the arrangement holds before patching
		self.assertEqual(
			before,
			[("Sidebar", "Outpatient", 0), ("Sidebar", "Healthcare", 0), ("Sidebar", "Diagnostics", 1)],
		)
		self.run_patch()
		after = self.site_rail()
		self.assertEqual(after[-1], (*ENTRY, 0))
		self.assertEqual(after[:-1], before, "the site's order and hidden entries changed")

		self.run_patch()
		self.assertEqual(self.site_rail(), after, "a second run changed the arrangement")

	def test_an_entry_the_site_hid_stays_hidden(self):
		self.arrange(
			[
				{"link_type": "Sidebar", "link_to": "Healthcare", "hidden": 0},
				{"link_type": ENTRY[0], "link_to": ENTRY[1], "hidden": 1},
			]
		)
		before = self.site_rail()
		self.run_patch()
		self.assertEqual(self.site_rail(), before)
		self.assertIn((*ENTRY, 1), before)

	def test_a_site_without_an_arrangement_is_left_alone(self):
		from frappe.desk.doctype.dock.dock import get_dock

		self.run_patch()
		self.assertIsNone(get_dock(HOST), "the patch created a site arrangement")
