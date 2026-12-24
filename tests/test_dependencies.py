"""The manifest, the imports and the README must agree on what this plugin needs. No network, no install.

A rig's interpreter holds every package OctoPrint brings, so the suite stays green while the plugin imports
something `setup.py` never declared. These tests read the files instead. They check names, never versions, and see
imports inside functions too. They see packages, not programs or plugins the code talks to at run time.
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "octoprint_mqttchambertemperature"
# Imported and never declared. import name: reason.
PROVIDED_BY_THE_HOST = {
    "octoprint": "the host itself: a plugin runs inside OctoPrint and must never install it",
}


def _name(text):
    return re.split(r"[\s<>=!~;\[]", text.strip(), maxsplit=1)[0].lower().replace("_", "-")


def runtime_files():
    return sorted((ROOT / PACKAGE).rglob("*.py"))


def outside_imports():
    """The name of each outside package the plugin imports, with one file that does."""
    found = {}
    for path in runtime_files():
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                tops = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                tops = [node.module.split(".")[0]]
            else:
                continue
            for top in tops:
                if top not in sys.stdlib_module_names and top != PACKAGE:
                    found.setdefault(_name(top), path.name)
    return found


def setup_tree():
    return ast.parse((ROOT / "setup.py").read_text())


def declared():
    value = next(n.value for n in ast.walk(setup_tree()) if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "plugin_requires" for t in n.targets))  # fmt: skip
    return {_name(item) for item in ast.literal_eval(value)}


def readme_dependencies():
    """The text of the README's Dependencies section, or an empty text when it has none."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    found = re.search(r"^## Dependencies\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return found.group(1).lower().replace("_", "-") if found else ""


def test_the_reader_sees_the_plugin():
    # de-vacuum: with no files or no imports found, the checks below would pass on nothing
    assert runtime_files()
    assert "octoprint" in outside_imports()
    assert declared()


def test_the_declared_list_reaches_setup():
    calls = [n for n in ast.walk(setup_tree()) if isinstance(n, ast.Call)
             and getattr(n.func, "attr", None) == "create_plugin_setup_parameters"]  # fmt: skip
    assert len(calls) == 1
    assert [ast.unparse(k.value) for k in calls[0].keywords if k.arg == "requires"] == ["plugin_requires"]


def test_every_outside_import_is_declared():
    missing = {name: where for name, where in outside_imports().items()
               if name not in PROVIDED_BY_THE_HOST and name not in declared()}  # fmt: skip
    assert missing == {}, "imported by the plugin and not in setup.py's plugin_requires"


def test_nothing_declared_is_unused():
    assert declared() - set(outside_imports()) == set()


def test_the_host_allowance_is_still_true():
    for name, reason in PROVIDED_BY_THE_HOST.items():
        assert reason
        assert name in outside_imports()
        assert name not in declared()


def test_the_readme_names_each_runtime_package():
    section = readme_dependencies()
    assert section, "README.md has no '## Dependencies' section"
    named = sorted(set(outside_imports()) | declared())
    assert [n for n in named if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n), section)] == []
