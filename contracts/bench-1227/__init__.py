"""1227 数学研究台（V3.0）轻量化接入包（零第三方依赖）。"""

from .handoff import (
    CONDITIONALITY_VALUES,
    DELIVERY_KINDS,
    ResearchHandoff,
    handoff_from_dict,
)
from .verifier import (
    DEFAULT_LEAN_TIMEOUT_SECS,
    detect_lean_command,
    three_way_replay,
    verify_lean_source,
)

__all__ = [
    "CONDITIONALITY_VALUES",
    "DEFAULT_LEAN_TIMEOUT_SECS",
    "DELIVERY_KINDS",
    "ResearchHandoff",
    "detect_lean_command",
    "handoff_from_dict",
    "three_way_replay",
    "verify_lean_source",
]
