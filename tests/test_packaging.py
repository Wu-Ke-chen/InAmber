"""pyproject.toml, the package for PyPI ("pip install inamber"): it must agree with the rest of the project."""
import os
import re
import subprocess
import sys
import tomllib
import unittest

from common import PROJECT


class TestPyproject(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(PROJECT, "pyproject.toml"), "rb") as f:
            self.project = tomllib.load(f)["project"]

    def test_the_dependencies_start_at_the_versions_of_requirements_txt(self):
        # The bundled runtime is built from requirements.txt, whose hashes pyproject.toml cannot hold: a pip install
        # gets the same packages, in those versions or newer ones. Raise a version in both files together.
        with open(os.path.join(PROJECT, "requirements.txt"), encoding="utf-8") as f:
            pinned = re.findall(r"^([A-Za-z0-9._-]+)==([^\s\\]+)", f.read(), re.MULTILINE)
        self.assertNotEqual(pinned, [])
        self.assertEqual(sorted(self.project["dependencies"]), sorted(f"{name}>={version}" for name, version in pinned))


class TestTheCommand(unittest.TestCase):
    def test_without_tkinter_it_says_what_to_install(self):
        # pip cannot install tkinter, and the inamber command ended in a traceback from deep inside the imports.
        code = "import sys; sys.modules['tkinter'] = None; from inamber.__main__ import main; main()"
        result = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True,
                                timeout=60, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("sudo apt install python3-tk", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
