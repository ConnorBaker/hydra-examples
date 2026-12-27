"""Explicit host-side inputs for packaged tests. No ambient VM or client state."""
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class Inputs:
    paths: Mapping[str, str]
    flags: Mapping[str, bool]
    data: Mapping[str, Any]

    @classmethod
    def load(cls, filename):
        obj = json.loads(Path(filename).read_text())
        if not isinstance(obj, dict) or set(obj) != {'paths', 'flags', 'data'} or not all(
                isinstance(group, dict) for group in obj.values()):
            raise ValueError('expected paths, flags and data objects')
        if not all(isinstance(p, str) and Path(p).is_absolute() for p in obj['paths'].values()):
            raise ValueError('expected absolute paths')
        if not all(isinstance(flag, bool) for flag in obj['flags'].values()):
            raise ValueError('expected boolean flags')
        return cls(**{name: MappingProxyType(group) for name, group in obj.items()})


@dataclass(frozen=True, kw_only=True)
class Machines:
    nodes: Mapping[str, Any]
    subtest: Callable
    retry: Callable

    def __post_init__(self):
        # A typo must fail before starting, not address another fixture host.
        if not self.nodes or any(name != vm.name for name, vm in self.nodes.items()):
            raise ValueError('machine name mismatch')
        object.__setattr__(self, 'nodes', MappingProxyType(dict(self.nodes)))


def require_assertions():
    """Check the interpreter that actually runs a drill, not its launcher."""
    if not __debug__:
        raise RuntimeError('Fleet fixtures require Python assertions')


def run(scenario, filename, *, machines=None):
    """Own resources for one invocation, including on a failed assertion or SystemExit."""
    require_assertions()
    inputs = Inputs.load(filename)
    with ExitStack() as cleanup:
        return scenario(inputs, cleanup, machines)
