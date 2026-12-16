"""Start Windows people inference with the application's pinned decoder."""

import json
import runpy
import sys
import sysconfig
from pathlib import Path


def main():
    if sys.stdin.buffer.read(1) != b"1":
        return
    host, runtime, project, module, folder, phase = sys.argv[1:]
    # -I -S keeps inherited paths, user packages and .pth hooks out until
    # these imports have been verified. Never fall through to the AI site.
    sys.path.insert(0, host)
    try:
        import filelock
        import PIL
        from PIL import Image

        for package in (PIL, Image, filelock):
            if not Path(package.__file__).resolve().is_relative_to(Path(host).resolve()):
                raise ImportError("Unexpected package origin")
        if PIL.__version__ != "13.0.0" or filelock.__version__ != "4.5.1":
            raise ImportError("Unsupported host dependency version")
    except Exception as error:
        (Path(folder) / "failure.json").write_text(
            json.dumps({"phase": phase, "exception": type(error).__name__, "code": "PEOPLE_HOST_PACKAGES"}),
            encoding="utf8",
        )
        raise
    finally:
        sys.path.pop(0)
    sys.path[:0] = [project, runtime or sysconfig.get_path("purelib")]
    sys.argv = [module, folder, phase]
    runpy.run_module(module, run_name="__main__")


if __name__ == "__main__":
    main()
