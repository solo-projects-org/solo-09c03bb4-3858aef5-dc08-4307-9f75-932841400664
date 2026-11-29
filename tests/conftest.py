"""pytest 夹具：每个测试使用独立临时 SQLite 与 TestClient。"""
from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client() -> Iterator[TestClient]:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    os.environ["APP_DB_PATH"] = tmp.name

    # 延迟导入，确保环境变量先生效
    from app.main import app

    # 重置可能缓存的连接
    if hasattr(app.state, "db"):
        delattr(app.state, "db")

    with TestClient(app) as c:
        yield c

    if hasattr(app.state, "db"):
        delattr(app.state, "db")
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(tmp.name + suffix)
        except FileNotFoundError:
            pass
