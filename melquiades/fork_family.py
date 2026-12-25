"""
文件名: melquiades/fork_family.py
摘要: 从 DSH 会话日志的事件前缀重建 fork 家族（dsh_fork_family 表）。

为什么需要它（2026-12-25 P1）：
  DSH 的 dsh_session.parent_session 只记 subagent 委派，不记 fork。
  但 fork 子会话会**原样复制父会话前缀事件**：相同 seq、相同 body_sha256。
  另有 projcache identity：isSeeded=true + inheritedEventCount=N（fork 继承的事件数），
  普通会话 inheritedEventCount=0。
  ⇒ 用「inheritedEventCount 界定的前缀末尾锚点 (seq, body_sha256)」找共享前缀的会话，
     union-find 成家族；同家族里 inherited 最小的根为 canonical（family_id）。

边界（不猜）：
  · 没有 projcache 的会话按 inherited=0；无锚点（没有 dsh_message 前缀行）的会话为独立家族。
  · parent_session_id 只从「共享锚点且 inherited 严格更小」的候选里选 inherited 最大者；
    选不出就 NULL（宁缺毋滥）。
  · 前缀是事件级签名（seq + body_sha256），不依赖 parent_session 字段。
"""

from __future__ import annotations

import glob
import json
import logging
import os
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

