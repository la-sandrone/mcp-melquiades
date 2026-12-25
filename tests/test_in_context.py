"""
文件名: tests/test_in_context.py
摘要: 「在窗口」口径（DESIGN #32）与新参数名的契约测试。
依赖: pytest

为什么这个文件存在（2026-11-28）：
  原先 omnia_search 的 in_context 参数**叫 session**，与 compaction_grep(session=) 同名反义：
  前者指「我是谁」，后者指「搜哪一场」。用户说「在 session-X 里搜这句话」时，
  把 X 传给 omnia_search(session=X) 会把**要找的东西**标成「我已经有了」并后置。
  那次翻车的链路见 CHANGELOG 2026-11-28。本文件把两条护栏钉死：
    ① 参数名不得回退（in_session / my_session，没有 session）；
    ② my_session 只能是**自己**：他人会话的命中，in_context 恒 False。
"""

from __future__ import annotations

import inspect
import json

from melquiades.omnibus import OmnibusHit, OmnibusSearcher


class _StubDB:
    """只回答 dsh_compaction.shadowed_seqs 的最小桩。"""

    def __init__(self, shadowed: list[int]):
        self.shadowed = shadowed
        self.calls: list[tuple[str, tuple]] = []

    def query(self, sql, params=(), readonly=False):
        self.calls.append((sql, tuple(params)))
        if "dsh_compaction" in sql:
            return [{"shadowed_seqs": json.dumps(self.shadowed)}]
        return []


class _StubRetriever:
    def __init__(self, db):
        self._db = db
        self._cfg = None


def _hit(session_id: str, seq: int) -> OmnibusHit:
    return OmnibusHit(source="messages", record_id=f"g{seq}", score=1.0,
                      meta={"session_id": session_id, "seq": seq})


# ── ① 参数名契约（不许回退成 session）────────────────────────────────


def test_search_signature_has_in_session_and_my_session_not_session():
    params = inspect.signature(OmnibusSearcher.search).parameters
    assert "in_session" in params
    assert "my_session" in params
    assert "session" not in params, "session 已废弃：两个语义相反的参数不许再同名（防呆只在工具层）"


def test_server_tool_signature_matches():
    from melquiades import server

    params = inspect.signature(server.omnia_search).parameters
    assert "in_session" in params
    assert "my_session" in params
    # ★ session 仍在签名里，但它是一条**防呆线**（传了就报错），不是兼容别名：
    #   实测过更坏的情形 —— 客户端把不认识的参数静默丢掉，于是「以为限定了一场，
    #   其实搜了全库」，而结果看起来完全正常。
    out = server.omnia_search(query="任意", session="9ec27135")
    assert out.startswith("ERROR:"), out[:80]
    assert "in_session" in out and "my_session" in out


# ── ② my_session 只能是「自己」──────────────────────────────────────


def test_my_session_marks_unshadowed_hits():
    me = "session-fc815d60-8bf2-4723-b2fb-d64ce5829a55"
    db = _StubDB(shadowed=[10, 11])
    s = OmnibusSearcher(_StubRetriever(db))
    # 窗口起点 = max(遮蔽 seq) + 1 = 12 ⇒ 12 在窗口内、10 不在；
    # 7 虽不在遮蔽集里但我们已把判据改成「窗口起点之后」——压缩点之前的都不算。
    merged = {
        ("messages", "g7"): _hit(me, 7),
        ("messages", "g10"): _hit(me, 10),
        ("messages", "g12"): _hit(me, 12),
    }
    n_ic, n_shadow = s._mark_in_context(merged, me)
    assert n_shadow == 2
    assert n_ic == 1                                   # 只有 seq=12 在窗口内
    assert merged[("messages", "g7")].in_context is False
    assert merged[("messages", "g10")].in_context is False
    assert merged[("messages", "g12")].in_context is True


def test_mark_only_targets_given_session():
    """判据本身只标注**传入的那个会话**；其他会话的命中恒 False。

    ⚠ 注意这条护栏的边界：它防不住「把别人的会话当自己传进来」——
      那种误用由**参数名**（my_session）与 staleness 提示共同兜住，见下。
    """
    me = "session-aaaaaaaa-0000-0000-0000-000000000000"
    other = "session-9ec27135-fd6f-4f21-9304-4b048a0007d6"
    db = _StubDB(shadowed=[])
    s = OmnibusSearcher(_StubRetriever(db))
    merged = {
        ("messages", "gmine"): _hit(me, 1),
        ("messages", "gother"): _hit(other, 4282),
    }
    n_ic, _ = s._mark_in_context(merged, me)
    assert merged[("messages", "gmine")].in_context is True
    assert merged[("messages", "gother")].in_context is False
    assert n_ic == 1


def test_mixed_sessions_only_my_own_can_be_marked():
    me = "session-aaaaaaaa-0000-0000-0000-000000000000"
    other = "session-bbbbbbbb-1111-1111-1111-111111111111"
    db = _StubDB(shadowed=[])
    s = OmnibusSearcher(_StubRetriever(db))
    merged = {
        ("messages", "gmine"): _hit(me, 1),
        ("messages", "gother"): _hit(other, 2),
    }
    n_ic, _ = s._mark_in_context(merged, me)
    assert merged[("messages", "gmine")].in_context is True
    assert merged[("messages", "gother")].in_context is False
    assert n_ic == 1


