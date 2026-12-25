"""内容折叠（P0-1）：同 body_sha256 的 fork 副本只留一条代表。"""
from __future__ import annotations

from melquiades.omnibus import (
    CONTENT_FOLD_FETCH_FACTOR,
    OmnibusHit,
    _fold_content_copies,
    format_hits,
)


def _msg(guid, session, seq, sha, score=1.0, matched=None):
    return OmnibusHit(
        source="messages", record_id=guid, score=score,
        matched_by=list(matched or ["fulltext"]), snippet="x",
        meta={"session_id": session, "seq": seq, "body_sha256": sha,
              "ev_type": "tool/result", "kind": "text", "ev_time": "t"},
    )


def test_fold_collapses_same_body_and_keeps_copies():
    hits = [
        _msg("g1", "session-a", 1, "sha1", 0.9, ["vector"]),
        _msg("g2", "session-b", 1, "sha1", 0.8, ["fulltext"]),
        _msg("g3", "session-c", 1, "sha1", 0.7, ["vector"]),
        _msg("g4", "session-d", 2, "sha2", 0.6, ["fulltext"]),
    ]
    kept, folded = _fold_content_copies(hits)
    assert folded == 2
    assert [h.record_id for h in kept] == ["g1", "g4"]
    assert len(kept[0].meta["copies"]) == 2
    assert kept[0].score == 0.9
    assert set(kept[0].matched_by) == {"vector", "fulltext"}
    assert "copies" not in kept[1].meta or kept[1].meta["copies"] == []


def test_fold_leaves_other_sources_untouched():
    d1 = OmnibusHit(source="draftpad", record_id="1", score=1.0,
                    meta={"session_id": "s"})
    d2 = OmnibusHit(source="draftpad", record_id="2", score=1.0,
                    meta={"session_id": "s"})
    kept, folded = _fold_content_copies([d1, d2])
    assert kept == [d1, d2] and folded == 0


def test_format_hits_shows_copy_count():
    h = _msg("g1", "session-a", 1, "sha1", 0.9)
    other = _msg("g2", "session-b", 1, "sha1", 0.8)
    h.meta["copies"] = [{"session_id": "session-b", "seq": 1, "guid": "g2"}]
    out = format_hits({"hits": [h], "stats": {"sources": {"messages": 1},
                                              "routes": {"fulltext": 2}},
                       "notes": []})
    assert "另见 1 条 / 1 个会话副本" in out


def test_fetch_factor_is_only_for_messages():
    from melquiades.omnibus import OmnibusSearcher
    from tests.test_in_context import _StubDB, _StubRetriever
    s = OmnibusSearcher(_StubRetriever(_StubDB([])))
    assert s._fetch_limit("messages", 8) == 8 * CONTENT_FOLD_FETCH_FACTOR
    assert s._fetch_limit("draftpad", 8) == 8
