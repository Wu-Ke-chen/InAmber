"""The layering of inamber/: a module may only import modules of strictly lower layers."""

# Dynamic imports (importlib, __import__) are not checked.
# Neither is a submodule reached as an attribute after `import inamber[.<module>]` (inamber.gui.x).
# The sources are only parsed. There is no `from common import ...` either, because common imports inamber: an
# upward import that closes a cycle would then break the loading of this file, before the test could name that import.
import ast
import tempfile
import unittest
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1] / "inamber"

# __init__ is -1: every module may import it and it may import none, because importing any submodule runs it first.
LAYERS = {
    "__init__": -1,
    "chooser": 0,  # a program of its own: it imports nothing of the package
    "file_utils": 0,
    "config": 1,
    "sites": 2,
    "system": 2,
    "cookies": 3,
    "dependencies": 3,
    "downloader": 4,
    "translations": 4,
    "gui": 5,
    "__main__": 6,
}


def imported_modules(node, pkg_dir):
    """The inamber modules an import statement names; the package itself counts as "__init__"."""
    if isinstance(node, ast.Import):
        dotted = [alias.name.split(".") for alias in node.names]
        return [parts[1] if len(parts) > 1 else "__init__" for parts in dotted if parts[0] == "inamber"]
    parts = node.module.split(".") if node.module else []
    if node.level == 0:
        if parts[0] != "inamber":
            return []
        parts = parts[1:]
    if parts:
        return parts[:1]
    # "from . import x" imports the module x if there is such a file, else a name from __init__ (like __version__).
    return [alias.name if (pkg_dir / f"{alias.name}.py").is_file() else "__init__" for alias in node.names]


def import_problems(pkg_dir):
    """Rule 1: every internal import goes to a strictly lower layer, wherever in the file it stands."""
    problems = []
    for path in sorted(pkg_dir.glob("*.py")):
        importer = path.stem
        if importer not in LAYERS:
            continue  # table_problems() reports it
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for target in imported_modules(node, pkg_dir):
                if target in LAYERS and LAYERS[target] >= LAYERS[importer]:
                    problems.append(
                        f"{pkg_dir.name}/{path.name}:{node.lineno}: {importer} (layer {LAYERS[importer]}) imports "
                        f"{target} (layer {LAYERS[target]}), but only lower layers may be imported. Move the shared "
                        "part into a lower layer, or have the caller pass it in as a parameter; to change LAYERS "
                        "itself, tell the user first."
                    )
    return problems


def table_problems(pkg_dir):
    """Rule 2: LAYERS and the folder match. It also keeps a wrong path, with nothing to scan, from passing."""
    modules = {path.stem for path in pkg_dir.glob("*.py")}
    problems = [
        f"{pkg_dir.name}/{name}.py is not in LAYERS: a new module first needs a row appended to LAYERS."
        for name in sorted(modules - LAYERS.keys())
    ]
    problems += [
        f"LAYERS lists {name}, but there is no {pkg_dir.name}/{name}.py: deleting or renaming a module "
        "means updating LAYERS too."
        for name in sorted(LAYERS.keys() - modules)
    ]
    problems += [
        f"{path.relative_to(pkg_dir.parent)} is in a subfolder: this test only covers a flat package, "
        "so extend the test first."
        for path in sorted(pkg_dir.rglob("*.py"))
        if path.parent != pkg_dir
    ]
    return problems


class TestLayering(unittest.TestCase):
    def package(self, files):
        """A throw-away package folder with a <name>.py for each item of *files*."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, source in files.items():
            Path(tmp.name, f"{name}.py").write_text(source, encoding="utf-8")
        return Path(tmp.name)

    def test_the_package_follows_the_layers(self):
        problems = import_problems(PKG_DIR) + table_problems(PKG_DIR)
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_an_upward_import_is_reported(self):
        problems = import_problems(self.package({"file_utils": "from . import gui\n", "gui": ""}))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("file_utils.py:1: file_utils (layer 0) imports gui (layer 5)", problems[0])

    def test_a_module_missing_from_the_table_is_reported(self):
        problems = table_problems(self.package(dict.fromkeys([*LAYERS, "newcomer"], "")))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("newcomer.py is not in LAYERS", problems[0])

    def test_each_form_of_import_is_judged_by_layer(self):
        # ({module: source} to write, problems expected). "from <package> import m" only means module m if m.py exists.
        cases = [
            ({"file_utils": "import inamber.gui"}, 1),
            ({"file_utils": "from inamber import gui", "gui": ""}, 1),
            ({"file_utils": "from inamber.gui import x"}, 1),
            ({"file_utils": "from . import gui as g", "gui": ""}, 1),
            ({"file_utils": "from .gui import x"}, 1),
            ({"file_utils": "def f():\n    from . import gui", "gui": ""}, 1),
            ({"file_utils": "if TYPE_CHECKING:\n    from . import gui", "gui": ""}, 1),
            ({"sites": "from . import system", "system": ""}, 1),  # the same layer
            ({"gui": "from . import config", "config": ""}, 0),  # downward
            ({"file_utils": "from . import __version__"}, 0),  # a name from __init__, not a module
            ({"file_utils": "import inamber"}, 0),
            ({"file_utils": "import os"}, 0),
        ]
        for files, expected in cases:
            with self.subTest(files=files):
                problems = import_problems(self.package(files))
                self.assertEqual(len(problems), expected, problems)


if __name__ == "__main__":
    unittest.main()
