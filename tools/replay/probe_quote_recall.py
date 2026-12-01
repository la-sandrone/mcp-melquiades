#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/replay/probe_quote_recall.py — 引文查询为什么在排序路上捞不到（只读）

文件名: tools/replay/probe_quote_recall.py
摘要: 复算 2026-11-28 那次「引文查询失效」的四个数：
      ① 压缩档案对整场会话的覆盖率（为什么 compaction_grep 必然 0 命中）；
      ② 整句查询在 NL 全文路上的候选总数与目标名次（为什么每路取 5 条永远捞不到）；
      ③ 限定到该场（in_session）后目标的真实名次；
      ④ session_grep_quote 的命中与耗时（全库 / 单场）。
依赖: melquiades.{config,dbcore,tokenizer,quote,harvest.runner}（MCP 同款解释器）

跑法:
  PY=/home/Castorice/ai-services/bin/python3
  $PY tools/replay/probe_quote_recall.py \
      --session 9ec27135 \
      --query "说是原神剧情对，说是拉美革命历史更对"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from melquiades.config import Config                                    # noqa: E402
from melquiades.dbcore import MariaDB                                   # noqa: E402
from melquiades.harvest.runner import discover_session_logs            # noqa: E402
from melquiades.quote import scan_logs, scan_log                        # noqa: E402
from melquiades.tokenizer import build_cjk_query_v2                     # noqa: E402


