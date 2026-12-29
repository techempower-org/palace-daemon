"""Import a module the tests can run without, so they fail on behaviour on a tree from before it.

``optional_module(name)`` is ``None`` only when ``name`` itself cannot be found. Any other import failure is raised:
a missing dependency of the module, and a ModuleNotFoundError that carries the module's own name but was raised
while the module, which does exist, was being imported.
"""

import importlib
import importlib.util


def optional_module(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        # exc.name alone cannot tell "no such file" from a module that exists and raised that error itself:
        # only a module that cannot be found at all may come back as None.
        if exc.name != name or importlib.util.find_spec(name) is not None:
            raise
        return None
