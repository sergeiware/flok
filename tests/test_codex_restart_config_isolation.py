"""Codex-specific configuration must not affect other restart clients."""

import pytest

from ai_cli import session_restart as restart


def test_invalid_codex_adapter_is_only_rejected_on_codex_path(tmp_path, monkeypatch):
    monkeypatch.setattr(restart.config, "get_xdg_config_home", lambda: tmp_path)
    root = tmp_path / "restart-session.d"
    root.mkdir()
    (root / "adapter.toml").write_text("[codex_idle]\n", encoding="utf-8")
    assert restart.load_commands() == {}
    with pytest.raises(restart.Refusal, match="config"):
        restart.load_commands(include_codex=True)
