"""
文件名: tests/test_quote.py
摘要: 原话/引文路（melquiades/quote.py）的判据 —— 标点归一、最短长度、按场限流。
依赖: pytest, zstandard（经 conftest 的合成会话日志）

为什么这些判据必须存在（2026-11-28 的事故）：
  · 用户给的引文与原文**标点不一致**（「剧情，对，」vs「剧情对」），逐字子串必 0 命中；
  · 归一后只剩两三个字的查询会在全库命中十几万条，那不是检索是抽样 —— 必须**报错**，
    不许静默返回空（假否定是本项目头号大忌）；
  · 「当前这场」会因为把引文写进工具调用而命中暴涨，把名额吃光。
"""

from __future__ import annotations

import pytest

from melquiades.quote import (
    MIN_QUOTE_CHARS,
    QuoteHit,
    compile_quote,
    group_by_session,
    normalize,
    read_all_text,
    scan_log,
    scan_logs,
)


# ── 归一 ────────────────────────────────────────────────────────────


def test_normalize_strips_punctuation_and_keeps_cjk():
    assert normalize("说是原神剧情，对，说是拉美革命历史") == "说是原神剧情对说是拉美革命历史"


def test_normalize_keeps_accented_latin():
    # ★ 带变音的拉丁字母属于「内容」而不是「间隙」：
    #   若被删成 Rosara，Rosaría 与 Rosaria 就会互相误命中，而这类丢字从不报错。
    assert normalize("Rosaría Petrícorez") == "rosaríapetrícorez"


def test_normalize_drops_whitespace_and_quotes():
    assert normalize("  「更　对」\n") == "更对"


# ── 编译（最短长度是硬闸门）────────────────────────────────────────


def test_compile_rejects_too_short_query():
    with pytest.raises(ValueError) as ei:
        compile_quote("更对")
    assert str(MIN_QUOTE_CHARS) in str(ei.value)


def test_compile_rejects_punctuation_only():
    with pytest.raises(ValueError):
        compile_quote("，，。。  ")


def test_compile_accepts_exactly_min_length():
    assert compile_quote("一二三四") is not None


def test_compile_scoped_min_chars_allows_three_char_term():
    assert compile_quote("联邦制", min_chars=3) is not None
    with pytest.raises(ValueError):
        compile_quote("联邦制")


# ── 标点无关匹配（本模块存在的全部理由）────────────────────────────


def test_gap_pattern_matches_across_punctuation():
    pat = compile_quote("说是原神剧情对，说是拉美革命历史更对")
    text = "这样，你说是原神剧情，对，说是拉美革命历史，更对，这就是标准的魔幻现实主义"
    m = pat.search(text)
    assert m is not None
    assert "魔幻" not in m.group(0)[:5]   # 匹配到的是引文，不是后文


def test_gap_pattern_does_not_skip_content_chars():
    # 汉字是单词字符，**不是**间隙 —— 所以中间夹字必须不命中。
    pat = compile_quote("说是原神剧情")
    assert pat.search("说是原神剧情") is not None
    assert pat.search("说是原神X剧情") is None
    assert pat.search("说是原神和剧情") is None


def test_gap_pattern_allows_json_escapes():
    # 原文在 jsonl 里被转义；标点/引号/反斜杠都算间隙，不影响命中。
    pat = compile_quote("说是拉美革命历史")
    assert pat.search("说是拉美革命历史") is not None
    assert pat.search("说是\n拉美\n革命历史") is not None


# ── 扫文件（用 conftest 的合成多帧日志）──────────────────────────────


def _write(tmp_path, lines, name="session.v4.jsonl.zstd"):
    import zstandard as zstd

    cctx = zstd.ZstdCompressor()
    blob = b"".join(cctx.compress((ln + "\n").encode("utf-8")) for ln in lines)
    d = tmp_path / "session-abcdef01-2345-6789-abcd-ef0123456789"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(blob)
    return p


def test_scan_log_finds_with_seq_and_snippet(tmp_path):
    import json

    lines = [
        json.dumps({"type": "session", "seq": 0, "version": 4}, ensure_ascii=False),
        json.dumps({"type": "user/message", "seq": 7,
                    "data": {"content": [{"type": "text",
                                         "text": "这样，你说是原神剧情，对，说是拉美革命历史，更对"}]}},
                   ensure_ascii=False),
        json.dumps({"type": "user/message", "seq": 8,
                    "data": {"content": [{"type": "text", "text": "无关内容"}]}},
                   ensure_ascii=False),
    ]
    p = _write(tmp_path, lines)
    pat = compile_quote("说是原神剧情对，说是拉美革命历史更对")
    hits, n_lines, n_chars = scan_log(str(p), pat, limit=5)
    assert [h.seq for h in hits] == [7]
    assert hits[0].ev_type == "user/message"
    assert "拉美革命历史" in hits[0].snippet
    assert n_lines == 3 and n_chars > 0


