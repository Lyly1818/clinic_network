"""hooks_parts merge rules. Pure Python: runs under `bench run-tests` and plain `python -m unittest`."""

import unittest

from clinic_network.hooks_parts import _combine


class TestHooksPartsMerge(unittest.TestCase):
	def test_lists_concatenate(self):
		self.assertEqual(_combine("k", ["a"], ["b"]), ["a", "b"])

	def test_strings_become_a_list(self):
		self.assertEqual(_combine("k", "a", ["b"]), ["a", "b"])
		self.assertEqual(_combine("k", "a", "b"), ["a", "b"])

	def test_dicts_merge_recursively(self):
		current = {"*": {"before_insert": "a.stamp"}, "Patient": {"validate": ["a.check"]}}
		new = {"*": {"before_insert": "b.stamp", "validate": "b.block"}}
		self.assertEqual(
			_combine("doc_events", current, new),
			{
				"*": {"before_insert": ["a.stamp", "b.stamp"], "validate": "b.block"},
				"Patient": {"validate": ["a.check"]},
			},
		)

	def test_first_definition_is_kept_as_is(self):
		self.assertEqual(_combine("k", None, {"x": 1}), {"x": 1})

	def test_unmergeable_clash_raises(self):
		with self.assertRaises(ValueError):
			_combine("export_python_type_annotations", True, True)
		with self.assertRaises(ValueError):
			_combine("doc_events", {"*": {}}, ["x"])


if __name__ == "__main__":
	unittest.main()
