"""A method an extend_doctype_class mixin overrides keeps upstream's whitelist: Frappe resolves
document methods on the extended class, so an unwhitelisted override refuses every desk call
(PR #50 review M2: Subscription.process lost "Fetch Subscription Updates")."""

import frappe
from frappe.model.base_document import get_controller
from frappe.tests import IntegrationTestCase


class TestExtendedClasses(IntegrationTestCase):
	def test_overrides_of_whitelisted_methods_are_whitelisted(self):
		checked = 0
		for doctype, paths in frappe.get_hooks("extend_doctype_class", app_name="clinic_network").items():
			controller = get_controller(doctype)
			for path in paths if isinstance(paths, list) else [paths]:
				mixin = frappe.get_attr(path)
				mro = controller.__mro__
				later = mro[mro.index(mixin) + 1 :]
				for name, fn in vars(mixin).items():
					if not callable(fn):
						continue
					upstream = next((vars(c)[name] for c in later if name in vars(c)), None)
					if upstream in frappe.whitelisted:
						checked += 1
						with self.subTest(doctype=doctype, method=name):
							self.assertIn(fn, frappe.whitelisted)
		self.assertGreater(checked, 0)
