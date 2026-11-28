"""Bounded read-only paging example. Run from the checkout with python -m examples.agent_search."""

import argparse
import copy
import json

from pvi_core.kernel.types import PVIError
from services.agent.client import AgentClient
from services.agent.diagnostics import load_agent_settings
from services.agent.tools import AgentTools


def search_pages(client, request, max_pages=3):
    """Yield at most max_pages; retain the last next_cursor for explicit continuation."""
    if type(max_pages) is not int or not 1 <= max_pages <= 20:
        raise ValueError("max_pages must be 1..20")
    current = copy.deepcopy(request)
    for _ in range(max_pages):
        page = AgentTools(client).call("pvi_search", current)
        yield page
        if page["next_cursor"] is None:
            return
        current["cursor"] = page["next_cursor"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Runtime TOML (or PVI_CONFIG); never pyproject.toml")
    parser.add_argument("--path-text", default="")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-pages", type=int, choices=range(1, 21), default=3)
    args = parser.parse_args()
    try:
        client = AgentClient(load_agent_settings(args.config))
        for page in search_pages(
            client, {"filters": {"path_text": args.path_text}, "limit": args.limit}, args.max_pages
        ):
            print(json.dumps({"ok": True, "result": page}, ensure_ascii=False))
        return 0
    except (PVIError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": getattr(exc, "code", "EXAMPLE_INPUT_INVALID"),
                        "message": exc.message if isinstance(exc, PVIError) else str(exc),
                    },
                },
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
