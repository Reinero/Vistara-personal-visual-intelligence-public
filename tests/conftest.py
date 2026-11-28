import pytest
from fastapi.testclient import TestClient

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import ImagesConfig, Settings
from services.api.app import create_app


@pytest.fixture
def container(tmp_path):
    c = build(
        Settings(data_dir=tmp_path / "runtime-data", images=ImagesConfig(max_bytes=4096)), initialize=True
    )
    yield c
    c.store.engine.dispose()


@pytest.fixture
def client(container):
    with TestClient(create_app(container, "test-session")) as api:
        api.headers.update({"Authorization": "Bearer test-session"})
        yield api


@pytest.fixture
def source(tmp_path):
    from PIL import Image

    root = tmp_path / "source"
    root.mkdir()
    Image.new("RGB", (80, 60), "blue").save(root / "blue.png")
    return root
