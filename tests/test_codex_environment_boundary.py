"""The suite isolates launcher identities even without an opt-in marker."""

import os

from ai_cli import codex_session

NAMES = (codex_session.SLOT_RECORD_ENV, codex_session.LAUNCH_TOKEN_ENV, codex_session.ATTACHED_ENV)


def test_independent_test_starts_without_parent_identity_and_can_set_its_own(monkeypatch):
    assert all(name not in os.environ for name in NAMES)
    for name in NAMES:
        monkeypatch.setenv(name, "local-test-value")
    assert all(os.environ[name] == "local-test-value" for name in NAMES)


def test_next_independent_test_also_starts_without_identity():
    assert all(name not in os.environ for name in NAMES)
