"""子路径部署（base_path）测试。

覆盖反代把服务挂在 `/checker` 这类前缀下时需要的三件事：

* ``server.base_path`` 的归一化（``checker`` / ``/checker`` / ``/checker/`` → ``/checker``，
  ``/`` 与空值 → 根路径部署），来自 config.yaml 与 ``AICHECKER_BASE_PATH``；
* 服务器层传入 root_path（run.py / cli serve 用 uvicorn ``--root-path``）时，
  docs / openapi 链接带上部署前缀；
* 首页与静态资源可用，且 index.html 用相对路径引用资源——绝对路径在子路径下会 404。
  此前测试套件对 ``GET /`` 与 ``/static/*`` 零覆盖，这条错误没人会发现。

不依赖网络：store 指向 tmp_path 下的临时库（同 tests/test_targets_api.py）。
"""
from __future__ import annotations

import importlib
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aichecker.config import Config, load_config  # noqa: E402
from aichecker.store import Store  # noqa: E402

try:  # pragma: no cover - 依赖缺失时明确 skip 而不是报一堆 ImportError
    from fastapi.testclient import TestClient
except Exception as exc:  # pragma: no cover
    pytest.skip(f"需要 fastapi/httpx（python -m pip install fastapi httpx）：{exc}",
                allow_module_level=True)


@pytest.mark.parametrize("raw,expected", [
    ("", ""),
    ("   ", ""),
    ("/", ""),
    ("checker", "/checker"),
    ("/checker", "/checker"),
    ("/checker/", "/checker"),
    ("  /checker/  ", "/checker"),
    ("/a/b/", "/a/b"),
])
def test_base_path_normalisation(raw, expected):
    assert Config({"server": {"base_path": raw}}).base_path == expected


def test_base_path_from_yaml(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("server:\n  base_path: /checker\n", encoding="utf-8")
    assert load_config(path=cfg_file).base_path == "/checker"


def test_base_path_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AICHECKER_BASE_PATH", "/checker")
    cfg = load_config(path=tmp_path / "missing.yaml")
    assert cfg.base_path == "/checker"


def test_base_path_defaults_to_root(tmp_path):
    assert load_config(path=tmp_path / "missing.yaml").base_path == ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """临时库 + TestClient（同 tests/test_targets_api.py 的手法）。"""
    cfg = Config({"storage": {"db_path": str(tmp_path / "base_path.db"),
                              "evidence_dir": str(tmp_path / "evidence")},
                  "server": {"api_token": ""}})
    app_mod = importlib.import_module("aichecker.web.app")
    monkeypatch.setattr(app_mod, "cfg", cfg, raising=True)
    monkeypatch.setattr(app_mod, "store", Store(cfg), raising=True)
    return TestClient(app_mod.app)


def test_docs_links_follow_root_path(client):
    """反代传入 root_path 时，生成的 docs/openapi 链接要带上部署前缀。

    这条走的是服务器层（uvicorn --root-path / TestClient(root_path=...)）注入
    scope["root_path"] 的机制，与 run.py 的接线方式一致。
    """
    app_mod = importlib.import_module("aichecker.web.app")
    prefixed = TestClient(app_mod.app, root_path="/checker")
    docs = prefixed.get("/docs")
    assert docs.status_code == 200
    assert "/checker/openapi.json" in docs.text
    assert prefixed.get("/openapi.json").status_code == 200


def test_docs_links_unprefixed_at_root(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "/checker/openapi.json" not in docs.text


def test_index_and_static_assets_are_served(client):
    index = client.get("/")
    assert index.status_code == 200
    # 子路径部署下这两个引用必须是相对路径，否则会打到主站根路径
    assert 'src="static/app.js"' in index.text
    assert 'href="static/style.css"' in index.text
    assert 'src="/static/' not in index.text
    assert 'href="/static/' not in index.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_health_still_root_relative(client):
    """反代剥掉前缀后，应用自己看到的仍是 /api/health（进程内不变）。"""
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json().get("ok") is True
