"""Permanent session identities through real registry transactions."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import UUID

import pytest
from name_fleet import HOST, HOST_ALIAS, NAMES, REPO, build_fleet, publish_list

from ai_cli import name_registry as reg

pytestmark = pytest.mark.usefixtures("registry_backend")
SLOT = reg.Slot(repo=REPO, repo_alias=REPO, host_alias=HOST_ALIAS, label=None, machine=HOST, client="claude-code")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    return build_fleet(tmp_path, monkeypatch)


def _claim(registry, name):
    return reg.reserve_hand_chosen(registry, name, SLOT, add=False, via="test", added_by="test", words=frozenset())


def _rename(registry, title, name, *, slot=SLOT):
    return reg.reserve_for_migration(
        registry, slot, title, name=name, max_length=None, words=frozenset(), reserved_names=frozenset()
    )


def _assert_uuid4(value):
    parsed = UUID(value)
    assert parsed.version == 4 and str(parsed) == value


def test_given_session_and_label_reservations_when_committed_then_their_ids_are_distinct_uuid4s(fleet):
    session = _claim(fleet.registry, "cleo")
    label = reg.reserve_label(fleet.registry, SLOT, "review-demo")
    rows = fleet.rows()

    for reservation in (session, label):
        stored = rows[reservation.name]
        assert stored["schema"] == 2
        _assert_uuid4(stored["session_id"])
        assert stored == reservation.row
    assert rows[session.name]["session_id"] != rows[label.name]["session_id"]


def test_given_two_concurrent_claims_when_one_wins_then_only_its_id_is_stored(fleet):
    writers = (fleet.registry, fleet.other_machine())
    ready = Barrier(len(writers), timeout=30)

    def claim(registry):
        ready.wait()
        try:
            return _claim(registry, "cleo")
        except reg.HandChosenRefusedError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=len(writers)) as pool:
        outcomes = list(pool.map(claim, writers))

    [winner] = [outcome for outcome in outcomes if isinstance(outcome, reg.Reservation)]
    [loser] = [outcome for outcome in outcomes if isinstance(outcome, reg.HandChosenRefusedError)]
    assert loser.verdict == "held"
    assert winner.row == fleet.rows()["cleo"]
    _assert_uuid4(winner.row["session_id"])


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("session", "session_id"),
        ("label", "session_id"),
        ("spare", "must have no session_id"),
        ("duplicate", "duplicate session_id"),
    ],
)
def test_given_an_invalid_id_when_written_with_another_row_then_the_entire_change_is_refused(fleet, kind, reason):
    row = _claim(fleet.registry, "cleo").row
    label = reg.reserve_label(fleet.registry, SLOT, "review-demo").row
    spare = reg.spare_row(name="dora", host_alias=HOST_ALIAS, machine=HOST)
    session_without_id = dict(row)
    label_without_id = dict(label)
    for hold in (session_without_id, label_without_id):
        if "session_id" in hold:
            hold["session_id"] = None
    bad_row = {
        "session": session_without_id,
        "label": label_without_id,
        "spare": {**spare, "session_id": "1b81ab7c-280f-40de-82cf-e8083cee7c54"},
        "duplicate": {**row, "token": "dora", "name": "dora", "title": SLOT.title_for("dora")},
    }[kind]
    before = fleet.rows()
    extra = reg.spare_row(name="bert", host_alias=HOST_ALIAS, machine=HOST)
    writes: dict[str, bytes | None] = {reg.row_path(hold["token"]): reg.encode_json(hold) for hold in (extra, bad_row)}

    with pytest.raises(reg.WriteRefusedError, match=reason):
        fleet.registry.transact(lambda _: reg.Change(writes, "test invalid identity"))

    assert fleet.rows() == before


def test_given_a_reserved_session_when_retitled_and_recovered_then_it_keeps_its_id(fleet):
    first = _claim(fleet.registry, "cleo")
    reserved = _rename(fleet.registry, first.title, first.name, slot=replace(SLOT, host_alias="new"))
    reg.mark_migration_incomplete(
        fleet.registry, first.title, HOST, [{"kind": "worktree", "identifier": f".worktrees/{reserved.title}"}]
    )
    held = fleet.rows()[first.name]
    assert reg.complete_migration(fleet.registry, first.title, HOST)
    complete = fleet.rows()[first.name]

    assert complete["title"] == reserved.title
    assert held["session_id"] == complete["session_id"] == first.row["session_id"]


def test_given_a_registered_rename_when_recovery_is_pending_then_both_names_stay_held(fleet):
    first = _claim(fleet.registry, "cleo")
    reserved = _rename(fleet.registry, first.title, "dora")
    reg.mark_migration_incomplete(
        fleet.registry, first.title, HOST, [{"kind": "worktree", "identifier": f".worktrees/{reserved.title}"}]
    )
    pending = fleet.rows()

    assert pending[first.name] == first.row
    assert pending[reserved.name]["kind"] == "session"
    assert pending[reserved.name]["state"] == "migration-incomplete"
    assert pending[reserved.name]["title"] == reserved.title

    assert reg.complete_migration(fleet.registry, first.title, HOST)
    complete = fleet.rows()
    assert first.name not in complete
    assert complete[reserved.name]["title"] == reserved.title


@pytest.mark.registry_backends("git")
def test_given_an_unknown_policy_when_reserving_a_label_then_the_git_registry_refuses(fleet):
    policy = {**fleet.registry.snapshot().policy, "schema": 3}
    publish_list(fleet.registry, NAMES, policy, "future policy")
    before = fleet.tip()

    with pytest.raises(reg.PolicyUnknownError, match="update ai-cli-utils"):
        reg.reserve_label(fleet.registry, SLOT, "review-demo")

    assert fleet.tip() == before


@pytest.mark.registry_backends("git")
def test_given_rows_from_before_session_ids_when_assigned_then_each_gets_one_in_a_single_commit(fleet):
    _claim(fleet.registry, "cleo")
    reg.reserve_label(fleet.registry, SLOT, "review-demo")
    old = {
        token: {key: value for key, value in {**row, "schema": 1}.items() if key != "session_id"}
        for token, row in fleet.rows().items()
    }
    change = reg.Change({reg.row_path(token): reg.encode_json(row) for token, row in old.items()}, "old rows")
    fleet.registry._push(fleet.registry._commit(fleet.registry.snapshot().tip, change))
    before = fleet.tip()

    assert reg.assign_session_ids(fleet.registry, dry_run=True) == sorted(old)
    assert fleet.tip() == before
    assigned = reg.assign_session_ids(fleet.registry)

    rows = fleet.rows()
    assert assigned == sorted(old)
    assert len({row["session_id"] for row in rows.values()}) == len(old)
    for row in rows.values():
        assert row["schema"] == 2
        _assert_uuid4(row["session_id"])
    assert reg.assign_session_ids(fleet.registry) == []


@pytest.fixture
def legacy_spares(fleet):
    rows = {name: reg.spare_row(name=name, host_alias=HOST_ALIAS, machine=HOST) for name in ("cleo", "dora")}
    if isinstance(fleet.registry, reg.GitRegistry):
        rows = {
            token: {key: value for key, value in {**row, "schema": 1}.items() if key != "session_id"}
            for token, row in rows.items()
        }
        change = reg.Change({reg.row_path(token): reg.encode_json(row) for token, row in rows.items()}, "legacy spares")
        fleet.registry._push(fleet.registry._commit(fleet.registry.snapshot().tip, change))
    else:
        fleet.registry.transact(
            lambda _: reg.Change({reg.row_path(token): reg.checked_row(row) for token, row in rows.items()}, "spares")
        )
    return fleet.registry.snapshot()


@pytest.mark.registry_backends("git", "sqlite")
def test_given_legacy_spares_when_claimed_then_only_the_claimed_row_is_upgraded(fleet, legacy_spares):
    first = _claim(fleet.registry, "cleo")
    after = fleet.registry.snapshot()

    assert first.row == after.rows["cleo"]
    assert first.row["schema"] == reg.ROW_SCHEMA
    _assert_uuid4(first.row["session_id"])
    assert after.rows["dora"] == legacy_spares.rows["dora"]
    assert after.blobs["dora"] == legacy_spares.blobs["dora"]
    reserved = _rename(fleet.registry, first.title, first.name, slot=replace(SLOT, host_alias="new"))
    assert reg.complete_migration(fleet.registry, first.title, HOST)
    assert reserved.row["session_id"] == first.row["session_id"] == fleet.rows()["cleo"]["session_id"]


@pytest.mark.registry_backends("git")
def test_given_a_future_spare_when_claimed_then_it_is_refused_without_writes(fleet, legacy_spares):
    row = {**legacy_spares.rows["cleo"], "schema": reg.ROW_SCHEMA + 1, "session_id": None}
    change = reg.Change({reg.row_path("cleo"): reg.encode_json(row)}, "future spare")
    fleet.registry._push(fleet.registry._commit(fleet.registry.snapshot().tip, change))
    before = fleet.tip()

    with pytest.raises(reg.WriteRefusedError, match="update ai-cli-utils"):
        _claim(fleet.registry, "cleo")

    assert fleet.tip() == before


@pytest.mark.registry_backends("git", "sqlite")
def test_given_a_legacy_spare_when_activated_offline_then_publication_upgrades_only_that_row(fleet, legacy_spares):
    first = reg.take_spare(fleet.registry, SLOT, name="cleo")
    with reg.spool_lock(5):
        assert reg.publish_spool(fleet.registry, HOST) == ["cleo"]
    after = fleet.registry.snapshot()

    assert after.rows["cleo"] == first.row
    assert after.rows["cleo"]["schema"] == reg.ROW_SCHEMA
    _assert_uuid4(first.row["session_id"])
    assert after.blobs["dora"] == legacy_spares.blobs["dora"]
    assert reg.read_spool() == {}


@pytest.mark.registry_backends("git")
@pytest.mark.parametrize("kind", ["session", "label"])
@pytest.mark.parametrize("keep_id", [False, True])
def test_given_a_legacy_hold_when_moved_then_its_schema_and_identity_are_preserved(fleet, kind, keep_id):
    first = (
        _claim(fleet.registry, "cleo") if kind == "session" else reg.reserve_label(fleet.registry, SLOT, "review-demo")
    )
    old = {**first.row, "schema": 1}
    if not keep_id:
        old.pop("session_id")
    change = reg.Change({reg.row_path(first.name): reg.encode_json(old)}, "legacy hold")
    fleet.registry._push(fleet.registry._commit(fleet.registry.snapshot().tip, change))

    reg.reassign_name(fleet.registry, first.name, "box-two", "move session", known_hosts=frozenset({"box-two"}))
    moved = fleet.rows()[first.name]

    assert moved["schema"] == reg.ROW_SCHEMA
    assert moved["machine"] == "box-two"
    _assert_uuid4(moved["session_id"])
    if keep_id:
        assert moved["session_id"] == first.row["session_id"]


@pytest.mark.registry_backends("git")
def test_given_a_future_hold_when_retitled_then_it_is_refused_without_writes(fleet):
    first = _claim(fleet.registry, "cleo")
    row = {**first.row, "schema": reg.ROW_SCHEMA + 1}
    change = reg.Change({reg.row_path(first.name): reg.encode_json(row)}, "future hold")
    fleet.registry._push(fleet.registry._commit(fleet.registry.snapshot().tip, change))
    before = fleet.tip()

    with pytest.raises(reg.WriteRefusedError, match="update ai-cli-utils"):
        _rename(fleet.registry, first.title, first.name, slot=replace(SLOT, host_alias="new"))

    assert fleet.tip() == before
