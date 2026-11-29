"""Autodiscovery, so parallel work never edits a shared registry file.

- Every module in app.api (recursively) that defines `router` is mounted under /api/v1.
- Every module in app.handlers is imported, which registers its job handlers (@handler),
  periodic jobs (@periodic) and event subscribers (@on).
"""

import importlib
import pkgutil
from types import ModuleType


def import_submodules(package_name: str) -> list[ModuleType]:
    package = importlib.import_module(package_name)
    modules = []
    for info in pkgutil.walk_packages(package.__path__, prefix=f"{package_name}."):
        modules.append(importlib.import_module(info.name))
    return modules


def load_handlers() -> None:
    import_submodules("app.handlers")
