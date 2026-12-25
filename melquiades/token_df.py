"""token_df.py — 查询 token 的文档频率缓存表（dsh_token_df）+ 稀有词挑选。

依赖: 标准库, ./dbcore
为什么要有：稀有词必选 / 放行护栏要用稳定 df 口径（2026-12-25 P1 后续）。
dsh_message 1.09M 行太大，不能每次查询现算全表；这里按 token 按需缓存，
scope=messages_core 的计数走 FULLTEXT 布尔命中 + LIMIT 上限（封顶 = 非稀有）。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

TOKEN_DF_TABLE = "dsh_token_df"
SCOPE_MESSAGES_CORE = "messages_core"
RARE_TERM_DF_MAX = 600          # 与 TODO-SEARCH-NEXT §1 的 300~1200 平坦区一致
DF_COUNT_CAP = 1001              # 计数封顶：>= cap 直接判非稀有
TOKEN_DF_TTL_MS = 7 * 24 * 3600 * 1000

DDL = (
    "CREATE TABLE IF NOT EXISTS dsh_token_df ("
    "  scope VARCHAR(32) NOT NULL,"
    "  token VARCHAR(64) NOT NULL,"
    "  df INT NOT NULL,"
    "  capped TINYINT NOT NULL DEFAULT 0,"
    "  computed_at_ms BIGINT NOT NULL,"
    "  PRIMARY KEY (scope, token),"
    "  KEY idx_df (scope, df)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci"
)

_COUNT_SQL = (
    "SELECT COUNT(*) AS n FROM ("
    "SELECT 1 FROM dsh_message_fts f "
    "JOIN dsh_message m ON m.guid = f.guid "
    "WHERE MATCH(f.body_tokenized) AGAINST(? IN BOOLEAN MODE) "
    "AND m.ev_type IN ('user/message','assistant/message') AND m.kind = 'text' "
    "LIMIT ?"
    ") t"
)


def ensure_table(db: Any) -> None:
    db.execute(DDL)


def select_rare_token(tokens: Iterable[str], df_map: dict[str, int],
                      *, max_df: int = RARE_TERM_DF_MAX,
                      min_df: int = 1, stopwords: Iterable[str] = ()) -> str:
    """从查询 token 里挑最稀有的一个；过滤含单字停词的跨词 bigram 与封顶值。"""
    single_stop = {w for w in (stopwords or ()) if len(w) == 1}
    candidates: list[tuple[int, str]] = []
    seen: set[str] = set()
    for tok in tokens:
        if not tok or tok in seen:
            continue
        seen.add(tok)
        if len(tok) < 2 or '"' in tok:
            continue
        if single_stop and any(ch in single_stop for ch in tok):
            continue
        df = df_map.get(tok)
        if df is None or df < min_df or df > max_df:
            continue
        candidates.append((int(df), tok))
    if not candidates:
        return ""
    candidates.sort()
    return candidates[0][1]


def ensure_token_df(db: Any, tokens: Iterable[str], *,
                    scope: str = SCOPE_MESSAGES_CORE,
                    cap: int = DF_COUNT_CAP,
                    ttl_ms: int = TOKEN_DF_TTL_MS,
                    refresh: bool = False) -> dict[str, int]:
    """读取/补齐 token 的 df。每个 token 的计数封顶在 cap；失败只记日志并返回已有值。"""
    toks = [str(t) for t in dict.fromkeys(tokens) if t]
    if not toks:
        return {}
    now_ms = int(time.time() * 1000)
    ensure_table(db)
    marks = ",".join(["?"] * len(toks))
    rows = db.query(
        "SELECT token, df, capped, computed_at_ms FROM dsh_token_df "
        f"WHERE scope = ? AND token IN ({marks})",
        (scope,) + tuple(toks), readonly=True) or []
    cached: dict[str, int] = {}
    stale: set[str] = set()
    for r in rows:
        tok = str(r.get("token") or "")
        if not tok:
            continue
        cached[tok] = int(r.get("df") or 0)
        age = now_ms - int(r.get("computed_at_ms") or 0)
        if refresh or age > ttl_ms:
            stale.add(tok)
    if scope != SCOPE_MESSAGES_CORE:
        raise ValueError(f"unsupported token_df scope: {scope}")
    for tok in toks:
        if tok in cached and tok not in stale:
            continue
        try:
            row = db.query_one(_COUNT_SQL, ("+" + tok, int(cap)), readonly=True) or {}
            n = int(row.get("n") or 0)
            capped = 1 if n >= cap else 0
            df = int(cap) if capped else n
            db.execute(
                "REPLACE INTO dsh_token_df (scope, token, df, capped, computed_at_ms) "
                "VALUES (?, ?, ?, ?, ?)",
                (scope, tok, df, capped, now_ms))
            cached[tok] = df
        except Exception as exc:  # noqa: BLE001
            logger.warning("token_df count failed for %r: %s", tok, exc)
    return cached
