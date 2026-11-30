"""Hermetic tests for tenant queue routing and session migration."""
import base64
import importlib
import importlib.util
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

import claude_watcher as watcher


class FakeFernet:
    def __init__(self, key):
        self.key = key

    @staticmethod
    def generate_key():
        return b"test-key"

    def encrypt(self, data):
        return base64.urlsafe_b64encode(data)

    def decrypt(self, data):
        return base64.urlsafe_b64decode(data)


@pytest.fixture
def tenant_mode(monkeypatch, tmp_path):
    root = tmp_path / "relay"
    for instance in ("alpha", "beta"):
        for leaf in ("ask_queue", "ask_result", "personas"):
            (root / instance / leaf).mkdir(parents=True)
    with monkeypatch.context() as env:
        env.setenv("JARVIS_RELAY_ROOT", str(root))
        env.setenv("JARVIS_WATCHER_INSTANCES", "alpha,beta")
        env.setenv("JARVIS_CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
        env.setenv("JARVIS_RELAY_TOKEN", "own-token")
        env.setenv("JARVIS_RELAY_TOKENS_JSON", '{"alpha":"own-token","foreign":"foreign-token"}')
        env.setenv("JARVIS_PERSONA_DIR", str(root / "beta" / "personas"))
        importlib.reload(watcher)
        env.setattr(watcher, "Fernet", FakeFernet)
        yield root
    importlib.reload(watcher)


def test_queue_paths_map_and_group_permissions(tenant_mode):
    root = tenant_mode
    assert watcher._queue_sources() == ("alpha", "beta")
    assert watcher._instance_dir("alpha", "ask_queue") == str(root / "alpha" / "ask_queue")
    assert watcher._request_instance({"instance_id": "beta"}, "beta") == "beta"
    with pytest.raises(ValueError):
        watcher._request_instance({"instance_id": "foreign"}, "alpha")
    with pytest.raises(ValueError):
        watcher._instance_dir("_state", "ask_result")
    with pytest.raises(ValueError):
        watcher._instance_dir("../alpha", "ask_result")
    dir_mode_before = stat.S_IMODE((root / "alpha" / "ask_result").stat().st_mode)
    watcher.set_session_id("alpha", "chat", "session")
    assert watcher.get_session_id("alpha", "chat") == "session"
    assert not (root / "beta" / "ask_result" / "ask_sessions_alpha.enc").exists()
    for path in ((root / "alpha" / "ask_result" / ".session_key_alpha"),
                 (root / "alpha" / "ask_result" / "ask_sessions_alpha.enc")):
        assert stat.S_IMODE(path.stat().st_mode) == 0o660
    result = root / "alpha" / "ask_result" / "request.json"
    watcher._atomic_json(str(result), {"done": True})
    assert stat.S_IMODE(result.stat().st_mode) == 0o660
    # the watcher must not change the mode of a directory created by the relay helper
    assert stat.S_IMODE((root / "alpha" / "ask_result").stat().st_mode) == dir_mode_before
    watcher._CANCELLED.add(("alpha", "same-id"))
    assert watcher._cancel_requested("same-id", "alpha")
    assert not watcher._cancel_requested("same-id", "beta")


def test_persona_is_scoped_with_safe_fallbacks(tenant_mode):
    root = tenant_mode
    alpha = root / "alpha/personas"
    beta = root / "beta/personas"
    (beta / "alpha.md").write_text("Foreign")
    (alpha / "default.md").write_text("Default")
    assert watcher.load_persona("alpha", "en") == "Default"
    own = alpha / "alpha.md"
    own.write_text("Own")
    assert watcher.load_persona("alpha", "en") == "Own"
    own.unlink()
    own.symlink_to(beta / "alpha.md")
    assert watcher.load_persona("alpha", "en") == "Default"
    own.unlink()
    os.mkfifo(own)
    assert watcher.load_persona("alpha", "en") == "Default"
    own.unlink()
    with open(own, "wb") as out:
        out.truncate(watcher._PERSONA_READ_CAP + 1)
    assert watcher.load_persona("alpha", "en") == "Default"
    own.unlink()
    (alpha / "default.md").unlink()
    alpha.rmdir()
    alpha.symlink_to(beta, target_is_directory=True)
    assert watcher.load_persona("alpha", "en") != "Foreign"


def test_claude_config_and_single_relay_token(tenant_mode, monkeypatch, tmp_path):
    captured = []

    class FakeProcess:
        def __init__(self, args, **kwargs):
            captured.append(kwargs["env"])
            self.stdout = iter([json.dumps({"type": "result", "result": "ok", "is_error": False})])
            self.pid = 123

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(watcher.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(watcher, "_cancel_requested", lambda *_: False)
    for instance in ("alpha", "beta"):
        assert watcher._config_dir(instance) == os.environ["JARVIS_CLAUDE_CONFIG_DIR"]
        watcher.run_claude_streaming("system", "question", lambda _: None,
                                     config_dir=watcher._config_dir(instance),
                                     mcp_config="config.json", instance_id=instance,
                                     chat_id="chat", request_id=None)
    watcher.run_claude_streaming("system", "question", lambda _: None,
                                 instance_id="alpha", request_id=None)
    assert [item["INSTANCE_ID"] for item in captured[:2]] == ["alpha", "beta"]
    for item in captured[:2]:
        assert item["CLAUDE_CONFIG_DIR"] == os.environ["JARVIS_CLAUDE_CONFIG_DIR"]
        assert item["JARVIS_RELAY_TOKEN"] == "own-token"
        assert "JARVIS_RELAY_TOKENS_JSON" not in item
    assert "JARVIS_RELAY_TOKENS_JSON" not in captured[2]


def test_progress_file_is_group_writable(tenant_mode, monkeypatch):
    monkeypatch.setattr(watcher, "load_persona", lambda *_: "persona")
    monkeypatch.setattr(watcher, "get_session_id", lambda *_: None)
    monkeypatch.setattr(watcher, "set_session_id", lambda *_: None)

    def stream(_system, _prompt, on_progress, **_kwargs):
        on_progress("thinking")
        return "answer", [], "session1"

    monkeypatch.setattr(watcher, "run_claude_streaming", stream)
    watcher.call_llm("question", "chat", "chat", "progress-id", instance_id="beta")
    path = tenant_mode / "beta" / "ask_result" / "progress-id.json"
    assert json.loads(path.read_text())["progress"] == "thinking"
    assert stat.S_IMODE(path.stat().st_mode) == 0o660


def test_invalid_instance_list_fails_at_import(monkeypatch, tmp_path):
    with monkeypatch.context() as env:
        env.setenv("JARVIS_RELAY_ROOT", str(tmp_path))
        env.setenv("JARVIS_WATCHER_INSTANCES", "alpha,_state")
        with pytest.raises(ValueError):
            importlib.reload(watcher)
    importlib.reload(watcher)


def test_legacy_paths_remain_shared(monkeypatch, tmp_path):
    with monkeypatch.context() as env:
        env.delenv("JARVIS_RELAY_ROOT", raising=False)
        env.delenv("JARVIS_CLAUDE_CONFIG_DIR", raising=False)
        env.setenv("CLAUDE_JARVIS_ASK_QUEUE", str(tmp_path / "queue"))
        env.setenv("CLAUDE_JARVIS_ASK_RESULT", str(tmp_path / "result"))
        importlib.reload(watcher)
        assert watcher._instance_dir("any", "ask_queue") == str(tmp_path / "queue")
        assert watcher._instance_dir("any", "ask_result") == str(tmp_path / "result")
        assert watcher._request_instance({"instance_id": "other"}, None) == "other"
        assert watcher._config_dir(watcher.DEFAULT_INSTANCE) is None
    importlib.reload(watcher)


def test_migration_dry_run_execute_and_collisions(monkeypatch, tmp_path, capsys):
    spec = importlib.util.spec_from_file_location("migrate_ask_sessions", Path(__file__).resolve().parents[1] / "tools" / "migrate_ask_sessions.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    monkeypatch.setattr(migration, "Fernet", FakeFernet)
    monkeypatch.setattr(migration.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path / "tenant"), pw_uid=1001, pw_gid=1001))
    monkeypatch.setattr(migration.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=1002))
    monkeypatch.setattr(migration.os, "geteuid", lambda: 0)
    monkeypatch.setattr(migration.os, "chown", lambda *args: None)
    source = tmp_path / "old-config" / "projects" / "-tmp"
    source.mkdir(parents=True)
    (source / "session1.jsonl").write_text("session bytes")
    (source / "session1").mkdir()
    (source / "session1" / "meta.json").write_text("{}")
    old_maps = tmp_path / "old-maps"
    old_maps.mkdir()
    (old_maps / ".session_key_alpha").write_bytes(b"test-key")
    (old_maps / "ask_sessions_alpha.enc").write_bytes(b'{"chat":"session1"}')
    target = tmp_path / "relay" / "alpha" / "ask_result"
    target.mkdir(parents=True)
    target_personas = tmp_path / "relay" / "alpha" / "personas"
    target_personas.mkdir()
    old_personas = tmp_path / "old-personas"
    (old_personas / ".lang").mkdir(parents=True)
    (old_personas / "alpha.md").write_text("secret persona")
    (old_personas / ".lang/alpha.json").write_text('{"language":"en"}')
    (old_personas / ".lang/alpha.source.md").write_text("original persona")
    args = SimpleNamespace(instance="alpha", tenant_id="12345", old_config_dir=str(tmp_path / "old-config"),
                           old_sessions_dir=str(old_maps), relay_root=str(tmp_path / "relay"),
                           old_persona_dir=str(old_personas), execute=False, force=False)
    migration.run(args)
    assert not (tmp_path / "tenant").exists()
    assert list(target.iterdir()) == []
    assert list(target_personas.iterdir()) == []
    args.execute = True
    migration.run(args)
    assert (tmp_path / "tenant" / ".claude-bridge" / "projects" / "-tmp" / "session1.jsonl").read_text() == "session bytes"
    assert stat.S_IMODE((target / "ask_sessions_alpha.enc").stat().st_mode) == 0o660
    assert (target_personas / "alpha.md").read_text() == "secret persona"
    assert stat.S_IMODE((target_personas / "alpha.md").stat().st_mode) == 0o660
    assert stat.S_IMODE((target_personas / ".lang").stat().st_mode) == 0o2770
    assert stat.S_IMODE((target_personas / ".lang/alpha.json").stat().st_mode) == 0o660
    assert "secret persona" not in capsys.readouterr().out
    with pytest.raises(FileExistsError):
        migration.run(args)
    args.force = True
    migration.run(args)
    # a mapped session whose file no longer exists is reported as stale, not an error
    capsys.readouterr()
    (old_maps / "ask_sessions_alpha.enc").write_bytes(b'{"chat":"missing"}')
    migration.run(args)
    assert "Stale mapped sessions without a source file (the worker starts them fresh): 1" in capsys.readouterr().out
