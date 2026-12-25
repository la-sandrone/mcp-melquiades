"""fork 家族 canonical 表（2026-12-25 P1）纯逻辑测试。"""
from __future__ import annotations

from melquiades.fork_family import assemble_fork_rows


def test_assemble_family_canonical_parent_depth():
    meta = {
        "session-root": {"inherited": 0, "created": 100},
        "session-p": {"inherited": 5, "created": 200},
        "session-c1": {"inherited": 8, "created": 300},
        "session-c2": {"inherited": 8, "created": 310},
        "session-solo": {"inherited": 0, "created": 50},
    }
    edges = {
        "session-p": {"session-root"},
        "session-c1": {"session-p", "session-c2"},
        "session-c2": {"session-p", "session-c1"},
    }
    rows = assemble_fork_rows(meta, edges)
    by = {r["session_id"]: r for r in rows}
    assert by["session-root"]["family_id"] == "session-root"
    assert by["session-root"]["is_canonical"] == 1
    assert by["session-root"]["depth"] == 0
    assert by["session-p"]["parent_session_id"] == "session-root"
    assert by["session-p"]["depth"] == 1
    assert by["session-c1"]["family_id"] == "session-root"
    assert by["session-c1"]["parent_session_id"] == "session-p"
    assert by["session-c1"]["depth"] == 2
    assert by["session-c1"]["family_size"] == 4
    assert by["session-c1"]["is_canonical"] == 0
    assert by["session-solo"]["family_id"] == "session-solo"
    assert by["session-solo"]["family_size"] == 1
    assert by["session-solo"]["parent_session_id"] is None


def test_bare_uuid_is_normalized_and_earliest_root_wins():
    meta = {
        "aaaaaaaa-0000-0000-0000-000000000000": {"inherited": 0, "created": 200},
        "session-bbbbbbbb-0000-0000-0000-000000000000": {"inherited": 0, "created": 100},
    }
    rows = assemble_fork_rows(meta, {})
    by = {r["session_id"]: r for r in rows}
    a = by["session-aaaaaaaa-0000-0000-0000-000000000000"]
    assert a["parent_session_id"] is None
    # 无共享边 → 各自成家族；各自 canonical
    assert a["family_size"] == 1 and a["is_canonical"] == 1