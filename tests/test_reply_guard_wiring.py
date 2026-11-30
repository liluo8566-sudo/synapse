from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from synapse_core.hooks.visible_reply_guard import DEFAULT_REPLY_GUARD_NUDGE
from synapse_core.providers.cc import ClaudeCodeProvider


def _fake_popen():
    fake = MagicMock()
    fake.stdin = MagicMock()
    fake.stdin.closed = False
    fake.stdout = iter([])
    fake.stderr = io.StringIO("")
    fake.poll.return_value = None
    return fake


def _spawn_env(**kwargs) -> dict[str, str]:
    with patch("synapse_core.providers.cc.subprocess.Popen") as Popen:
        Popen.return_value = _fake_popen()
        provider = ClaudeCodeProvider(channel="tg", cwd="/tmp", stderr_log=None, **kwargs)
        provider.spawn()
        return Popen.call_args.kwargs["env"]


def test_spawn_env_carries_nudge_and_skip_prefixes():
    env = _spawn_env(reply_guard_nudge="NUDGE", reply_guard_skip_prefixes=["[群:"])
    assert env["SYNAPSE_REPLY_GUARD_NUDGE"] == "NUDGE"
    assert json.loads(env["SYNAPSE_REPLY_GUARD_SKIP_PREFIXES"]) == ["[群:"]


def test_empty_nudge_overrides_inherited_env(monkeypatch):
    monkeypatch.setenv("SYNAPSE_REPLY_GUARD_NUDGE", "inherited")
    env = _spawn_env()
    assert env["SYNAPSE_REPLY_GUARD_NUDGE"] == ""
    assert json.loads(env["SYNAPSE_REPLY_GUARD_SKIP_PREFIXES"]) == []


def test_tg_config_defaults_and_group_prefix():
    from synapse_tg.config import TgConfig

    cfg = TgConfig()
    assert cfg.reply_guard_nudge == DEFAULT_REPLY_GUARD_NUDGE
    assert cfg.reply_guard_skip_prefixes() == ["[group:"]
    assert TgConfig(group_meta_template="[群:{title} from:{name}({uid})] ").reply_guard_skip_prefixes() == [
        "[群:"
    ]
    assert TgConfig(group_meta_template="").reply_guard_skip_prefixes() == []
    assert TgConfig(group_meta_template="[grp] ").reply_guard_skip_prefixes() == ["[grp] "]


def test_tg_config_loads_nudge_and_empty_disables(tmp_path):
    from synapse_tg.config import load_config

    p = tmp_path / "config.toml"
    p.write_text('[provider]\nreply_guard_nudge = ""\n', encoding="utf-8")
    assert load_config(p).reply_guard_nudge == ""
    p.write_text('[provider]\nreply_guard_nudge = "custom"\n', encoding="utf-8")
    assert load_config(p).reply_guard_nudge == "custom"


def test_tg_make_provider_passes_guard_settings(monkeypatch):
    from synapse_tg import loop as tg_loop
    from synapse_tg.config import TgConfig

    captured: dict = {}

    class _Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(tg_loop, "ClaudeCodeProvider", _Recorder)
    cfg = TgConfig(
        group_meta_template="[群:{title} from:{name}({uid})] ",
        reply_guard_nudge="NUDGE",
        shell_enabled=False,
    )
    stub = SimpleNamespace(
        _cfg=cfg,
        _state=SimpleNamespace(model=None, session_id=None, cc_cwd=None, effort_level=None),
        _shell_fold=lambda sid: None,
    )
    tg_loop.TgLoop._make_provider(stub)
    assert captured["reply_guard_nudge"] == "NUDGE"
    assert captured["reply_guard_skip_prefixes"] == ["[群:"]


def test_wx_config_defaults_and_loads_nudge(tmp_path):
    from synapse_wx.config import Config, load_config

    assert Config().reply_guard_nudge == DEFAULT_REPLY_GUARD_NUDGE
    p = tmp_path / "config.toml"
    p.write_text('[provider]\nreply_guard_nudge = ""\n', encoding="utf-8")
    assert load_config(p).reply_guard_nudge == ""
