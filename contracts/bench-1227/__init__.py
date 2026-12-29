"""1227 数学研究台（V3.0）轻量化接入包（零第三方依赖）。"""

from .blackboard import BlackboardStore, DEFAULT_KB_GITHUB_URL, resolve_kb_repo_dir
from .extensions import ExtensionContext, ExtensionRegistry
from .gateway import BlackboardGatewayServer, GatewayAuth, GitSyncWorker
from .handoff import (
    CONDITIONALITY_VALUES,
    DELIVERY_KINDS,
    TRUST_STATES,
    ResearchHandoff,
    handoff_from_dict,
    promote_draft_to_kb_v3,
)
from .verifier import (
    DEFAULT_LEAN_TIMEOUT_SECS,
    detect_lean_command,
    three_way_replay,
    verify_lean_source,
)

__all__ = [
    "BlackboardGatewayServer",
    "BlackboardStore",
    "CONDITIONALITY_VALUES",
    "DEFAULT_KB_GITHUB_URL",
    "DEFAULT_LEAN_TIMEOUT_SECS",
    "DELIVERY_KINDS",
    "ExtensionContext",
    "ExtensionRegistry",
    "GatewayAuth",
    "GitSyncWorker",
    "TRUST_STATES",
    "ResearchHandoff",
    "detect_lean_command",
    "handoff_from_dict",
    "promote_draft_to_kb_v3",
    "resolve_kb_repo_dir",
    "three_way_replay",
    "verify_lean_source",
]
