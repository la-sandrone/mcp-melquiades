"""session_policy 单元测试（无真实 DB；临时 home + 假 DB）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from melquiades.config import Config
from melquiades.session_policy import (
    ARCHIVED_MODES,
    SessionArchiveIndex,
    SubagentKeys,
    build_source_policy_sql,
    explicit_target_note,
    filter_allowed_sessions,
    get_archive_index,
    reset_archive_cache,
    resolve_archived_mode,
    subagent_keys,
)

ARCHIVED = "session-11111111-1111-4111-8111-111111111111"
MAIN = "session-22222222-2222-4222-8222-222222222222"
SUB_UUID = "33333333-3333-4333-8333-333333333333"
SUB_FULL = "session-" + SUB_UUID


def _write_ws(home: Path, archived, *, version=2, name="workspace") -> Path:
    home.mkdir(parents=True, exist_ok=True)
    storages = home / "storages"
    storages.mkdir(exist_ok=True)
    path = storages / "workspace.json"
    path.write_text(json.dumps({
        "unit": {"name": name, "version": version},
        "global": {"initialized": True, "workspaceIds": [],
                   "archivedSessionIds": list(archived),
                   "pinnedSessionIds": []},
        "tables": {"workspaces": {}},
    }), encoding="utf-8")
    return path


class _FakeDB:
    def __init__(self, paths=()):
        self.paths = list(paths)
        self.calls = []

    def query(self, sql, params=None, readonly=False):
        self.calls.append((sql, tuple(params or ())))
        if "dsh_message_cursor" in sql:
            return [{"log_path": p} for p in self.paths]
        return []


def _cfg(home: Path, *, exclude=True):
    return SimpleNamespace(
        dsh=SimpleNamespace(harness_dir=str(home.parent), exclude_archived_sessions=exclude),
        dsh_home=str(home),
        sessions_path=home / "sessions",
    )


def test_resolve_archived_mode_defaults_and_validation():
    assert resolve_archived_mode("", _cfg(Path("/x"), exclude=True)) == "exclude"
    assert resolve_archived_mode("", _cfg(Path("/x"), exclude=False)) == "include"
    assert resolve_archived_mode("ONLY", _cfg(Path("/x"))) == "only"
    with pytest.raises(ValueError):
        resolve_archived_mode("bogus", _cfg(Path("/x")))
    assert ARCHIVED_MODES == ("exclude", "include", "only")


def test_archive_index_loads_global_archived_ids(tmp_path):
    home = tmp_path / "dsh-domus-0.3.0-rc.2"
    _write_ws(home, [ARCHIVED])
    idx = SessionArchiveIndex([home], current_home=home)
    idx.refresh()
    assert idx.current_archived == frozenset({ARCHIVED})
    assert idx.warnings() == []
    assert idx.status(ARCHIVED).archived is True
    assert idx.status(MAIN).archived is False
    # 前缀写法（显式传入短 id）也能判
    assert idx.status(ARCHIVED[:16]).archived is True


def test_archive_index_reloads_when_file_changes(tmp_path):
    home = tmp_path / "home"
    _write_ws(home, [ARCHIVED])
    idx = SessionArchiveIndex([home], current_home=home)
    assert idx.current_archived == frozenset({ARCHIVED})
    _write_ws(home, [MAIN])
    idx.refresh()
    assert idx.current_archived == frozenset({MAIN})


def test_archive_index_warns_on_malformed_and_version_mismatch(tmp_path):
    bad = tmp_path / "bad"
    (bad / "storages").mkdir(parents=True)
    (bad / "storages" / "workspace.json").write_text("{not json", encoding="utf-8")
    idx = SessionArchiveIndex([bad], current_home=bad)
    idx.refresh()
    assert idx.current_archived == frozenset()
    assert any("读取/解析失败" in w for w in idx.warnings())

    old = tmp_path / "old"
    _write_ws(old, [ARCHIVED], version=1)
    idx2 = SessionArchiveIndex([old], current_home=old)
    idx2.refresh()
    assert idx2.current_archived == frozenset({ARCHIVED})
    assert any("版本" in w for w in idx2.warnings())


def test_missing_workspace_json_with_sessions_warns(tmp_path):
    home = tmp_path / "fresh"
    (home / "sessions" / "--proj--" / "session-x").mkdir(parents=True)
    _write_ws(home, [])
    (home / "storages" / "workspace.json").unlink()
    idx = SessionArchiveIndex([home], current_home=home)
    idx.refresh()
    assert idx.current_archived == frozenset()
    assert any("workspace.json" in w for w in idx.warnings())


def test_subagent_keys_from_cursor_and_dirs(tmp_path):
    db = _FakeDB([
        f"/srv/dsh/sessions/--p--/{SUB_UUID}/session.v4.jsonl.zstd",
        f"/srv/dsh/sessions/--p--/{MAIN}/session.v4.jsonl.zstd",
    ])
    sessions = tmp_path / "sessions" / "--p--" / SUB_UUID
    sessions.mkdir(parents=True)
    keys = subagent_keys(db, tmp_path / "sessions")
    assert keys.bare == frozenset({SUB_UUID})
    assert keys.prefixed == frozenset({SUB_FULL})
    assert keys.contains(SUB_UUID) and keys.contains(SUB_FULL)
    assert not keys.contains(MAIN)


def test_build_source_policy_sql_modes():
    # 用桩对象替代索引，专注 SQL 形状
    class _Idx:
        def archived_variants(self):
            return (ARCHIVED, "11111111-1111-4111-8111-111111111111")
    sub = SubagentKeys(frozenset({SUB_UUID}), frozenset({SUB_FULL}))
    sql, params = build_source_policy_sql("messages", "exclude", "m", _Idx(), sub)
    assert "m.session_id NOT IN" in sql
    assert ARCHIVED in params and SUB_FULL in params
    sql2, params2 = build_source_policy_sql("messages", "only", "", _Idx(), sub)
    assert sql2.startswith("session_id IN") and "session_id NOT IN" in sql2
    sql3, params3 = build_source_policy_sql("compactions", "include", "", _Idx(), sub)
    assert sql3 == "dsh_session NOT IN (?,?)"
    assert params3 == (SUB_UUID, SUB_FULL)
    assert build_source_policy_sql("draftpad", "exclude", "", _Idx(), sub) == ("", ())


def test_filter_allowed_sessions_and_explicit_note(tmp_path):
    home = tmp_path / "home"
    _write_ws(home, [ARCHIVED])
    db = _FakeDB([f"{home}/sessions/--p--/{SUB_UUID}/session.v4.jsonl.zstd"])
    reset_archive_cache()
    cfg = _cfg(home, exclude=True)
    allowed = [ARCHIVED, SUB_FULL, MAIN]
    filtered, warns = filter_allowed_sessions(allowed, cfg, db)
    assert filtered == [MAIN]
    assert warns == []
    filtered2, _ = filter_allowed_sessions(allowed, _cfg(home, exclude=False), db)
    assert filtered2 == [ARCHIVED, MAIN]  # include 仍排除 subagent
    exempted, _ = filter_allowed_sessions(
        allowed, cfg, db, exempt_ids=[ARCHIVED, SUB_FULL])
    assert exempted == allowed  # 显式点名的会话放行（仍由上层贴警告）
    reset_archive_cache()

    idx = get_archive_index(cfg)
    sub = SubagentKeys(frozenset({SUB_UUID}), frozenset({SUB_FULL}))
    note = explicit_target_note(idx, ARCHIVED, db=db, subagent=sub)
    assert "已归档" in note
    note2 = explicit_target_note(idx, SUB_FULL, db=db, subagent=sub)
    assert "subagent" in note2
    from melquiades.session_policy import brief_archive_warning
    assert "已归档" in brief_archive_warning(idx, ARCHIVED, db=db, subagent=sub)
    assert "subagent" in brief_archive_warning(idx, SUB_FULL, db=db, subagent=sub)
    reset_archive_cache()


def test_config_dsh_exclude_flag_loads_and_validates(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("dsh:\n  exclude_archived_sessions: false\n", encoding="utf-8")
    cfg = Config.load(str(p))
    assert cfg.dsh.exclude_archived_sessions is False
    p.write_text("dsh:\n  exclude_archived_sessions: not-a-bool\n", encoding="utf-8")
    with pytest.raises(ValueError):
        Config.load(str(p))


def test_omnibus_applies_policy_to_like_and_fulltext_side_table():
    from melquiades.omnibus import OmnibusSearcher

    class _Idx:
        def archived_variants(self):
            return (ARCHIVED, "11111111-1111-4111-8111-111111111111")

    class _Retr:
        def __init__(self, db):
            self._db = db
            self._cfg = None

    sub = SubagentKeys(frozenset({SUB_UUID}), frozenset({SUB_FULL}))
    policy = ("exclude", _Idx(), sub)
    db = _FakeDB()
    s = OmnibusSearcher(_Retr(db))
    s._specs["messages"]["fts_table"] = "dsh_message_fts"
    s._like("messages", "quantum", 5, "", policy)
    like_sql = " ".join(c[0] for c in db.calls)
    assert "dsh_message.session_id NOT IN" in like_sql
    assert any(ARCHIVED in c[1] for c in db.calls)
    db.calls.clear()
    s._fulltext("messages", "量子退火", 5, None, "", policy)
    ft_sql = " ".join(c[0] for c in db.calls)
    assert "JOIN dsh_message m" in ft_sql
    assert "m.session_id NOT IN" in ft_sql
    assert any(ARCHIVED in c[1] for c in db.calls)


def test_server_tools_expose_archived_parameter():
    import inspect
    from melquiades import server

    for fn in (server.omnia_search, server.session_grep_quote, server.archive_find):
        assert "archived" in inspect.signature(fn).parameters
