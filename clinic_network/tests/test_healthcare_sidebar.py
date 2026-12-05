"""Marley's Healthcare sidebar without Practitioner, Service Unit, Nursing and Reports (decided by a
person, 2026-12-04).

`patches.v2_0.hide_healthcare_sidebar_items` hides them in the site's layer, and `after_install`
runs the same function on a new site. The site's layer applies to every desk user, so clinic staff
of every kind lose these rows. Hiding a row is not a permission: the lists and reports still open
for whoever may read them.

The layer is saved as the sidebar editor saves it, the whole arrangement with these rows hidden in
place, so what the site adds later goes after Home rather than above it (review of 040, H1, M1).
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
HOME = ("Workspace", "Healthcare")
# rows that stay, for the clinic staff fixture (Healthcare Administrator, Physician, Nursing User)
KEPT = {
	HOME,
	("DocType", "Patient"),
	("DocType", "Patient Appointment"),
	("DocType", "Practitioner Availability"),
	("Section Break", "Masters"),
	("Section Break", "Records & History"),
	("Section Break", "Logs"),
}
# a link the site added itself
DOCS = {"type": "Link", "link_type": "URL", "url": "https://example.test/docs", "label": "Docs", "child": 0}


def identity(row) -> tuple[str, str]:
	if row.get("type") == "Section Break":
		return ("Section Break", row.get("label"))
	return (row.get("link_type"), row.get("link_to") or row.get("url"))


def key_of(row) -> str:
	from frappe.desk.doctype.sidebar.sidebar import item_key

	return item_key(row)


def base_rows() -> list[dict]:
	"""Marley's Healthcare sidebar as the app ships it."""
	from frappe.desk.doctype.sidebar.sidebar import get_module_base

	return [dict(row) for row in get_module_base(MODULE).rows]


def rendered(user: str) -> list[dict]:
	sidebar = as_user(user, lambda: get_module_sidebars().get(MODULE)) or {"items": []}
	return sidebar["items"]


def rendered_for(user: str) -> list[tuple[str, str]]:
	return [identity(item) for item in rendered(user)]


def site_layer():
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_customization

	return get_customization(MODULE, None)


def layer_rows(user: str | None = None) -> list[dict]:
	"""A layer's arrangement as the sidebar editor opens it, and sends it back on save."""
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import layer_arrangement

	clear_request_caches()
	return layer_arrangement(MODULE, user)


def site_arrangement() -> list[tuple[tuple[str, str], int]]:
	return [(identity(row), row["hidden"]) for row in layer_rows()]


def arrange(rows: list[dict]):
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import save_site_sidebar

	save_site_sidebar(MODULE, rows)
	clear_request_caches()


