"""The two ways in (the repo as a Git install, the package folder as a copy) stay the same plugin."""
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_both_manifests_and_every_version_agree():
    top = (ROOT / "plugin.yaml").read_text()
    assert top == (ROOT / "keryx_stream" / "plugin.yaml").read_text()
    from keryx_stream.version import __version__
    assert re.search(r"^version: (.+)$", top, re.M).group(1) == __version__
    assert re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.M).group(1) == __version__


def test_the_repo_root_loads_as_hermes_loads_it():
    name = "hermes_plugins_test_keryx"
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        assert module.register.__module__ == f"{name}.keryx_stream"
    finally:
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            del sys.modules[key]