def test_non_message_sources_are_never_marked():
    me = "session-aaaaaaaa-0000-0000-0000-000000000000"
    db = _StubDB(shadowed=[])
    s = OmnibusSearcher(_StubRetriever(db))
    h = OmnibusHit(source="draftpad", record_id="1", score=1.0,
                   meta={"session_id": me, "seq": 1})
    n_ic, _ = s._mark_in_context({("draftpad", "1"): h}, me)
    assert h.in_context is False and n_ic == 0


# ── ③ in_session 是「检索域」，且只在 messages 生效 ────────────────


def test_session_extra_only_for_messages():
    s = OmnibusSearcher(_StubRetriever(_StubDB([])))
    # 前缀（短于 44）走 LIKE：库里是 44 字符，精确匹配会把 8 位前缀变成假否定
    assert s._session_extra("messages", "abc") == ("session_id LIKE ?", ("session-abc%",))
    # compactions 的列名与格式都不同（裸 uuid），必须分开写
    assert s._session_extra("compactions", "abc") == ("dsh_session LIKE ?", ("abc%",))
    # draftpad 不限定：草稿纸是跨会话账本
    assert s._session_extra("draftpad", "abc") == ("", ())
    assert s._session_extra("messages", "") == ("", ())


def test_session_extra_does_not_double_prefix():
    s = OmnibusSearcher(_StubRetriever(_StubDB([])))
    _sql, params = s._session_extra("messages", "session-abc")
    assert params == ("session-abc%",)
    # 完整 44 字符 ⇒ 精确匹配，不再 LIKE
    full = "session-9ec27135-fd6f-4f21-9304-4b048a0007d6"
    sql_full, params_full = s._session_extra("messages", full)
    assert sql_full == "session_id = ?" and params_full == (full,)


def test_source_extra_combines_whitelist_and_session():
    s = OmnibusSearcher(_StubRetriever(_StubDB([])))
    # 配置文件不可用时 ev_type 白名单为空 ⇒ 只剩会话限定，且必须原样带前缀
    sql, params = s._source_extra("messages", "abc")
    assert "session_id LIKE ?" in sql
    assert params == ("session-abc%",)


# ── ④ 侧表必须 JOIN，不许「先取 top-k 再过滤」──────────────────────


def test_vec_side_table_with_in_session_joins_main_table():
    """向量路的**侧表**分支也必须 JOIN（2026-11-28 实测漏过这一支）。

    症状比空手更坏：其余路都限定住了，只有向量路漏 —— 于是结果「有点相关」，
    但全来自别的会话，看起来像正常命中。
    """
    db = _StubDB([])
    s = OmnibusSearcher(_StubRetriever(db))
    s._specs["messages"]["vec_table"] = "dsh_message_vec"   # 强制走侧表分支
    s._vec("messages", [0.0] * 4, 5, "abc")
    sql = " ".join(c[0] for c in db.calls)
    assert "JOIN" in sql
    assert "session_id LIKE ?" in sql


def test_vec_side_table_without_in_session_has_no_join():
    db = _StubDB([])
    s = OmnibusSearcher(_StubRetriever(db))
    s._specs["messages"]["vec_table"] = "dsh_message_vec"
    s._vec("messages", [0.0] * 4, 5, "")
    sql = " ".join(c[0] for c in db.calls)
    assert "JOIN" not in sql


def test_fulltext_with_in_session_joins_main_table():
    db = _StubDB([])
    s = OmnibusSearcher(_StubRetriever(db))
    s._specs["messages"]["fts_table"] = "dsh_message_fts"   # 强制走侧表分支
    s._fulltext("messages", "拉美革命历史", 5, None, "abc")
    sql = " ".join(c[0] for c in db.calls)
    assert "JOIN" in sql, "带会话限定时必须 JOIN 主表，否则限定会被 top-k 截断吃掉"
    assert "session_id LIKE ?" in sql


def test_fulltext_without_in_session_has_no_join():
    db = _StubDB([])
    s = OmnibusSearcher(_StubRetriever(db))
    s._specs["messages"]["fts_table"] = "dsh_message_fts"
    s._fulltext("messages", "拉美革命历史", 5, None, "")
    sql = " ".join(c[0] for c in db.calls)
    assert "JOIN" not in sql

# ── ⑤ staleness 提示（误用的可见化护栏）──────────────────────────────


class _AgeDB:
    def __init__(self, last):
        self.last = last

    def query_one(self, sql, params=()):
        return {"t": self.last}


def test_staleness_note_flags_old_session():
    import datetime as dt

    from melquiades.omnibus import session_staleness_note

    old = dt.datetime.now() - dt.timedelta(hours=30)
    note = session_staleness_note(_AgeDB(old), "session-9ec27135")
    assert "in_session" in note       # 必须指路到正确的参数
    assert "my_session" in note


def test_staleness_note_silent_for_fresh_session():
    import datetime as dt

    from melquiades.omnibus import session_staleness_note

    fresh = dt.datetime.now() - dt.timedelta(minutes=2)
    assert session_staleness_note(_AgeDB(fresh), "session-x") == ""


def test_staleness_note_silent_without_db():
    from melquiades.omnibus import session_staleness_note

    assert session_staleness_note(None, "session-x") == ""
    assert session_staleness_note(_AgeDB(None), "session-x") == ""