def add_docs_link():
	"""What Frappe does when something on the site needs a way in, such as a new workspace."""
	from frappe.desk.doctype.custom_sidebar.custom_sidebar import add_site_sidebar_item

	add_site_sidebar_item(MODULE, DOCS)
	clear_request_caches()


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

	def test_every_row_of_a_hidden_section_is_named(self):
		"""The section takes its rows with it; naming them keeps this list the decision as made, so a
		row Marley adds to Nursing or Reports is a decision too."""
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
		# each test from the same starting point (IntegrationTestCase rolls back only per class)
		frappe.db.savepoint("hc_sidebar_test")
		self.addCleanup(clear_request_caches)
		self.addCleanup(frappe.db.rollback, save_point="hc_sidebar_test")
		remove_site_layer()

	def test_clinic_staff_no_longer_get_them(self):
		before = rendered_for(self.f.A.staff)
		self.assertLessEqual(HIDDEN | KEPT, set(before), "the fixture can't see what is hidden")
		self.assertEqual(before[0], HOME)

		run_patch()
		after = rendered_for(self.f.A.staff)
		self.assertFalse(set(after) & HIDDEN)
		self.assertEqual(after, [row for row in before if row not in HIDDEN], "the rest moved")

	def test_the_layer_is_the_whole_arrangement_with_them_hidden_in_place(self):
		before = site_arrangement()

		run_patch()
		self.assertEqual(site_arrangement(), [(row, int(row in HIDDEN or hidden)) for row, hidden in before])

	def test_a_link_added_later_goes_after_home(self):
		"""A layer naming only the hidden rows would put them, and then the new row, above Home, and the
		module opens on its first row (review of 040, H1)."""
		run_patch()
		add_docs_link()
		after = rendered_for(self.f.A.staff)
		self.assertEqual(after[0], HOME)
		self.assertEqual(after[-1], identity(DOCS))

	def test_a_link_the_site_had_added_stays_after_home(self):
		"""A layer holding only added rows appends them; the patch must not turn it into an
		arrangement that puts them first (review of 040, H1)."""
		add_docs_link()
		self.assertEqual(rendered_for(self.f.A.staff)[-1], identity(DOCS))

		run_patch()
		after = rendered_for(self.f.A.staff)
		self.assertEqual(after[0], HOME)
		self.assertEqual(after[-1], identity(DOCS))

	def test_a_row_brought_back_keeps_its_place(self):
		"""A Workspace Manager un-hides Practitioner in the editor (review of 040, M1)."""
		run_patch()
		rows = layer_rows()
		for row in rows:
			if identity(row) == ("DocType", "Healthcare Practitioner"):
				row["hidden"] = 0
		arrange(rows)

		after = rendered_for(self.f.A.staff)
		self.assertEqual(after[0], HOME)
		self.assertEqual(
			after[after.index(("DocType", "Patient")) + 1], ("DocType", "Healthcare Practitioner")
		)

	def test_the_sites_own_arrangement_is_kept(self):
		"""Order, a hidden row, a label and an added link (review of 040, M4)."""
		rows = layer_rows()
		dashboard = next(row for row in rows if identity(row) == ("Dashboard", "Healthcare"))
		rows.remove(dashboard)
		rows.insert(0, dashboard)
		for row in rows:
			if identity(row) == ("DocType", "Patient Allergy"):
				row["hidden"] = 1
			if identity(row) == ("DocType", "Patient"):
				row["label"] = "Clients"
		arrange(rows)
		add_docs_link()
		expected = [(row, int(row in HIDDEN or hidden)) for row, hidden in site_arrangement()]
		self.assertIn((("DocType", "Patient Allergy"), 1), expected)
		self.assertEqual(expected[0], (("Dashboard", "Healthcare"), 0))

		run_patch()
		self.assertEqual(site_arrangement(), expected)
		labels = {identity(item): item["label"] for item in rendered(self.f.A.staff)}
		self.assertEqual(labels[("DocType", "Patient")], "Clients")
		self.assertIn(identity(DOCS), labels)

	def test_a_section_the_site_renamed_is_still_found(self):
		rows = layer_rows()
		for row in rows:
			if identity(row) == ("Section Break", "Reports"):
				row["label"] = "Analytics"
		arrange(rows)
		self.assertIn(("Section Break", "Analytics"), rendered_for(self.f.A.staff))

		run_patch()
		after = rendered_for(self.f.A.staff)
		self.assertNotIn(("Section Break", "Analytics"), after)
		self.assertIn(("Section Break", "Logs"), after)

	def test_a_row_the_site_put_in_a_hidden_section_goes_with_it(self):
		"""Otherwise it would show under the section above (review of 040, L2)."""
		rows = layer_rows()
		allergy = next(row for row in rows if identity(row) == ("DocType", "Patient Allergy"))
		rows.remove(allergy)
		reports = [identity(row) for row in rows].index(("Report", "Diagnosis Trends"))
		rows.insert(reports + 1, allergy)
		arrange(rows)
		self.assertIn(("DocType", "Patient Allergy"), rendered_for(self.f.A.staff))

		run_patch()
		self.assertNotIn(("DocType", "Patient Allergy"), rendered_for(self.f.A.staff))

	def test_a_second_run_changes_nothing(self):
		run_patch()
		arrangement = site_arrangement()
		modified = frappe.db.get_value("Custom Sidebar", site_layer().name, "modified")

		run_patch()
		self.assertEqual(site_arrangement(), arrangement)
		self.assertEqual(frappe.db.get_value("Custom Sidebar", site_layer().name, "modified"), modified)

	def test_a_users_own_layer_is_theirs(self):
		"""Nothing here writes a user's layer, as with the rail (`desk.add_to_site_dock`): what a user
		arranged in their Healthcare sidebar stays as they left it. What the site's layer hides reaches
		them as Frappe composes the layers: on the pinned Frappe a user's layer is the whole arrangement,
		so it keeps showing the rows; from Frappe v16.63 it holds only the user's own changes, so they
		lose the rows like everyone else."""
		from frappe.desk.doctype.custom_sidebar.custom_sidebar import (
			get_customization,
			save_sidebar_customization,
		)

		staff = self.f.A.staff
		allergy = ("DocType", "Patient Allergy")
		rows = as_user(staff, lambda: layer_rows(staff))
		for row in rows:
			if identity(row) == allergy:
				row["hidden"] = 1
		as_user(staff, lambda: save_sidebar_customization(MODULE, rows))
		self.assertNotIn(allergy, rendered_for(staff))
		layer = as_user(staff, lambda: get_customization(MODULE, staff))
		stored = frappe.get_doc("Custom Sidebar", layer.name).as_dict()

		run_patch()
		self.assertEqual(frappe.get_doc("Custom Sidebar", layer.name).as_dict(), stored)
		self.assertNotIn(allergy, rendered_for(staff))
		self.assertIn(("DocType", "Patient"), rendered_for(staff))
