"""Explicit hand-offs between the paired-fleet drill's phases."""

from dataclasses import dataclass, field
from typing import Any

from runner import DemoRun
from settlement import ObservedGrant


@dataclass(frozen=True, kw_only=True)
class Prepared:
    host_keys: dict[str, str]
    pins: str
    operator_inputs: dict[str, str] = field(repr=False)
    recv_creds: str = field(repr=False)
    keys: dict
    reused_pub: str
    saved: dict


@dataclass(frozen=True, kw_only=True)
class Installed:
    authorities: list[str]
    bundle: dict
    completed: dict
    observer_password: str = field(repr=False)
    foreign_installation: dict
    ssm_pins: str


@dataclass(frozen=True, kw_only=True)
class Admissions:
    captured: dict
    directory_at_admission: list | None


@dataclass(frozen=True, kw_only=True)
class InitialBuilds:
    charged: list
    reconstructed: Any  # Keep this QEMU process, not the VM's next incarnation.
    operations: dict[str, int]
    physical: dict[tuple[int, int], ObservedGrant]


@dataclass(frozen=True, kw_only=True)
class Settlement:
    lost: DemoRun
    loss: DemoRun
    finished: list[DemoRun]
    physical: dict[tuple[int, int], ObservedGrant]
    snapshot: dict
    unused_id: int | None
    directory_floor: str
