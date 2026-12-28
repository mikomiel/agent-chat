"""Repository-wide pytest guards; human-only sensitive path.

Defense-in-depth against static or dynamic `pytest_plugins` registration in collected modules.
In-process Python cannot sandbox arbitrary import-time code, so the CI policy boundary also runs
the human-only policy suites in a separate process before collecting `tests/agent_chat/`.
"""

from __future__ import annotations

from types import ModuleType

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Refuse static or dynamic `pytest_plugins` registration in any collected module."""
    pm = config.pluginmanager
    if getattr(pm.consider_module, "_agent_chat_guarded", False):
        return

    def guarded_consider_module(mod: ModuleType) -> None:
        # Single lookup avoids a second getattr inside pytest's default consider_module.
        specs = getattr(mod, "pytest_plugins", None)
        if specs is not None and not isinstance(specs, ModuleType):
            raise pytest.UsageError(f"pytest_plugins is forbidden in collected module {mod.__name__}")

    setattr(guarded_consider_module, "_agent_chat_guarded", True)
    setattr(pm, "consider_module", guarded_consider_module)
