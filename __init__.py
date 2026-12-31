"""The repo is the plugin: ``hermes plugins install CocaKova/keryx-stream``.

Hermes keeps a Git install up to date only when the plugin sits at the top of its repo (a
subfolder install loses its ``.git``), so this loads the package next to it. The code is in
``keryx_stream/``; ``plugin.yaml`` here is a copy of the one there (tests/test_layout.py).
"""
if __package__:  # loaded by Hermes; pytest also imports this file, with no package to look in
    from .keryx_stream import register  # noqa: F401
