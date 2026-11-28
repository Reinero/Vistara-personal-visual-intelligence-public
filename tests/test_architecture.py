import ast
from pathlib import Path


def test_business_modules_do_not_import_other_private_adapters():
    for path in Path("pvi_core").rglob("*.py"):
        module = path.parts[1]
        if module == "bootstrap":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pvi_core."):
                parts = node.module.split(".")
                if len(parts) > 2 and parts[1] != module:
                    assert "adapters" not in parts, f"{path}: {node.module}"
                assert parts[1] not in {"bootstrap", "workflows"} or parts[1] == module, str(path)


def test_no_heavy_or_network_import_side_effects():
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import pvi_core.assets.public,pvi_core.jobs.public,pvi_core.evaluation.public; from pvi_core.bootstrap.container import build; from pvi_core.platform.config import Settings; import tempfile; from pathlib import Path; c=build(Settings(data_dir=Path(tempfile.mkdtemp())/'data'),initialize=True); c.store.engine.dispose(); import sys; assert not any(m in sys.modules for m in ['torch','requests','transformers','faiss'])",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
