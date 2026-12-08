"""Public contracts for cabinet_feat_vault."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


class FeatureDagCycleError(ValueError):
    """Raised when feature derivation graph contains a cycle or missing dependency."""

    def __init__(self, message: str, cycle_path: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code = "FEATURE_DAG_CYCLE"
        self.cycle_path = cycle_path


class StalePolicyVersionError(RuntimeError):
    """Raised when optimistic version check fails inside BEGIN IMMEDIATE transaction."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"STALE_VERSION_CONFLICT: expected version {expected_version}, active is {actual_version}"
        )
        self.code = "STALE_VERSION_CONFLICT"
        self.expected_version = expected_version
        self.actual_version = actual_version


@dataclass(frozen=True)
class PolicyVersionRecord:
    """Persisted feature schema contract snapshot."""

    version: int
    schema_gen: str
    policy_tag: str
    config_hash: str
    policy_payload: Mapping[str, Any]
    dag_order: tuple[str, ...]
    is_active: bool
    parent_version: int | None
    action: str
    actor: str
    created_at: str


@dataclass(frozen=True)
class PolicyBroadcastReport:
    """Outcome of version activation/rollback and downstream cache invalidation."""

    active_record: PolicyVersionRecord
    bridge_cleared: int
    outage_cleared: int
    audit_cleared: int
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)
    thermal_stress_cleared: int = 0
