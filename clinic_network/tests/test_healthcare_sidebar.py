"""Marley's Healthcare sidebar without Practitioner, Service Unit, Nursing and Reports (decided by a
person, 2026-12-04).

`patches.v2_0.hide_healthcare_sidebar_items` hides them in the site's layer, and `after_install`
runs the same function on a new site. The site's layer applies to every desk user, so clinic staff
of every kind lose these rows. Hiding a row is not a permission: the lists and reports still open
for whoever may read them, by URL, search or the Healthcare home's shortcuts.
"""

from pathlib import Path

import frappe
from frappe.boot import get_module_sidebars
from frappe.tests import IntegrationTestCase

from clinic_network.tests.fixtures import make_two_clinics
from clinic_network.tests.test_desk_navigation import as_user, clear_request_caches

MODULE = "Healthcare"
SECTIONS = {("Section Break", "Nursing"), ("Section Break", "Reports")}
LINKS = {
	("DocType", "Healthcare Practitioner"),
	("DocType", "Healthcare Service Unit"),
	("DocType", "Nursing Task"),
	("Report", "Patient Appointment Analytics"),
	("Report", "Lab Test Report"),
	("Report", "Diagnosis Trends"),
}
HIDDEN = SECTIONS | LINKS
# rows that stay, for the clinic staff fixture (Healthcare Administrator, Physician, Nursing User)
KEPT = {
	("Workspace", "Healthcare"),
	("DocType", "Patient"),
	("DocType", "Patient Appointment"),
	("DocType", "Practitioner Availability"),
	("Section Break", "Masters"),
	("Section Break", "Records & History"),
	("Section Break", "Logs"),
}


def identity(row) -> tuple[str, str]:
	if row.get("type") == "Section Break":
		return ("Section Break", row.get("label"))
	return (row.get("link_type"), row.get("link_to"))


def base_rows() -> list[dict]:
	"""Marley's Healthcare sidebar as the app ships it."""
	from frappe.desk.doctype.sidebar.sidebar import get_module_base

	return [dict(row) for row in get_module_base(MODULE).rows]


def rendered_for(user: str) -> list[tuple[str, str]]:
	sidebar = as_user(user, lambda: get_module_sidebars().get(MODULE)) or {"items": []}
	return [identity(item) for item in sidebar["items"]]


def site_layer():
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_customization

	return get_customization(MODULE, None)


def key_of(row) -> str:
	from frappe.desk.doctype.sidebar.sidebar import item_key

	return item_key(row)


def stored_rows() -> list[tuple[str, int]]:
	"""The site's layer as stored: each row's key, which names a section by Marley's label even
	when the row stores no label of its own, and whether it hides the row."""
	layer = site_layer()
	if not layer:
		return []
	layer = frappe.get_doc("Custom Sidebar", layer.name)
	return [(key_of(row), row.hidden) for row in layer.sidebar_items]


def site_arrangement() -> list[tuple[tuple[str, str], int]]:
	"""The site's layer as the sidebar editor opens it: every row, hidden ones included."""
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import layer_arrangement

	clear_request_caches()
	return [(identity(row), row["hidden"]) for row in layer_arrangement(MODULE, None)]


def remove_site_layer():
	layer = site_layer()
	if layer:
		frappe.delete_doc("Custom Sidebar", layer.name, force=True, ignore_permissions=True)
	clear_request_caches()


def run_patch():
	from clinic_network.patches.v2_0.hide_healthcare_sidebar_items import execute

	execute()
	clear_request_caches()


class TestHiddenRowsAreMarleys(IntegrationTestCase):
	def test_every_row_to_hide_is_in_marleys_sidebar(self):
		"""A row Marley renames or drops would otherwise be skipped without a word."""
		self.assertLessEqual(HIDDEN, {identity(row) for row in base_rows()})

	def test_every_row_of_a_hidden_section_is_hidden(self):
		"""A row Marley adds to Nursing or Reports needs a decision: it would otherwise show without
		its heading, under the section above."""
		section = None
		for row in base_rows():
			if row.get("type") == "Section Break":
				section = identity(row)
			elif row.get("child") and section in SECTIONS:
				self.assertIn(identity(row), LINKS, f"{identity(row)} is under {section[1]}")

	def test_installing_hides_them(self):
		"""Installing an app marks its patches as done without running them."""
		value = frappe.get_hooks("after_install", app_name="clinic_network")
		self.assertIn("clinic_network.desk.hide_healthcare_sidebar_items", value)

	def test_the_patch_is_registered(self):
		lines = Path(frappe.get_app_path("clinic_network", "patches.txt")).read_text().splitlines()
		self.assertIn("clinic_network.patches.v2_0.hide_healthcare_sidebar_items", lines)


