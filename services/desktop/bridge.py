"""JSON lines protocol for the installed desktop host. Stdout is its private pipe."""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from uuid import UUID

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from services.desktop.project import prepare_project, select_config
from services.desktop.runtime_controller import RuntimeController, offline


def emit(state, **details):
    print(json.dumps({"state": state, **details}, ensure_ascii=True), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("select", "prepare", "stop", "status", "activity", "watch-stop", "retry",
                                           "mcp-status", "mcp-enable", "mcp-disable", "mcp-rotate", "mcp-revoke"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--epoch")
    parser.add_argument("--job")
    args = parser.parse_args()
    try:
        if args.action not in {"select", "prepare"}:
            if args.config is None:
                raise PVIError("PROFILE_REQUIRED", "请使用已打开项目的运行配置。", 422)
            settings = load_settings(args.config)
            runtime = RuntimeController()
            if args.action == "stop":
                receipt = runtime.request_stop(settings)
                emit(receipt["state"])
            elif args.action == "activity":
                state = runtime.desktop_activity(settings, args.epoch)
                emit(**state)
            elif args.action.startswith("mcp-"):
                action = args.action.removeprefix("mcp-")
                info = runtime.desktop_mcp(settings, args.epoch, None if action == "status" else action)
                emit("MCP", mcp=info)
            elif args.action == "retry":
                job = str(UUID(args.job or ""))
                if not args.epoch:
                    raise PVIError("RETRY_CONTEXT", "请先重新打开图库。", 409)
                result = runtime.retry_desktop_job(settings, job, args.epoch)
                emit("RETRY_QUEUED", job_id=result["job_id"])
            elif args.action == "watch-stop":
                if not args.epoch:
                    raise PVIError("STOP_CONTEXT", "请先重新确认运行实例。", 409)
                receipt = runtime.request_stop(settings, expected_epoch=args.epoch)
                if receipt["state"] == "STOP_REQUESTED":
                    emit("STOP_REQUESTED")
                deadline = time.monotonic() + 45
                while True:
                    try:
                        activity = runtime.desktop_activity(settings, args.epoch)
                        if activity["state"] == "STOPPED":
                            emit(**activity)
                            break
                    except PVIError as exc:
                        if exc.code not in {"RUNTIME_BUSY", "RUNTIME_REQUEST_FAILED"}:
                            raise
                    if time.monotonic() >= deadline:
                        emit("STOP_PENDING", message="后台仍在退出。请稍后刷新确认。")
                        break
                    time.sleep(.25)
            else:
                session = runtime.probe(settings)
                if session:
                    emit("RUNNING", epoch=session["status"]["epoch"],
                         worker_online=session["status"]["worker_online"])
                else:
                    with offline(settings):
                        emit("STOPPED")
            return
        selection = select_config(args.config)
        if args.action == "select":
            selected, _ = selection
            path = selected or Settings().data_dir / "config/local.toml"
            settings = load_settings(path) if selected or path.is_file() else Settings()
            identity = hashlib.sha256(os.fsencode(os.path.normcase(str(settings.data_dir)))).hexdigest()
            emit("SELECTED", identity=identity)
            # A duplicate instance exits here without starting Core or issuing a ticket.
            if sys.stdin.readline(64).strip() != "open":
                return
        prepared = prepare_project(selection=selection)
        if prepared.requires_upgrade:
            emit("UPGRADE_REQUIRED", current_schema=prepared.state["schema"],
                 target_schema=prepared.state["current_schema"])
            response = sys.stdin.readline(1024)
            try:
                approved = json.loads(response).get("confirm") if response.strip() else False
            except (ValueError, AttributeError):
                approved = None
            if approved is False:
                emit("CANCELLED")
                return
            if approved is not True:
                raise PVIError("INVALID_CONFIRMATION", "升级确认无效。", 422)
        else:
            approved = False
        if approved and args.action == "select":
            from services.desktop.upgrade_progress import open_with_upgrade_progress

            result = open_with_upgrade_progress(prepared)
        else:
            result = prepared.open(confirm_upgrade=approved)
        emit("READY", url=result["url"], epoch=result["status"]["epoch"],
             expires_in=result["expires_in"], worker_online=result["status"]["worker_online"],
             config=str(result["entry"].source_config))
    except PVIError as exc:
        if exc.code == "ENTRY_CANCELLED":
            emit("CANCELLED")
            return
        emit("BUSY" if exc.code in {"RUNTIME_BUSY", "START_PENDING", "ENTRY_BUSY"} else "ERROR",
             code=exc.code, message=exc.message)
    except (OSError, ValueError):
        emit("ERROR", code="PROJECT_UNAVAILABLE", message="无法打开项目，请核对安装和项目配置。")


if __name__ == "__main__":
    main()
