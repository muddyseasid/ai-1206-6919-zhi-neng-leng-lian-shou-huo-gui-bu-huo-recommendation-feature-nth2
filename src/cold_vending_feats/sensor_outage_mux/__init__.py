"""sensor_outage_mux package exports."""

from .contracts import (
    OutagePolicyConfig,
    PeerProbeSample,
    ProbeResolutionResult,
    StoreBaselineRecord,
)
from .service import SensorOutageMux

__all__ = [
    "OutagePolicyConfig",
    "PeerProbeSample",
    "ProbeResolutionResult",
    "SensorOutageMux",
    "StoreBaselineRecord",
]
