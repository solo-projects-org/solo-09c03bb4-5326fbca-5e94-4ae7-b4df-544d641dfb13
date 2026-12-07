import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(monkeypatch):
    tmp = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmp.name, "test.db")
    monkeypatch.setenv("FOLDOUT_DB", db_path)
    # db 模块在 import 时已固定 DB_PATH，需要直接替换模块属性
    from app import db as db_mod
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)

    from app.app import create_app
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    tmp.cleanup()
