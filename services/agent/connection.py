"""Portable stdio connection description; never reads runtime session tokens."""

import sys
from pathlib import Path

from services.agent.diagnostics import load_agent_settings


def connection(config):
    config = Path(config).absolute()
    load_agent_settings(config)
    root = Path(__file__).resolve().parents[2]
    return {
        "connection_version": 1,
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-m", "services.cli.main", "agent", "mcp", "--config", str(config)],
        "cwd": str(root),
        "env": {"PYTHONPATH": str(root)},
        "startup_timeout_sec": 30,
        "tool_timeout_sec": 120,
        "backend_lifecycle": "Start API/worker separately using the same runtime config",
    }
