"""Shared contract paths for the 1227 V3 integration tests."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PM_BRIDGE_DIR = REPO_ROOT / "contracts" / "pm-bridge"
BENCH_1227_DIR = REPO_ROOT / "contracts" / "bench-1227"
for _p in (str(PM_BRIDGE_DIR), str(BENCH_1227_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import client as pm_bridge  # noqa: E402
import local_contract  # noqa: E402
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin  # noqa: E402
from handoff import ResearchHandoff  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402
from verifier import detect_lean_command, three_way_replay, verify_lean_source  # noqa: E402
