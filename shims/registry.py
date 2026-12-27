import inspect
from typing import Any

from core.component_loader import ensure_shim
from core.registry import get_shim_class
from shims import BaseShim


class ShimRegistry:
    """Manages active shims with hot-swap support."""

    def __init__(
        self, enabled_shims: list[str], seed: int = 42, run_id: str | None = None
    ):
        self._seed = seed
        self._run_id = run_id
        self._enabled_names = enabled_shims
        self.shims: dict[str, BaseShim] = {}
        self.initialize_shims()

    def initialize_shims(self):
        """Initializes and sets up all enabled shims."""
        for name in self._enabled_names:
            ensure_shim(name)
            shim_cls = get_shim_class(name)
            kwargs: dict[str, Any] = {"seed": self._seed}
            if (
                self._run_id is not None
                and "run_id" in inspect.signature(shim_cls.__init__).parameters
            ):
                kwargs["run_id"] = self._run_id
            instance = shim_cls(**kwargs)
            instance.setup()
            self.shims[name] = instance

    def hot_swap(self, shim_name: str, new_shim_instance: BaseShim):
        """Allows swapping a shim at runtime for advanced testing scenarios."""
        self.shims[shim_name] = new_shim_instance

    def get_all_tools(self) -> list[tuple[str, Any, str]]:
        """Aggregates all tool specs from all active shims."""
        all_tools = []
        for shim in self.shims.values():
            all_tools.extend(shim.get_tool_specs())
        return all_tools

    def setup_all(self):
        """Calls setup on all active shims."""
        for shim in self.shims.values():
            shim.setup()

    def reset_all(self):
        """Resets every active shim to its deterministic baseline."""
        for shim in self.shims.values():
            shim.reset()

    def shutdown_all(self):
        """Shuts down all active shims."""
        for shim in self.shims.values():
            shim.shutdown()
        self.shims.clear()
