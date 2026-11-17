import importlib
import pkgutil

import personal_agent


def test_all_modules_import():
    for mod in pkgutil.walk_packages(personal_agent.__path__, "personal_agent."):
        importlib.import_module(mod.name)
