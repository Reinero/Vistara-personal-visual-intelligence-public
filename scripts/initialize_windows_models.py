"""Write installer defaults and activate WD in a new local library."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings, default_data_dir, load_settings
from services.desktop.model_defaults import activate_installed, installed, register_installed, with_models
from services.desktop.onboarding import Onboarding
from services.desktop.runtime_controller import initialize, offline, write_profile
from services.worker.main import run_worker


def tagger_config(destination, manifest):
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "manifests": [str(manifest.resolve())],
        "model_processes": {"enabled": False},
        "model_device_policy": "FIXED",
        "wd_allow_mixed_cuda": False,
    }
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        json.dump(config, file, indent=2)
    try:
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def default_library(enable_pixai=False):
    if os.environ.get("PVI_CONFIG") or (Onboarding().preferences / "last-profile.json").exists():
        print("Existing PVI project selection preserved.")
        return

    appdata = Path(os.environ["LOCALAPPDATA"])
    target = default_data_dir()
    settings_path = target / "config/local.toml"
    if target == appdata / "PVI":
        pending_name = "windows-install-pending"
    else:
        identity = hashlib.sha256(os.fsencode(os.path.normcase(str(target)))).hexdigest()
        pending_name = "windows-install-pending-" + identity
    pending = appdata / "PVI-models" / pending_name
    tagger = Path(os.environ.get("PVI_INSTALLED_TAG_MODELS") or appdata / "PVI-models/tags/models.json")
    stamp = tagger.with_name(tagger.name + ".pvi-managed")
    if not stamp.is_file() or not tagger.is_file():
        return
    if hashlib.sha256(tagger.read_bytes()).hexdigest() != stamp.read_text("ascii").strip().lower():
        return
    if not pending.exists():
        if target.exists() and any(target.iterdir()):
            print("Existing PVI library preserved.")
            return
        pending.touch()

    resources = installed()
    if not resources:
        raise RuntimeError("The installed WD model configuration could not be read.")
    settings = with_models(Settings(data_dir=target, modules={"taxonomy": True, "collections": True}), resources)
    if not settings.modules.vision_tagger:
        raise RuntimeError("The installed WD model configuration could not be enabled.")
    if not (target / "db/pvi.sqlite3").exists():
        initialize(settings)
    if not settings_path.exists():
        write_profile(settings, settings_path)
    settings = load_settings(settings_path)

    with offline(settings):
        c = build(settings)
        try:
            with c.store.read() as tx:
                active = c.tags.sources.pointer(tx)["source_set_id"]
            if not active:
                models = register_installed(c)
                if enable_pixai:
                    from pvi_core.vision.model_process import managed_pixai
                    from pvi_core.vision.pixai_devices import selected_device

                    ready = managed_pixai()
                    if not ready:
                        raise RuntimeError("PixAI 尚未通过安装验证，可先完成 WD 配置。")
                    selected_device()
                    runtime = c.taggers.register(ready[0])
                    if runtime["fingerprint"] != ready[2]:
                        raise RuntimeError("PixAI 模型身份已变化，请重新验证。")
                    if runtime["fingerprint"] not in models:
                        models.append(runtime["fingerprint"])
                with c.store.write() as tx:
                    activate_installed(c, tx, models)
        finally:
            c.store.engine.dispose()

    c = build(settings)
    try:
        if not active:
            run_worker(c, once=True)
        with c.store.read() as tx:
            pointer = c.tags.sources.pointer(tx)
            if not pointer["source_set_id"]:
                raise RuntimeError("WD activation did not finish. Close PVI and run the installer again.")
    finally:
        c.store.engine.dispose()
    pending.unlink(missing_ok=True)
    if enable_pixai and not active and len(models) == len(pointer["members"]) == 2:
        print("PVI_SETUP_PIXAI_ENABLED")
    print("WD is active in the default PVI library.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    tagger = commands.add_parser("tagger-config")
    tagger.add_argument("destination", type=Path)
    tagger.add_argument("manifest", type=Path)
    library = commands.add_parser("default-library")
    library.add_argument("--enable-pixai", action="store_true")
    args = parser.parse_args()
    if args.command == "tagger-config":
        tagger_config(args.destination, args.manifest)
    else:
        default_library(args.enable_pixai)


if __name__ == "__main__":
    main()