FORK_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dsh_fork_family (
  session_id              CHAR(44) NOT NULL,
  family_id               CHAR(44) NOT NULL COMMENT 'canonical 根会话 id',
  parent_session_id       CHAR(44) DEFAULT NULL COMMENT '推断的直接父会话（可能 NULL）',
  inherited_event_count   INT NOT NULL DEFAULT 0,
  depth                   INT NOT NULL DEFAULT 0 COMMENT '到 canonical 的祖先链深度',
  is_canonical            TINYINT(1) NOT NULL DEFAULT 0,
  family_size             INT NOT NULL DEFAULT 1,
  created_at_ms           BIGINT DEFAULT NULL,
  computed_at             DATETIME NOT NULL,
  method                  VARCHAR(32) NOT NULL DEFAULT 'prefix-anchors-v1',
  PRIMARY KEY (session_id),
  KEY idx_fork_family (family_id),
  KEY idx_fork_parent (parent_session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci
  COMMENT='fork 家族（前缀锚点推断）；由 tools/rebuild_fork_family.py 重建'
"""

ANCHOR_LIMIT = 12       # 每个 fork 会话取的候选行数（去重后取前 8 个 (seq, sha) 对）
ANCHOR_PAIRS = 8
ANCHOR_MIN_MATCH = 7    # 至少 7/8 锚点对命中才算共享前缀候选


def ensure_fork_family_table(db: Any) -> str:
    """幂等建表；返回 'skipped:already' / 'created'。"""
    try:
        if db.table_exists("dsh_fork_family"):
            return "skipped:already"
    except AttributeError:
        pass
    db.execute(FORK_TABLE_DDL)
    return "created"


def read_projcache_identities(dsh_home: str) -> dict[str, dict[str, Any]]:
    """读 <dsh_home>/storages/session_projcache/sessions/*.json 的 identity 摘要。"""
    out: dict[str, dict[str, Any]] = {}
    if not dsh_home:
        return out
    pattern = os.path.join(str(dsh_home), "storages", "session_projcache",
                           "sessions", "*.json")
    for path in glob.glob(pattern):
        sid = _norm_sid(os.path.basename(path)[:-5])
        try:
            with open(path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            ident = ((obj.get("record") or {}).get("identity") or {})
            out[sid] = {
                "inherited": int(ident.get("inheritedEventCount") or 0),
                "created": int(ident.get("createdAt") or 0),
                "cwd": str(ident.get("cwd") or ""),
            }
        except Exception as exc:  # noqa: BLE001 —— 单个坏文件不能挡住整张表
            logger.warning("fork_family: 读 projcache 失败 %s: %s", path, exc)
            out.setdefault(sid, {"inherited": 0, "created": 0, "cwd": ""})
    return out


def _norm_sid(sid: str) -> str:
    sid = (sid or "").strip()
    if not sid:
        return ""
    return sid if sid.startswith("session-") else "session-" + sid


def _bare_sid(sid: str) -> str:
    return sid[len("session-"):] if sid.startswith("session-") else sid


def assemble_fork_rows(meta: dict[str, dict[str, Any]],
                       edges: dict[str, set[str]]) -> list[dict[str, Any]]:
    """纯逻辑：meta(session→inherited/created) + 共享前缀边 → 家族行。"""
    meta = {_norm_sid(k): v for k, v in (meta or {}).items() if _norm_sid(k)}
    edges = {_norm_sid(a): {_norm_sid(b) for b in (bs or ()) if _norm_sid(b)}
             for a, bs in (edges or {}).items() if _norm_sid(a)}
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    all_ids = set(meta.keys())
    for a, bs in (edges or {}).items():
        all_ids.add(a)
        for b in bs or ():
            all_ids.add(b)
            if a != b:
                union(a, b)
    comps: dict[str, list[str]] = {}
    for sid in all_ids:
        comps.setdefault(find(sid), []).append(sid)

    def info(sid: str) -> dict[str, Any]:
        return meta.get(sid) or {"inherited": 0, "created": 0}

    rows: list[dict[str, Any]] = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for members in comps.values():
        canonical = min(members, key=lambda s: (int(info(s).get("inherited") or 0),
                                                 int(info(s).get("created") or 0), s))
        # 直接父候选：共享锚点 + inherited 严格更小；取 inherited 最大（并列取 created 最大）
        parent_of: dict[str, str | None] = {}
        for sid in members:
            n = int(info(sid).get("inherited") or 0)
            cands = [c for c in ((edges or {}).get(sid) or ())
                     if c in all_ids and int(info(c).get("inherited") or 0) < n]
            if cands:
                best = max(cands, key=lambda c: (int(info(c).get("inherited") or 0),
                                                 int(info(c).get("created") or 0), c))
                parent_of[sid] = best
            else:
                parent_of[sid] = None
        # depth：沿 parent 链；由于 inherited 严格递减，无环
        depths: dict[str, int] = {}
        for sid in members:
            chain = 0
            cur = sid
            seen: set[str] = set()
            while parent_of.get(cur) and cur not in seen:
                seen.add(cur)
                cur = parent_of[cur]  # type: ignore[assignment]
                chain += 1
            depths[sid] = chain
        fam_size = len(members)
        for sid in sorted(members):
            n = int(info(sid).get("inherited") or 0)
            created = int(info(sid).get("created") or 0) or None
            rows.append({
                "session_id": _norm_sid(sid),
                "family_id": _norm_sid(canonical),
                "parent_session_id": (_norm_sid(parent_of[sid]) if parent_of.get(sid) else None),
                "inherited_event_count": n,
                "depth": depths[sid],
                "is_canonical": 1 if sid == canonical else 0,
                "family_size": fam_size,
                "created_at_ms": created,
                "computed_at": now,
                "method": "prefix-anchors-v1",
            })
    return rows


def _anchors_for(db: Any, sid: str, inherited: int) -> list[tuple[int, str]]:
    rows = db.query(
        "SELECT seq, body_sha256 FROM dsh_message "
        "WHERE session_id=? AND seq IS NOT NULL AND seq < ? AND body_sha256 IS NOT NULL "
        "ORDER BY seq DESC, body_sha256 LIMIT ?",
        (sid, int(inherited), ANCHOR_LIMIT), readonly=True) or []
    pairs: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for r in rows:
        try:
            k = (int(r.get("seq")), str(r.get("body_sha256")))
        except (TypeError, ValueError):
            continue
        if k not in seen:
            seen.add(k)
            pairs.append(k)
        if len(pairs) >= ANCHOR_PAIRS:
            break
    return pairs


def collect_fork_edges(db: Any, meta: dict[str, dict[str, Any]]) -> dict[str, set[str]]:
    """对每个 inherited>0 的会话，用前缀锚点查共享前缀候选。"""
    edges: dict[str, set[str]] = {}
    for sid, m in meta.items():
        inherited = int((m or {}).get("inherited") or 0)
        if inherited <= 0:
            continue
        pairs = _anchors_for(db, sid, inherited)
        if not pairs:
            continue
        hashes = list({p[1] for p in pairs})
        ph = ", ".join(["?"] * len(hashes))
        rows = db.query(
            "SELECT session_id, seq, body_sha256 FROM dsh_message "
            "WHERE body_sha256 IN (" + ph + ") AND session_id<>?",
            tuple(hashes) + (sid,), readonly=True) or []
        pair_set = set(pairs)
        hits: dict[str, set[tuple[int, str]]] = {}
        for r in rows:
            try:
                k = (int(r.get("seq")), str(r.get("body_sha256")))
            except (TypeError, ValueError):
                continue
            if k in pair_set:
                csid = _norm_sid(str(r.get("session_id") or ""))
                if csid:
                    hits.setdefault(csid, set()).add(k)
        threshold = max(2, len(pairs) - 1)
        for csid, got in hits.items():
            if len(got) >= threshold:
                edges.setdefault(sid, set()).add(csid)
    return edges


def rebuild_fork_family(db: Any, cfg: Any, *, dry_run: bool = False) -> dict[str, Any]:
    """重算并写入 dsh_fork_family；dry_run=true 只算不写。"""
    home = getattr(cfg, "dsh_home", None) if cfg is not None else None
    meta = read_projcache_identities(str(home)) if home else {}
    # 库里出现但 projcache 缺失的会话也要进表（按 inherited=0 处理）
    try:
        rows = db.query("SELECT DISTINCT session_id FROM dsh_message", readonly=True) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("fork_family: 读 dsh_message 会话失败: %s", exc)
        rows = []
    for r in rows:
        sid = _norm_sid(str(r.get("session_id") or ""))
        if sid:
            meta.setdefault(sid, {"inherited": 0, "created": 0, "cwd": ""})
    edges = collect_fork_edges(db, meta)
    table_rows = assemble_fork_rows(meta, edges)
    summary = {
        "sessions": len(table_rows),
        "families": len({r["family_id"] for r in table_rows}),
        "edges": sum(len(v) for v in edges.values()),
        "forked_sessions": sum(1 for r in table_rows if r["inherited_event_count"] > 0),
        "canonical_sessions": sum(1 for r in table_rows if r["is_canonical"]),
        "dry_run": bool(dry_run),
    }
    if dry_run:
        return summary
    ensure_fork_family_table(db)
    sql = ("INSERT INTO dsh_fork_family "
           "(session_id, family_id, parent_session_id, inherited_event_count, depth, "
           " is_canonical, family_size, created_at_ms, computed_at, method) "
           "VALUES (?,?,?,?,?,?,?,?,?,?)")
    params = [(r["session_id"], r["family_id"], r["parent_session_id"],
               r["inherited_event_count"], r["depth"], r["is_canonical"],
               r["family_size"], r["created_at_ms"], r["computed_at"], r["method"])
              for r in table_rows]
    if hasattr(db, "transaction"):
        with db.transaction() as cur:
            cur.execute("DELETE FROM dsh_fork_family")
            cur.executemany(sql, params)
    else:
        with db.cursor(readonly=False) as cur:
            cur.execute("DELETE FROM dsh_fork_family")
            cur.executemany(sql, params)
    summary["written"] = len(params)
    return summary
