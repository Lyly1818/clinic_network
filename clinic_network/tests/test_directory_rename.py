"""Renaming a record the directory watches (specs/045-directory-rename-cache).

Frappe calls `after_rename` handlers as handler(doc, method, old, new, merge); the directory's cache
drop took only (doc, method), so renaming a Healthcare Practitioner or a User failed with TypeError.
Synthetic data only.
"""

import inspect
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from clinic_network.tests.test_directory import (
	CONSENT,
	DirectoryCase,
	directory,
	practitioner,
	provider_names,
	set_listing,
)

# Events Frappe runs with (doc, method) only. A handler on one of them may also be `f(doc)`.
NO_ARGUMENTS = {
	"before_insert",
	"after_insert",
	"before_validate",
	"validate",
	"before_save",
	"on_update",
	"on_change",
	"before_submit",
	"on_submit",
	"before_cancel",
	"on_cancel",
	"before_update_after_submit",
	"on_update_after_submit",
	"on_trash",
	"after_delete",
	"onload",
}
# Events Frappe and ERPNext run with arguments after (doc, method): (positional count, keyword names),
# from their run_method call sites at the pinned versions (review L1 of specs/045 lists them).
EXTRA_ARGUMENTS = {
	"before_rename": (3, ()),  # old, new, merge (frappe/model/rename_doc.py)
	"after_rename": (3, ()),
	"before_print": (1, ()),  # print_settings (www/printview.py)
	"before_export": (1, ()),  # doc_export (modules/export_file.py, studio/export.py, ...)
	"before_mapping": (2, ()),  # source_doc, table_maps (model/mapper.py)
	"after_mapping": (1, ()),  # source_doc
	"validate_share": (1, ()),  # the DocShare (core/doctype/docshare/docshare.py)
	"notify_communication": (1, ()),  # core/doctype/communication/communication.py
	"handle_hold_time": (1, ()),
	"on_recurring": (0, ("reference_doc", "auto_repeat_doc")),  # automation/.../auto_repeat.py
	"update_produced_pending_qty": (2, ()),  # erpnext work_order.py
	"update_disassembled_qty": (2, ()),  # erpnext stock_entry.py
}


def takes_event_arguments(fn, event: str) -> bool:
	"""Whether `fn` accepts what Frappe passes for `event`. Any other event is a controller method a
	client can call through run_doc_method with keyword arguments of its choice: the handler must take
	*args and **kwargs."""
	signature = inspect.signature(fn)
	doc = object()
	try:
		if event in NO_ARGUMENTS:
			try:
				signature.bind(doc, event)
			except TypeError:
				signature.bind(doc)  # Frappe calls f(doc) when f takes no method argument
		elif event in EXTRA_ARGUMENTS:
			count, keywords = EXTRA_ARGUMENTS[event]
			signature.bind(doc, event, *([None] * count), **dict.fromkeys(keywords))
		else:
			kinds = {p.kind for p in signature.parameters.values()}
			return {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD} <= kinds
	except TypeError:
		return False
	return True


class TestHandlersTakeEventArguments(IntegrationTestCase):
	"""US2 of spec 045: no clinic_network doc_events handler fails the way clear_cache did."""

	def test_every_handler_accepts_what_frappe_passes(self):
		doc_events = frappe.get_hooks("doc_events", app_name="clinic_network")
		refused = []
		for doctype, events in doc_events.items():
			for event, handlers in events.items():
				for handler in handlers if isinstance(handlers, list) else [handlers]:
					fn = frappe.get_attr(handler)
					if not takes_event_arguments(fn, event):
						refused.append(f"{doctype} {event}: {handler}{inspect.signature(fn)}")
		self.assertEqual(refused, [])

	def test_the_check_itself(self):
		def old_clear_cache(doc=None, method=None):
			pass

		def doc_only(doc):
			pass

		def open_ended(doc, method=None, *args, **kwargs):
			pass

		self.assertFalse(takes_event_arguments(old_clear_cache, "after_rename"))
		self.assertTrue(takes_event_arguments(open_ended, "after_rename"))
		self.assertTrue(takes_event_arguments(doc_only, "validate"))
		self.assertFalse(takes_event_arguments(old_clear_cache, "on_recurring"))
		self.assertTrue(takes_event_arguments(open_ended, "on_recurring"))
		self.assertFalse(takes_event_arguments(old_clear_cache, "some_controller_method"))
		self.assertTrue(takes_event_arguments(open_ended, "some_controller_method"))


class TestGenerationSurvivesClear(DirectoryCase):
	"""Review M1 of spec 045: frappe.clear_cache() keeps the generation counter, so a generation is
	never reused; it still drops the cached value."""

	def test_clear_cache_keeps_the_counter(self):
		self.assertIn(
			directory().GENERATION_KEY, frappe.get_hooks("persistent_cache_keys", app_name="clinic_network")
		)
		directory().clear_cache()  # the counter exists
		directory().public_entries()  # and a value is cached
		before = directory()._generation()
		self.assertGreater(before, 0)
		frappe.clear_cache()
		self.assertEqual(directory()._generation(), before)
		self.assertIsNone(directory()._cached_for(before))

	def test_clear_cache_keeps_the_guest_rate_limit(self):
		key = "rl:clinic_network.directory.reads:test-045"
		frappe.cache.set_value(key, 7, expires_in_sec=60)
		self.addCleanup(frappe.cache.delete_value, key)
		frappe.clear_cache()
		self.assertEqual(frappe.cache.get_value(key), 7)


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
		through a spy and the counter (which rename_doc's frappe.clear_cache() keeps)."""
		before = directory()._generation()
		with patch.object(directory(), "_invalidate", wraps=directory()._invalidate) as invalidate:
			rename()
			invalidate.assert_called_once_with()  # now
			self.assertGreater(directory()._generation(), before)
			self.assertIn(invalidate, list(frappe.db.after_commit._functions))
			self.assertIn(invalidate, list(frappe.db.after_rollback._functions))

	def test_renaming_a_listed_practitioner(self):
		old, _user = self.listed_practitioner("Directory Rename Practitioner")
		new = f"{old}-RENAMED"
		self.assert_invalidated_by(
			lambda: frappe.rename_doc("Healthcare Practitioner", old, new, rebuild_search=False)
		)
		self.assertEqual(frappe.db.count(CONSENT, {"practitioner": new, "status": "Given"}), 1)
		self.assertIn("Directory Rename Practitioner", provider_names(directory().public_entries()))

	def test_renaming_a_listed_practitioners_user(self):
		name, old = self.listed_practitioner("Directory Rename User")
		new = f"dir-renamed-{frappe.generate_hash(length=6)}@practitioners.test"
		self.assert_invalidated_by(lambda: frappe.rename_doc("User", old, new, rebuild_search=False))
		# the links follow the rename, so the consent still covers the listed provider
		self.assertEqual(frappe.db.get_value("Healthcare Practitioner", name, "user_id"), new)
		self.assertEqual(frappe.db.get_value(CONSENT, {"practitioner": name, "status": "Given"}, "user"), new)
		self.assertIn("Directory Rename User", provider_names(directory().public_entries()))