def test_snippet_comes_from_body_even_when_only_reasoning_matches(tmp_path):
    """只出现在 reasoning 里的引文：片段必须来自**正文**，不是未清洗的 JSON 行。

    这是 DESIGN #42 的落点：原文口径不变（archive_fetch 仍只给正文），
    但扫描/展示这条路径要把 reasoning 当正文用 —— 否则展示出来的是
    `"content":[{"type":"reasoning","text":"…`，读者还得自己做减法。
    """
    import json

    lines = [json.dumps({
        "type": "assistant/message",
        "seq": 9,
        "data": {"message": {"role": "assistant", "content": [
            {"type": "reasoning", "text": "用户说：这样，你说是原神剧情，对，说是拉美革命历史，更对。"},
            {"type": "text", "text": "这是魔幻现实主义的定义本身。"},
        ]}},
    }, ensure_ascii=False)]
    p = _write(tmp_path, lines)
    needle = normalize("说是原神剧情对，说是拉美革命历史更对")
    hits, _n, _c = scan_log(str(p), compile_quote(needle), needle, limit=5)
    assert [h.seq for h in hits] == [9]
    frag = hits[0].snippet
    assert "拉美革命历史" in frag
    # 不许把 JSON 结构截进片段
    assert chr(34) + "reasoning" + chr(34) not in frag
    assert "content" + chr(34) + ":[" not in frag


def test_scan_log_no_hit_is_empty_not_error(tmp_path):
    import json

    lines = [json.dumps({"type": "user/message", "seq": 1,
                         "data": {"content": [{"type": "text", "text": "完全无关"}]}},
                        ensure_ascii=False)]
    p = _write(tmp_path, lines)
    hits, _n, _c = scan_log(str(p), compile_quote("一二三四五六"), limit=5)
    assert hits == []


def test_read_all_text_handles_multiframe(tmp_path):
    import json

    lines = [json.dumps({"seq": i}) for i in range(5)]
    p = _write(tmp_path, lines)
    text = read_all_text(str(p))
    assert text.count("\n") == 5


def test_scan_logs_reports_coverage(tmp_path):
    import json

    p = _write(tmp_path, [json.dumps({"type": "user/message", "seq": 1,
                                      "data": {"content": [{"type": "text",
                                                           "text": "魔幻现实主义与拉美革命历史"}]}},
                                     ensure_ascii=False)])
    hits, stats = scan_logs([str(p)], "魔幻现实主义与拉美革命历史", limit=10)
    assert len(hits) == 1
    # ★ 覆盖面必须可证：0 命中与「扫了 0 个文件」是两件事
    assert stats.files_scanned == 1
    assert stats.files_scanned_ok == 1
    assert stats.lines_scanned == 1
    assert stats.chars_scanned > 0


# ── 按场限流（防止当前这场吃光名额）────────────────────────────────


def test_group_by_session_caps_per_session():
    hits = [QuoteHit(path="p", session_id="session-A", seq=i, ev_type="user/message",
                     offset=0, snippet="x") for i in range(10)]
    hits += [QuoteHit(path="q", session_id="session-B", seq=1,
                      ev_type="user/message", offset=0, snippet="y")]
    groups = group_by_session(hits, per_session=3)
    assert [sid for sid, _ in groups] == ["session-A", "session-B"]
    assert len(groups[0][1]) == 3      # 被限到 3 条
    assert len(groups[1][1]) == 1


# ── 同一事件去重 + 同源工具回显折叠（2026-12-25 P0-2）────────────────


def test_scan_log_one_hit_per_event_with_occurrences(tmp_path):
    """同一事件里命中 9 次也只能出一条（附次数）——占满名额会让别的 seq 永不见天日。"""
    import json

    text = "这里有一句魔幻现实主义；这里又说一次魔幻现实主义。"
    line = json.dumps({"type": "assistant/message", "seq": 7,
                       "data": {"message": {"role": "assistant", "content": [
                           {"type": "reasoning", "text": text}]}}}, ensure_ascii=False)
    p = _write(tmp_path, [line])
    hits, _n, _c = scan_log(str(p), compile_quote("魔幻现实主义"), "魔幻现实主义", limit=5)
    assert len(hits) == 1
    assert hits[0].seq == 7
    assert hits[0].occurrences == 2


def test_scan_log_folds_echo_events_of_same_tool_call(tmp_path):
    """tool/call 参数 + ptc-dispatch 子结果 + tool/result 汇总只算一条（折叠计数）。"""
    import json

    q = "魔幻现实主义"
    lines = [
        json.dumps({"type": "tool/call", "seq": 2,
                    "data": {"callId": "call-1", "arguments": {"code": q}}},
                   ensure_ascii=False),
        json.dumps({"type": "tool/ptc-dispatch", "seq": 3,
                    "data": {"rootCallId": "call-1", "name": "x",
                             "result": {"text": q}}}, ensure_ascii=False),
        json.dumps({"type": "tool/result", "seq": 4,
                    "data": {"message": {"role": "tool", "toolCallId": "call-1",
                                         "content": [{"type": "text", "text": q}]}}},
                   ensure_ascii=False),
    ]
    p = _write(tmp_path, lines)
    hits, _n, _c = scan_log(str(p), compile_quote(q), q, limit=10)
    assert [h.seq for h in hits] == [2]
    assert hits[0].folded == 2
