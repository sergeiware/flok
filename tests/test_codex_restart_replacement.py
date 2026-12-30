"""A Codex replacement must prove every part of the restart contract."""

from dataclasses import replace

import pytest

from ai_cli.session_restart import CodexPublisherEvidence, CodexRestartIdentity, codex_replacement_proved


@pytest.fixture
def old():
    return CodexRestartIdentity("cx-example", "%42", "thread-1", "generation-1", 123, 9.0)


def test_same_thread_new_process_version_and_publisher_pass(old):
    assert codex_replacement_proved(
        old,
        CodexPublisherEvidence("old", "1.0.0"),
        replace(old, pid=124, started_at=10.0),
        CodexPublisherEvidence("new", "2.0.0"),
        "2.0.0",
    )


@pytest.mark.parametrize(
    "change", ["same_process", "wrong_thread", "wrong_pane", "wrong_session", "old_publisher", "wrong_version"]
)
def test_incomplete_replacement_is_never_verified(old, change):
    new = replace(old, pid=124, started_at=10.0)
    publisher = CodexPublisherEvidence("new", "2.0.0")
    if change == "same_process":
        new = old
    elif change == "wrong_thread":
        new = replace(new, thread="other")
    elif change == "wrong_pane":
        new = replace(new, pane="%43")
    elif change == "wrong_session":
        new = replace(new, session="cx-other")
    elif change == "old_publisher":
        publisher = CodexPublisherEvidence("old", "2.0.0")
    elif change == "wrong_version":
        publisher = CodexPublisherEvidence("new", "1.0.0")
    assert not codex_replacement_proved(old, CodexPublisherEvidence("old", "1.0.0"), new, publisher, "2.0.0")
