"""Tests for T3 session link generation in the session list."""

from __future__ import annotations

from ai_cli import t3


def test_session_link_uses_configured_t3_public_host():
    link = t3.session_link("demo-session", {"t3": {"public_host": "t3.example.test"}})
    assert link == "https://t3.example.test/s/demo-session"


def test_session_link_reads_harness_routes_toml(tmp_path, monkeypatch):
    routes = tmp_path / "config/apps-gateway/routes.toml"
    routes.parent.mkdir(parents=True)
    routes.write_text('[t3_door]\nhost = "t3.private.example"\n', encoding="utf-8")
    monkeypatch.setenv("AI_HARNESS_ROOT", str(tmp_path))
    assert t3.session_link("Setup check cl1", {}) == "https://t3.private.example/s/Setup%20check%20cl1"
    assert "https://t3.private.example/s/demo" in t3.describe({"title": "demo", "threadId": "mcp:1"}, {})
