"""Renaming a record the directory watches (specs/045-directory-rename-cache).

Frappe calls `after_rename` handlers as handler(doc, method, old, new, merge); the directory's cache
drop took only (doc, method), so renaming a Healthcare Practitioner or a User failed with TypeError.
Synthetic data only.
"""

import inspect
from unittest.mock import patch

import frappe

from clinic_network.tests.test_directory import (
	CONSENT,
	DirectoryCase,
	directory,
	practitioner,
	provider_names,
	set_listing,
)

# Events Frappe runs with arguments after (doc, method), and how many: its run_method call sites
# (frappe/model/rename_doc.py, www/printview.py, model/mapper.py, modules/export_file.py,
# core/doctype/docshare/docshare.py). A handler registered on one of them must accept them.
EXTRA_ARGUMENTS = {
	"before_rename": 3,  # old, new, merge
	"after_rename": 3,
	"before_print": 1,  # print_settings
	"before_export": 1,  # doc_export
	"before_mapping": 2,  # source_doc, table_maps
	"after_mapping": 1,  # source_doc
	"validate_share": 1,  # the DocShare
}


class TestHandlersTakeEventArguments(DirectoryCase):
	def test_every_handler_accepts_what_frappe_passes(self):
		doc_events = frappe.get_hooks("doc_events", app_name="clinic_network")
		refused = []
		for doctype, events in doc_events.items():
			for event, handlers in events.items():
				extra = EXTRA_ARGUMENTS.get(event, 0)
				for handler in handlers if isinstance(handlers, list) else [handlers]:
					signature = inspect.signature(frappe.get_attr(handler))
					try:
						signature.bind(object(), event, *([None] * extra))
					except TypeError:
						refused.append(f"{doctype} {event}: {handler}{signature}")
		self.assertEqual(refused, [])


class TestRename(DirectoryCase):
	"""US1 of spec 045: a rename succeeds and drops the directory cache, now and after commit."""

	def listed_practitioner(self, first_name: str) -> tuple[str, str]:
		"""A consenting, listed practitioner of Clinic A; returns (practitioner, their user)."""
		a = self.f.A
		name = practitioner(first_name, a.company, department=self.dept, status="Active")
		set_listing(a.company, "Rename Clinic", [(name, 1)])
		self.assertIn(first_name, provider_names(directory().public_entries()))  # warm cache
		return name, frappe.db.get_value("Healthcare Practitioner", name, "user_id")

	def assert_invalidated_by(self, rename):
		"""The contract's rule: invalidate now, and again after commit and after rollback. Watched
		through a spy: rename_doc ends with frappe.clear_cache(), which drops every key of the site
		(the generation counter too), so the counter's value can't show the handler ran."""
		with patch.object(directory(), "_invalidate", wraps=directory()._invalidate) as invalidate:
			rename()
			invalidate.assert_called_once_with()  # now
			self.assertIn(invalidate, list(frappe.db.after_commit._functions))
			self.assertIn(invalidate, list(frappe.db.after_rollback._functions))

	def test_renaming_a_listed_practitioner(self):
		old, _user = self.listed_practitioner("Directory Rename Practitioner")
		new = f"{old}-RENAMED"
		self.assert_invalidated_by(lambda: frappe.rename_doc("Healthcare Practitioner", old, new))
		self.assertEqual(frappe.db.count(CONSENT, {"practitioner": new, "status": "Given"}), 1)
		self.assertIn("Directory Rename Practitioner", provider_names(directory().public_entries()))

	def test_renaming_a_listed_practitioners_user(self):
		name, old = self.listed_practitioner("Directory Rename User")
		new = f"dir-renamed-{frappe.generate_hash(length=6)}@practitioners.test"
		self.assert_invalidated_by(lambda: frappe.rename_doc("User", old, new))
		# the links follow the rename, so the consent still covers the listed provider
		self.assertEqual(frappe.db.get_value("Healthcare Practitioner", name, "user_id"), new)
		self.assertEqual(frappe.db.get_value(CONSENT, {"practitioner": name, "status": "Given"}, "user"), new)
		self.assertIn("Directory Rename User", provider_names(directory().public_entries()))
