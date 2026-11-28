"""Historical standalone M0/M1 test harness. Desktop uses services.webui."""
import argparse
import json
from pathlib import Path

import uvicorn

from pvi_core.platform.config import load_settings
from services.desktop.runtime_controller import RuntimeController
from services.webui.client import PVI
from services.webui.client import create_client as create_preview


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--port", type=int, default=48682)
    args = parser.parse_args()
    dist = args.dist.resolve()
    if not all(
        (dist / path).is_file() for path in ("index.htm", "js/app.min.js", "js/vendor.min.js", "LICENSE.md")
    ):
        parser.error("缺少完整的 Szurubooru 客户端构建与许可。")
    settings = load_settings(args.config)
    if settings.api.host != "127.0.0.1" or args.port == settings.api.port:
        parser.error("预览与 PVI 均需使用独立的本机回环端口。")
    RuntimeController().start(args.config)
    runtime = json.loads((settings.data_dir / "runtime/session.json").read_text("utf8"))
    pvi = PVI(f"http://127.0.0.1:{settings.api.port}", runtime["token"])
    uvicorn.run(create_preview(pvi, dist, args.port), host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
