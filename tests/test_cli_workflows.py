"""CLI workflows wait for the actual runs instead of dropping background tasks."""
from copy import deepcopy

from aichecker import cli
from aichecker.config import Config, DEFAULTS
from aichecker.store import Store


def test_upstreams_run_waits_before_returning(tmp_path, monkeypatch, capsys):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "cli.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data)
    store = Store(cfg)
    instance_id = store.upsert_instance("new-api", "http://127.0.0.1:3000")
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    import aichecker.adapters as adapters
    import aichecker.engine as engine_module
    import aichecker.engine.accounts as accounts

    class Adapter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    calls = []

    class Engine:
        def __init__(self, *_):
            pass

        async def run_and_wait(self, target_id, suite, timeout_s):
            calls.append((target_id, suite, timeout_s))
            return 100 + target_id

    async def create(*args, **kwargs):
        assert kwargs["run"] is False
        return {"accounts_total": 2, "created": [{"target_id": 1}, {"target_id": 2}]}

    monkeypatch.setattr(adapters, "adapter_for", lambda *_args, **_kwargs: Adapter())
    monkeypatch.setattr(engine_module, "Engine", Engine)
    monkeypatch.setattr(accounts, "create_targets_from_accounts", create)
    assert cli.main(["upstreams", "--instance", str(instance_id), "--run", "--json"]) == 0
    assert calls == [(1, None, 7200), (2, None, 7200)]
    assert '"run_ids": [' in capsys.readouterr().out


def test_one_off_run_uses_env_key_without_persisting_target(tmp_path, monkeypatch, capsys):
    data = deepcopy(DEFAULTS)
    data["storage"] = {"db_path": str(tmp_path / "persistent.db"),
                       "evidence_dir": str(tmp_path / "evidence")}
    cfg = Config(data)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setenv("AICHECKER_API_KEY", "ephemeral-cli-key")

    captured = []
    original_add_target = Store.add_target

    def capture_target(self, **fields):
        captured.append(dict(fields))
        return original_add_target(self, **fields)

    monkeypatch.setattr(Store, "add_target", capture_target)
    import aichecker.engine.runner as runner_module

    class FakeEngine:
        def __init__(self, *_args):
            pass

        async def run_and_wait(self, *_args, **_kwargs):
            return -1

    monkeypatch.setattr(runner_module, "Engine", FakeEngine)
    assert cli.main([
        "run", "--base-url", "https://example.invalid/v1", "--model", "test-model", "--json",
    ]) == 0

    output = capsys.readouterr().out
    assert "ephemeral-cli-key" not in output
    assert captured and captured[0]["api_key"] == "ephemeral-cli-key"
    assert Store(cfg).list_targets() == []