def _bare(sid: str) -> str:
    return sid[len("session-"):] if sid.startswith("session-") else sid


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True, help="会话 id（前缀即可）")
    ap.add_argument("--query", required=True, help="引文（标点可与原文不同）")
    ap.add_argument("--limit", type=int, default=5, help="检索每路取数（默认 5）")
    ap.add_argument("--config", default=os.path.join(ROOT, "config.yaml"))
    a = ap.parse_args()

    cfg = Config.load(a.config)
    db = MariaDB(cfg.mariadb)
    bare = _bare(a.session)

    logs = discover_session_logs(cfg.sessions_path)
    target_logs = [p for p in logs if bare in p]
    if not target_logs:
        print("NOT_FOUND: live domus 里没有会话 %r" % a.session)
        return 2
    log_path = target_logs[0]
    # ★ 别用命令行给的前缀去查库：dsh_compaction/dsh_message 里存的是**完整** id
    #   （36 / 44 字符）。用前缀精确匹配会得到 0 行，而症状看起来是「这场没压过」
    #   —— 正是本文要复算的那个坑，别在探针里再踩一次。
    from melquiades.harvest.reader import session_id_from_path
    raw_sid = session_id_from_path(log_path)
    sid = raw_sid if raw_sid.startswith("session-") else "session-" + raw_sid
    bare = _bare(sid)

    # ── ① 档案覆盖率 ──
    rows = db.query(
        "SELECT id, shadowed_count, shadowed_seqs FROM dsh_compaction "
        "WHERE dsh_session=? ORDER BY id", (bare,), readonly=True) or []
    allowed: set[int] = set()
    for r in rows:
        try:
            allowed.update(int(x) for x in json.loads(r.get("shadowed_seqs") or "[]"))
        except Exception:  # noqa: BLE001
            pass
    text_lines = 0
    total_events = 0
    with open(log_path, "rb") as fh:
        import zstandard as zstd
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(fh, read_across_frames=True) as rd:
            raw = rd.read().decode("utf-8", "replace")
    total_events = raw.count(chr(10))
    for ln in raw.splitlines():
        if ln.strip():
            text_lines += 1
    covered = 0
    for ln in raw.splitlines():
        try:
            ev = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(ev, dict) and ev.get("seq") in allowed:
            covered += 1
    pct = (covered / text_lines * 100.0) if text_lines else 0.0
    span = (f"{min(allowed)}..{max(allowed)}") if allowed else "（空）"
    print("# ① 档案覆盖率（为什么 compaction_grep 必然 0 命中）")
    print(f"   档案段数 {len(rows)} / 遮蔽 seq {len(allowed)} 条，跨度 {span}")
    print(f"   日志事件 {text_lines} 条 ⇒ 覆盖 {covered} 条 = {pct:.1f}%")
    print(f"   ⇒ 目标若落在未覆盖的 {text_lines - covered} 条里，compaction_grep 看不到。")

    # ── ② 整句在 NL 全文路上的候选数与目标名次 ──
    stops = tuple(getattr(cfg.search, "stopwords", ()) or ())
    expr = build_cjk_query_v2(a.query, stops)
    sql = ("SELECT COUNT(*) AS c FROM dsh_message_fts "
           "WHERE MATCH(body_tokenized) AGAINST(? IN NATURAL LANGUAGE MODE)")
    total_pool = (db.query(sql, (expr,), readonly=True) or [{"c": 0}])[0]["c"]
    print("\n# ② 整句查询在 NL 全文路上的规模")
    print(f"   查询切成 {len(expr.split())} 个 token：{expr}")
    print(f"   全库候选 {total_pool:,} 条（dsh_message 全表另外还有非正文行）")

    rank_sql = (
        "SELECT f.guid, MATCH(f.body_tokenized) AGAINST(? IN NATURAL LANGUAGE MODE) AS s "
        "FROM dsh_message_fts f "
        "WHERE MATCH(f.body_tokenized) AGAINST(? IN NATURAL LANGUAGE MODE) "
        "ORDER BY s DESC LIMIT 5000")
    rows2 = db.query(rank_sql, (expr, expr), readonly=True) or []
    if not rows2:
        print("   （0 候选：表达式太严，见 A4 未剪重试）")
        return 0
    top = float(rows2[0]["s"]) or 1.0
    guids = [r["guid"] for r in rows2]
    # 目标：命中该场会话里**含引文**的事件（用 session_grep_quote 找出来）
    needle_hits, _st = scan_logs([log_path], a.query, limit=50)
    target_seqs = sorted({h.seq for h in needle_hits if h.seq is not None})
    print(f"   session_grep_quote 在该场找到 seq {target_seqs}")
    marks = ",".join(["?"] * len(target_seqs)) if target_seqs else ""
    tg = db.query(
        "SELECT guid, seq FROM dsh_message WHERE session_id=? AND seq IN (" +
        (marks or "NULL") + ")", tuple([sid] + target_seqs), readonly=True) or []
    tguids = {r["guid"] for r in tg}
    rank_all = next((i for i, g in enumerate(guids, 1) if g in tguids), None)
    cut = float(rows2[min(a.limit, len(rows2)) - 1]["s"]) if rows2 else 0.0
    print(f"   目标在全库的名次：{rank_all if rank_all else '5000 名之外'}")
    print(f"   第 {a.limit} 名分数 {cut:.2f}，第 1 名 {top:.2f}")

    # ── ③ 限定到该场后的名次 ──
    rank_sql2 = (
        "SELECT f.guid, MATCH(f.body_tokenized) AGAINST(? IN NATURAL LANGUAGE MODE) AS s "
        "FROM dsh_message_fts f JOIN dsh_message m ON m.guid=f.guid "
        "WHERE MATCH(f.body_tokenized) AGAINST(? IN NATURAL LANGUAGE MODE) "
        "AND m.session_id=? ORDER BY s DESC LIMIT 500")
    rows3 = db.query(rank_sql2, (expr, expr, sid), readonly=True) or []
    g3 = [r["guid"] for r in rows3]
    rank_in = next((i for i, g in enumerate(g3, 1) if g in tguids), None)
    print("\n# ③ 限定到该场（in_session）后")
    print(f"   该场候选 {len(rows3)} 条；目标名次 {rank_in if rank_in else '500 名之外'}")
    print("   ⇒ 名次仍 >1 是因为 NL 是词袋：长文档靠词频取胜。")
    print("     所以 in_session 还配了 IN_SESSION_FETCH_FLOOR=20，再交给重排。")

    # ── ④ session_grep_quote 的命中与耗时 ──
    t0 = time.monotonic()
    one, _ = scan_logs([log_path], a.query, limit=50)
    dt1 = (time.monotonic() - t0) * 1000
    t0 = time.monotonic()
    many, st = scan_logs(logs, a.query, limit=50, per_source=3)
    dt2 = (time.monotonic() - t0) * 1000
    print("\n# ④ session_grep_quote（字符级，不经分词与排序）")
    print(f"   单场：{len(one)} 条 / {dt1:.0f} ms")
    print(f"   全库：{len(many)} 条 / {dt2:.0f} ms / {st.files_scanned} 文件 / "
          f"{st.chars_scanned / 1e6:.1f} MB")
    print("\n⇒ 结论：引文查询走排序路是**通道不匹配**（候选上万、目标排几百名、每路只取 5），")
    print("  不是排序不够好。原话请走 session_grep_quote。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
