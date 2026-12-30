"""tests/_optional_import.py: only a module that cannot be found at all is optional."""

import os
import sys
import tempfile
import unittest
import uuid

from tests._optional_import import optional_module


class TestOptionalModule(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        sys.path.insert(0, self.dir)
        self.addCleanup(sys.path.remove, self.dir)
        self.name = "optional_probe_" + uuid.uuid4().hex[:12]
        self.addCleanup(sys.modules.pop, self.name, None)

    def _module(self, body):
        with open(os.path.join(self.dir, self.name + ".py"), "w") as f:
            f.write(body)

    def test_a_missing_module_is_none(self):
        self.assertIsNone(optional_module(self.name))

    def test_a_present_module_is_imported(self):
        self._module("VALUE = 1\n")
        self.assertEqual(optional_module(self.name).VALUE, 1)

    def test_a_missing_dependency_is_raised(self):
        missing = "absent_dependency_" + uuid.uuid4().hex[:12]
        self._module(f"import {missing}\n")
        with self.assertRaises(ModuleNotFoundError) as cm:
            optional_module(self.name)
        self.assertEqual(cm.exception.name, missing)

    def test_its_own_name_raised_from_inside_the_module_is_raised(self):
        # The case exc.name alone lets through: the module exists, and its import raised an error with its name.
        self._module(f"raise ModuleNotFoundError('inside', name={self.name!r})\n")
        with self.assertRaises(ModuleNotFoundError):
            optional_module(self.name)


if __name__ == "__main__":
    unittest.main()
