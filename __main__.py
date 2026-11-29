"""Run Vistara-pvi with python . or by opening Vistara-pvi.pyw."""

import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    runtime = (
        root
        / ".venv"
        / "Scripts"
        / ("pythonw.exe" if sys.executable.lower().endswith("pythonw.exe") else "python.exe")
    )
    if runtime.is_file() and Path(sys.prefix).resolve() != (root / ".venv").resolve():
        raise SystemExit(subprocess.call([str(runtime), str(root), *sys.argv[1:]], cwd=root))
    from services.desktop.project import main as open_project

    open_project()


if __name__ == "__main__":
    main()
