"""Adapter registration and lazy discovery."""

import os
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from threading import RLock

from agent_org.adapters.base import Adapter
from agent_org.adapters.fake import FakeAdapter

PROVIDERS = ("codex", "claude", "agy")


class AdapterRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], Adapter]] = {}
        self._instances: dict[str, Adapter] = {}
        self._discovered: set[str] = set()
        self._lock = RLock()

    def register(self, provider: str, factory: Callable[[], Adapter]) -> None:
        with self._lock:
            self._factories[provider] = factory
            self._instances.pop(provider, None)

    def get(self, provider: str) -> Adapter | None:
        with self._lock:
            return self._get(provider)

    def _get(self, provider: str) -> Adapter | None:
        if provider in PROVIDERS and provider not in self._discovered:
            self._discovered.add(provider)
            if provider not in self._factories:
                module_name = f"agent_org.adapters.{provider}"
                try:
                    module = import_module(module_name)
                except ModuleNotFoundError as error:
                    if error.name != module_name:
                        raise
                else:
                    self.register(provider, module.create_adapter)
        if provider not in self._instances and provider in self._factories:
            self._instances[provider] = self._factories[provider]()
        return self._instances.get(provider)


def default_registry() -> AdapterRegistry:
    registry = AdapterRegistry()
    if recordings := os.environ.get("AGENT_ORG_FAKE_RECORDINGS"):
        registry.register("fake", lambda: FakeAdapter.from_json(Path(recordings)))
    return registry