class TestHideHealthcareSidebarItems(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.f = make_two_clinics()

	def setUp(self):
		# rolled back in tearDown
		remove_site_layer()

	def tearDown(self):
		frappe.db.rollback()
		clear_request_caches()

	def arrange(self, rows: list[dict]):
		from frappe.desk.doctype.custom_sidebar.custom_sidebar import save_site_sidebar

		save_site_sidebar(MODULE, rows)
		clear_request_caches()

	def test_clinic_staff_no_longer_get_them(self):
		before = rendered_for(self.f.A.staff)
		self.assertLessEqual(HIDDEN | KEPT, set(before), "the fixture can't see what is hidden")

		run_patch()
		after = rendered_for(self.f.A.staff)
		self.assertFalse(set(after) & HIDDEN)
		self.assertEqual(after, [row for row in before if row not in HIDDEN], "the rest moved")

	def test_a_site_without_a_layer_gets_only_the_hidden_rows(self):
		"""A layer names only what it changes, so Marley's order, and any row Marley adds later,
		still reach the site."""
		run_patch()
		hidden_keys = {key_of(row) for row in base_rows() if identity(row) in HIDDEN}
		self.assertEqual(len(hidden_keys), len(HIDDEN))
		self.assertEqual({key for key, _hidden in stored_rows()}, hidden_keys)
		self.assertEqual({hidden for _row, hidden in stored_rows()}, {1})

	def test_the_sites_own_arrangement_is_kept(self):
		arrangement = site_arrangement()
		self.assertEqual(
			arrangement[:2], [(("Workspace", "Healthcare"), 0), (("Dashboard", "Healthcare"), 0)]
		)
		# the site put its Dashboard first and hid Patient Allergy
		rows = [row for row in layer_rows() if identity(row) != ("Dashboard", "Healthcare")]
		dashboard = next(row for row in layer_rows() if identity(row) == ("Dashboard", "Healthcare"))
		rows.insert(0, dashboard)
		for row in rows:
			if identity(row) == ("DocType", "Patient Allergy"):
				row["hidden"] = 1
		self.arrange(rows)
		expected = [(row, 1 if row in HIDDEN else hidden) for row, hidden in site_arrangement()]
		self.assertIn((("DocType", "Patient Allergy"), 1), expected)

		run_patch()
		self.assertEqual(site_arrangement(), expected)

	def test_a_section_the_site_renamed_is_still_found(self):
		rows = layer_rows()
		for row in rows:
			if identity(row) == ("Section Break", "Reports"):
				row["label"] = "Analytics"
		self.arrange(rows)
		self.assertIn(("Section Break", "Analytics"), rendered_for(self.f.A.staff))

		run_patch()
		self.assertNotIn(("Section Break", "Analytics"), rendered_for(self.f.A.staff))

	def test_a_second_run_changes_nothing(self):
		run_patch()
		stored = stored_rows()
		modified = frappe.db.get_value("Custom Sidebar", site_layer().name, "modified")

		run_patch()
		self.assertEqual(stored_rows(), stored)
		self.assertEqual(frappe.db.get_value("Custom Sidebar", site_layer().name, "modified"), modified)

	def test_a_users_own_layer_is_theirs(self):
		"""Nothing here writes a user's layer, as with the rail (`desk.add_to_site_dock`)."""
		from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_customization

		run_patch()
		self.assertIsNone(get_customization(MODULE, self.f.A.staff))


def layer_rows() -> list[dict]:
	"""The site's arrangement as the sidebar editor would send it back on save."""
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import layer_arrangement

	clear_request_caches()
	return layer_arrangement(MODULE, None)
