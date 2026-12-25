"""检索面治理（2026-12-25 P1）：messages 默认 core，aux 单独通道。"""
from __future__ import annotations

from types import SimpleNamespace

from melquiades.config import SearchConfig
from melquiades.omnibus import OmnibusHit, OmnibusSearcher


class _StubDB:
    def __init__(self):
        self.calls = []

    def query(self, sql, params=(), readonly=False):
        self.calls.append((sql, tuple(params)))
        return []


def _searcher(with_cfg=True):
    cfg = None
    if with_cfg:
        cfg = SimpleNamespace(dsh_home=None, dsh=None, search=SearchConfig())

    class _Retr:
        def __init__(self):
            self._db = _StubDB()
            self._cfg = cfg

    return OmnibusSearcher(_Retr())


def test_event_filter_core_excludes_aux_events():
    s = _searcher()
    sql, params = s._event_filter_sql("messages", "core", "m")
    assert "m.ev_type IN" in sql and "m.kind = 'text'" in sql
    assert "user/message" in params and "assistant/message" in params
    assert "tool/call" in params
    aux_sql, _ = s._event_filter_sql("messages", "aux", "m")
    assert "NOT" in aux_sql and "m.ev_type IN" in aux_sql
    all_sql, _ = s._event_filter_sql("messages", "all", "m")
    assert "kind = 'text'" not in all_sql and "m.ev_type IN" in all_sql


def test_source_extra_combines_surface_and_session():
    s = _searcher()
    sql, params = s._source_extra("messages", "abc", "core")
    assert "kind = 'text'" in sql and "session_id LIKE ?" in sql
    assert params[-1] == "session-abc%"


def test_search_accepts_messages_aux_pseudo_source():
    s = _searcher(with_cfg=False)
    res = s.search("x", limit=5, sources=["messages_aux"], modes=["like"])
    assert res["stats"]["messages_surface"] == "aux"
    assert "messages" in res["stats"]["sources"]
    res = s.search("x", limit=5, sources=["messages", "messages_aux"], modes=["like"])
    assert res["stats"]["messages_surface"] == "all"
    res = s.search("x", limit=5, modes=["like"])
    assert res["stats"]["messages_surface"] == "core"


def test_search_min_limit_five(monkeypatch):
    s = _searcher(with_cfg=False)
    fake = [OmnibusHit(source="messages", record_id=f"m{i}", score=1.0 - i * 0.01,
                       matched_by=["fulltext"]) for i in range(8)]
    monkeypatch.setattr(s, "_fulltext", lambda *a, **k: list(fake))
    res = s.search("x", limit=2, sources=["messages"], modes=["fulltext"])
    assert len(res["hits"]) >= 5
    assert res["stats"]["per_route_limit"] == 5


def test_all_surface_fetches_core_and_aux_separately(monkeypatch):
    s = _searcher(with_cfg=False)
    calls = []

    def fake(source, query, limit, diag=None, in_session="", policy_ctx=None,
             surface="core"):
        calls.append(surface)
        return [OmnibusHit(source="messages", record_id=f"{surface}-{i}",
                           score=1.0 - i * 0.05, matched_by=["fulltext"],
                           meta={"ev_type": "user/message" if surface == "core"
                                 else "tool/call", "kind": "text"})
                for i in range(3)]

    monkeypatch.setattr(s, "_fulltext", fake)
    res = s.search("x", limit=5, sources=["messages", "messages_aux"],
                   modes=["fulltext"])
    assert calls == ["core", "aux"]
    assert {h.meta.get("surface") for h in res["hits"]} == {"core", "aux"}
