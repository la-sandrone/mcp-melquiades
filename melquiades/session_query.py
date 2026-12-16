r"""
文件名: melquiades/session_query.py
摘要: DSH sessionQuery 的 MariaDB 只读后端（sessions/events 搜索 + 语料世代）。
依赖: mariadb, melquiades.tokenizer(iter_chunks,_WORD_ONLY_RE,escape_like)

口径：
  · 搜索文档来自既有 dsh_message / dsh_message_fts（不在查询路径扫描会话日志）；
  · 只搜上游语义口径的 6 类事件，排除 reasoning 块；
  · 事件 surface 来自 dsh_event_surface（缺行 = log-only）；
  · 查询按分组短语构造（CJK bigram / 非 CJK 词），只走参数绑定；
  · 请求过滤器全部下推到 SQL，在排名与分页之前；
  · 链接错误快速失败，不做 dbcore 的 60s 重试预算。
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

import mariadb

from melquiades.config import MariadbConfig
from melquiades.tokenizer import _WORD_ONLY_RE, escape_like, iter_chunks

# ── 默认值与预算（命名常量，集中调参） ──────────────────────────────
DEFAULT_LIMIT = 20
MAX_LIMIT = 1000
DEFAULT_SNIPPET_CHARS = 240
CONNECT_TIMEOUT_SEC = 2
READ_TIMEOUT_SEC = 8
WRITE_TIMEOUT_SEC = 2
STATEMENT_TIMEOUT_SEC = 6

# 与上游 extractSessionEventText 对齐的可搜索事件类型
SEARCH_EVENTS = (
    'user/message',
    'assistant/message',
    'tool/call',
    'tool/result',
    'todo/write',
    'turn/end',
)
ALLOWED_SURFACES = ('current', 'shadowed', 'log-only')
SCAN_MODE_MAX_SESSIONS = 128
SCAN_MODE_MAX_ROWS = 50000

# 桥/Node 可透传且会识别的错误码
ERR_INVALID_QUERY = 'SESSION_QUERY_INVALID_QUERY'
ERR_INVALID_FILTER = 'SESSION_QUERY_INVALID_FILTER'
ERR_INVALID_LIMIT = 'SESSION_QUERY_INVALID_LIMIT'
ERR_INVALID_CURSOR = 'SESSION_QUERY_INVALID_CURSOR'
ERR_STALE_CURSOR = 'SESSION_QUERY_STALE_CURSOR'
ERR_INDEX_FAILED = 'SESSION_QUERY_INDEX_FAILED'
ERR_ABORTED = 'SESSION_QUERY_ABORTED'


class SessionQueryBackendError(Exception):
    """带 DSH 错误码的后端错误（HTTP 桥原样回传 code）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _err(code: str, message: str) -> SessionQueryBackendError:
    return SessionQueryBackendError(code, message)


# ── 查询规范化与短语表达式 ──────────────────────────────────────────

_WS_RE = re.compile(r'\s+', re.UNICODE)


def normalize_query(value: Any) -> str:
    if not isinstance(value, str):
        raise _err(ERR_INVALID_QUERY, 'session-search query must be text')
    query = _WS_RE.sub(' ', value.strip())
    if not query:
        raise _err(ERR_INVALID_QUERY, 'session-search query must contain non-whitespace text')
    if '\0' in query:
        raise _err(ERR_INVALID_QUERY, 'session-search query must not contain NUL')
    # 上游 sanitizeFtsText：保留分隔标记的非字符映射为 U+FFFD
    return query.replace('\ufdd0', '\ufffd').replace('\ufdd1', '\ufffd')


def _phrase_segments(query: str) -> list[list[str]]:
    r"""把 query 切成按 chunk 的字面短语 token 列表。

    · CJK chunk：len>=2 产重叠 bigram，len==1 产 unigram（不能产 unigram+bigram 混排，
      因为索引侧对一个汉字 run 先放全部 unigram 再放 bigram，混排会破坏连续性）；
    · 非 CJK chunk：\w+ 词序列；
    · 标点全部丢弃（与 FTS 词法一致），token 只可能是字母数字下划线/汉字。
    """
    out: list[list[str]] = []
    for is_cjk, chunk in iter_chunks(query):
        if is_cjk:
            toks = [chunk] if len(chunk) == 1 else [chunk[i:i + 2] for i in range(len(chunk) - 1)]
        else:
            toks = _WORD_ONLY_RE.findall(chunk)
        toks = [t for t in toks if t and '"' not in t]
        if toks:
            out.append(toks)
    return out


def build_fts_expression(query: str) -> str:
    """构造 BOOLEAN MODE 表达式：每个 chunk 一条带 + 的引号短语。

    用户原始串从不进入 SQL/FTS 语法：token 只来自 tokenizer，再由本函数用固定
    双引号包裹；引号在前一步已被丢弃。无 token（纯标点查询）返回空串 ⇒ 0 命中。
    """
    segs = _phrase_segments(query)
    if not segs:
        return ''
    return ' '.join('+"' + ' '.join(seg) + '"' for seg in segs)


def phrase_tokens(query: str) -> list[str]:
    """按出现顺序展开所有查询 token（用于 snippet 锚点兜底）。"""
    out: list[str] = []
    for seg in _phrase_segments(query):
        out.extend(seg)
    return out


# ── 过滤器校验与 SQL 片段 ───────────────────────────────────────────

def _is_number(value: Any) -> bool:
    return (not isinstance(value, bool)) and isinstance(value, (int, float)) and math.isfinite(value)


def validate_event_filters(filters: Any) -> list[dict[str, Any]]:
    if filters is None:
        return []
    if not isinstance(filters, list):
        raise _err(ERR_INVALID_FILTER, 'session filters must be an array')
    out: list[dict[str, Any]] = []
    for raw in filters:
        if not isinstance(raw, dict):
            raise _err(ERR_INVALID_FILTER, 'session filter must be an object')
        kind = raw.get('kind')
        if kind in ('seq', 'time'):
            frm, to = raw.get('from'), raw.get('to')
            if frm is not None and not _is_number(frm):
                raise _err(ERR_INVALID_FILTER, f'{kind} filter from must be finite')
            if to is not None and not _is_number(to):
                raise _err(ERR_INVALID_FILTER, f'{kind} filter to must be finite')
            if frm is not None and to is not None and frm > to:
                raise _err(ERR_INVALID_FILTER, f'{kind} filter from must be less than or equal to to')
            out.append({k: v for k, v in (('kind', kind), ('from', frm), ('to', to)) if v is not None})
        elif kind == 'type':
            values = raw.get('values')
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise _err(ERR_INVALID_FILTER, 'type filter values must be an array of strings')
            out.append({'kind': 'type', 'values': list(values)})
        elif kind == 'surface':
            values = raw.get('values')
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise _err(ERR_INVALID_FILTER, 'surface filter values must be an array of strings')
            for v in values:
                if v not in ALLOWED_SURFACES:
                    raise _err(ERR_INVALID_FILTER, f'session surface filter contains unknown value "{v}"')
            out.append({'kind': 'surface', 'values': list(values)})
        elif kind == 'text':
            raise _err(ERR_INVALID_FILTER, 'session-search metadata filters do not accept text clauses')
        else:
            raise _err(ERR_INVALID_FILTER, f'unknown filter kind {kind!r}')
    return out


def _build_event_where(filters: Sequence[dict[str, Any]]) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for f in filters:
        kind = f['kind']
        if kind == 'seq':
            if 'from' in f:
                clauses.append('m.seq >= ?')
                params.append(f['from'])
            if 'to' in f:
                clauses.append('m.seq <= ?')
                params.append(f['to'])
        elif kind == 'time':
            if 'from' in f:
                clauses.append('CAST(UNIX_TIMESTAMP(m.ev_time) * 1000 AS SIGNED) >= ?')
                params.append(f['from'])
            if 'to' in f:
                clauses.append('CAST(UNIX_TIMESTAMP(m.ev_time) * 1000 AS SIGNED) <= ?')
                params.append(f['to'])
        elif kind == 'type':
            vals = f['values']
            if not vals:
                clauses.append('0')
            else:
                clauses.append('m.ev_type IN (' + ','.join('?' for _ in vals) + ')')
                params.extend(vals)
        elif kind == 'surface':
            vals = f['values']
            if not vals:
                clauses.append('0')
            else:
                clauses.append("COALESCE(es.surface, 'log-only') IN (" + ','.join('?' for _ in vals) + ')')
                params.extend(vals)
    return clauses, params


# ── snippet（等价上游 makeSnippet 的码点截断） ──────────────────────

def _find_anchor(clean: str, query: str) -> int:
    if not clean:
        return 0
    lowered = clean.lower()
    q = query.strip().lower()
    if q:
        idx = lowered.find(q)
        if idx >= 0:
            return len(clean[:idx])
    for token in phrase_tokens(query):
        idx = lowered.find(token.lower())
        if idx >= 0:
            return len(clean[:idx])
    return 0


def make_snippet(body: str | None, query: str, max_chars: int) -> str:
    clean = _WS_RE.sub(' ', body or '').strip()
    chars = list(clean)                                   # Python str = Unicode 码点
    if len(chars) <= max_chars:
        return clean
    if max_chars <= 1:
        return '…'
    match_start = min(_find_anchor(clean, query), len(chars) - 1)
    start = max(0, match_start - max_chars // 3)
    prefix = '…' if start > 0 else ''
    suffix = '…'
    content_length = max_chars - len(prefix) - len(suffix)
    if content_length < 1:
        start = match_start
        suffix = ''
        content_length = max_chars - len(prefix) - len(suffix)
    elif match_start >= start + content_length:
        start = match_start - content_length + 1
    end = min(len(chars), start + content_length)
    if end == len(chars):
        suffix = ''
        content_length = max_chars - len(prefix)
        start = max(0, end - content_length)
    end = min(len(chars), start + content_length)
    return prefix + ''.join(chars[start:end]) + suffix


# ── 后端本体 ────────────────────────────────────────────────────────

def _sql_like_escape(value: str) -> str:
    return value.replace('!', '!!').replace('%', '!%').replace('_', '!_')


class _QueryMatcher:
    r"""按 chunk 的字面短语匹配器（事件单会话扫描用，与 FTS 表达式同族语义）。

    · CJK chunk：整段字面连续匹配（与 bigram phrase 等价）；
    · 非 CJK chunk：词序列，词间只允许非词字符（与 InnoDB phrase 行为一致），
      词边界由 (?<!\w)/(?!\w) 保证（'OR' 不当 'for' 的子串）。
    """

    def __init__(self, query: str) -> None:
        self.segments: list[tuple[str, Any]] = []
        self.like_patterns: list[str] = []
        for is_cjk, chunk in iter_chunks(query):
            if is_cjk:
                self.segments.append(('cjk', chunk))
                self.like_patterns.append('%' + _sql_like_escape(chunk) + '%')
            else:
                words = _WORD_ONLY_RE.findall(chunk)
                if words:
                    pattern = r'(?<!\w)' + r'[^\w]*'.join(re.escape(w) for w in words) + r'(?!\w)'
                    self.segments.append(('words', re.compile(pattern, re.IGNORECASE | re.UNICODE)))
                    self.like_patterns.append('%' + '%'.join(_sql_like_escape(w) for w in words) + '%')

    @property
    def empty(self) -> bool:
        return not self.segments

    def matches(self, body: str) -> bool:
        for kind, value in self.segments:
            if kind == 'cjk':
                if value not in body:
                    return False
            elif value.search(body) is None:
                return False
        return True

    def match_count(self, body: str) -> int:
        total = 0
        for kind, value in self.segments:
            if kind == 'cjk':
                total += body.count(value)
            else:
                total += len(value.findall(body))
        return total

class SessionQueryBackend:
    """无状态后端：每次操作新建一条即弃只读连接（短超时，不重试）。"""

    def __init__(self, mariadb_cfg: MariadbConfig) -> None:
        self._cfg = mariadb_cfg

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        conn = None
        cur = None
        try:
            c = self._cfg
            for attempt in range(2):
                try:
                    conn = mariadb.connect(
                        host=c.host,
                        port=int(c.port),
                        database=c.database,
                        user=c.user,
                        password=c.password,
                        connect_timeout=CONNECT_TIMEOUT_SEC,
                        read_timeout=READ_TIMEOUT_SEC,
                        write_timeout=WRITE_TIMEOUT_SEC,
                        autocommit=True,
                        init_command='SET NAMES utf8mb4',
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    # 本机 WSL mirrored loopback 已知 errno 110 抖动：仅对 OS errno 110 重试一次，
                    # 其余（如 111 ECONNREFUSED、认证失败）立即 fail-loud，不套 60s 重试预算。
                    if attempt == 0 and re.search(r'\(110\)', str(exc)):
                        time.sleep(1.0)
                        continue
                    raise
            assert conn is not None
            cur = conn.cursor(dictionary=True)
            cur.execute('SET SESSION TRANSACTION READ ONLY')
            cur.execute(f'SET SESSION max_statement_time={STATEMENT_TIMEOUT_SEC}')
            yield cur
        except SessionQueryBackendError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _err(ERR_INDEX_FAILED, f'MariaDB session query unavailable: {type(exc).__name__}: {exc}') from exc
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    # ── 公共工具 ──

    @staticmethod
    def _normalize_limit(value: Any) -> int:
        if value is None:
            return DEFAULT_LIMIT
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
            raise _err(ERR_INVALID_LIMIT, f'session-search limit must be an integer between 1 and {MAX_LIMIT}')
        limit = int(value)
        if limit < 1 or limit > MAX_LIMIT:
            raise _err(ERR_INVALID_LIMIT, f'session-search limit must be an integer between 1 and {MAX_LIMIT}')
        return limit

    @staticmethod
    def _normalize_offset(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _err(ERR_INVALID_CURSOR, 'session-search cursor offset must be a non-negative integer')
        return value

    @staticmethod
    def _normalize_snippet_chars(value: Any) -> int:
        if value is None:
            return DEFAULT_SNIPPET_CHARS
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise _err(ERR_INVALID_FILTER, 'snippetChars must be a positive integer')
        return value

    @staticmethod
    def _generation(cur: Any, scope: str, session_id: str | None = None) -> str:
        cols = ("COUNT(*) AS n, COALESCE(SUM(byte_offset),0) AS off, "
                "COALESCE(SUM(line_base),0) AS lb, COALESCE(SUM(file_bytes),0) AS fb, "
                "COALESCE(MAX(updated_at), '1970-01-01 00:00:00') AS maxt")
        if scope == 'sessions':
            cur.execute(f'SELECT {cols} FROM dsh_message_cursor')
            row = cur.fetchone() or {}
        else:
            pattern = '%/' + escape_like(session_id or '') + '/%'
            cur.execute(
                f"SELECT {cols} FROM dsh_message_cursor WHERE log_path LIKE ? ESCAPE '\\\\'",
                (pattern,),
            )
            row = cur.fetchone() or {}
        token = f"{row.get('n', 0)}:{row.get('off', 0)}:{row.get('lb', 0)}:{row.get('fb', 0)}:{row.get('maxt', '')}"
        return 'v1-' + hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]

    @staticmethod
    def _current_gens_map(cur: Any, allowed_ids: list[str]) -> dict[str, int]:
        if not allowed_ids:
            return {}
        placeholders = ','.join('?' for _ in allowed_ids)
        cur.execute(
            f'SELECT session_id, MAX(source_gens) AS current_gens '
            f'FROM dsh_message WHERE session_id IN ({placeholders}) GROUP BY session_id',
            tuple(allowed_ids),
        )
        return {str(r['session_id']): int(r['current_gens']) for r in (cur.fetchall() or [])}

    def _fetch_bodies(self, cur: Any, guids: list[str]) -> dict[str, str]:
        if not guids:
            return {}
        unique = list(dict.fromkeys(guids))
        placeholders = ','.join('?' for _ in unique)
        cur.execute(
            f'SELECT guid, body FROM dsh_message WHERE guid IN ({placeholders})',
            tuple(unique),
        )
        return {str(r['guid']): (r['body'] or '') for r in (cur.fetchall() or [])}

    @staticmethod
    def _hit_from_row(row: dict[str, Any], body: str, query: str, snippet_chars: int) -> dict[str, Any]:
        return {
            'sessionId': str(row['session_id']),
            'seq': int(row['seq']),
            'type': str(row['ev_type']),
            'time': int(row['time_ms']),
            'surface': str(row['surface']),
            'snippet': make_snippet(body, query, snippet_chars),
        }

    # ── searchSessions 小集合扫描路径 ──

    def _search_sessions_scan(
        self, cur: Any, query: str, matcher: _QueryMatcher, present_ids: list[str],
        current_gens_map: dict[str, int], filter_clauses: list[str], filter_params: list[Any],
        limit: int, offset: int, snippet_chars: int, generation: str,
    ) -> dict[str, Any]:
        placeholders = ','.join('?' for _ in present_ids)
        whitelist = ','.join('?' for _ in SEARCH_EVENTS)
        where_parts = [
            'm.session_id IN (' + placeholders + ')',
            'm.ev_type IN (' + whitelist + ')',
            "COALESCE(m.kind, '') <> 'reasoning'",
            'm.body IS NOT NULL',
        ]
        where_parts.extend(filter_clauses)
        where_parts.extend(["m.body LIKE ? ESCAPE '!'"] * len(matcher.like_patterns))
        params: list[Any] = list(present_ids)
        params.extend(SEARCH_EVENTS)
        params.extend(filter_params)
        params.extend(matcher.like_patterns)
        sql = (
            "SELECT m.session_id AS session_id, m.source_gens AS source_gens, m.seq AS seq, "
            "       m.ev_type AS ev_type, m.guid AS guid, "
            "       COALESCE(es.surface, 'log-only') AS surface, "
            "       CAST(UNIX_TIMESTAMP(m.ev_time) * 1000 AS SIGNED) AS time_ms, "
            "       m.body AS body "
            "FROM dsh_message m "
            "LEFT JOIN dsh_event_surface es "
            "  ON es.session_id = m.session_id AND es.source_gens = m.source_gens AND es.seq = m.seq "
            "WHERE " + ' AND '.join(where_parts)
        )
        cur.execute(sql, tuple(params))
        best_by_session: dict[str, tuple[tuple[Any, ...], dict[str, Any], str]] = {}
        while True:
            batch = cur.fetchmany(128)
            if not batch:
                break
            for row in batch:
                sid = str(row['session_id'])
                if int(row['source_gens']) != current_gens_map.get(sid):
                    continue
                body = row['body'] or ''
                if not matcher.matches(body):
                    continue
                count = matcher.match_count(body)
                seq = int(row['seq'])
                guid = str(row['guid'])
                key = (-count, len(body), -int(row['time_ms']), -seq, guid)
                prev = best_by_session.get(sid)
                if prev is None or key < prev[0]:
                    best_by_session[sid] = (key, row, guid)
        ordered = sorted(best_by_session.values(), key=lambda item: item[0])
        has_more = len(ordered) > offset + limit
        page_rows = ordered[offset:offset + limit]
        bodies = self._fetch_bodies(cur, [item[2] for item in page_rows])
        items = []
        for _key, row, guid in page_rows:
            hit = self._hit_from_row(row, bodies.get(guid, ''), query, snippet_chars)
            items.append({'sessionId': hit['sessionId'], 'bestMatch': hit})
        return {'ok': True, 'items': items, 'hasMore': has_more, 'generation': generation}

    # ── searchSessions ──

    def search_sessions(self, payload: dict[str, Any]) -> dict[str, Any]:
        query = normalize_query(payload.get('query'))
        event_filters = validate_event_filters(payload.get('eventFilters'))
        limit = self._normalize_limit(payload.get('limit'))
        offset = self._normalize_offset(payload.get('offset'))
        snippet_chars = self._normalize_snippet_chars(payload.get('snippetChars'))
        allowed_raw = payload.get('allowedSessionIds')
        if not isinstance(allowed_raw, list) or any(not isinstance(v, str) for v in allowed_raw):
            raise _err(ERR_INVALID_FILTER, 'allowedSessionIds must be an array of strings')
        allowed = list(dict.fromkeys(allowed_raw))
        expected = payload.get('expectedGeneration')
        if expected is not None and not isinstance(expected, str):
            raise _err(ERR_INVALID_CURSOR, 'expectedGeneration must be text')
        expression = build_fts_expression(query)
        filter_clauses, filter_params = _build_event_where(event_filters)
        whitelist = ','.join('?' for _ in SEARCH_EVENTS)

        with self._cursor() as cur:
            generation = self._generation(cur, 'sessions')
            if expected is not None and expected != generation:
                raise _err(ERR_STALE_CURSOR, 'session-search cursor is stale: corpus changed since it was issued')
            if not expression or not allowed:
                return {'ok': True, 'items': [], 'hasMore': False, 'generation': generation}
            current_gens_map = self._current_gens_map(cur, allowed)
            if not current_gens_map:
                return {'ok': True, 'items': [], 'hasMore': False, 'generation': generation}
            present_ids = list(current_gens_map.keys())
            matcher = _QueryMatcher(query)
            if len(present_ids) <= SCAN_MODE_MAX_SESSIONS:
                cnt_placeholders = ','.join('?' for _ in present_ids)
                cur.execute(
                    'SELECT COUNT(*) AS n FROM dsh_message WHERE session_id IN (' + cnt_placeholders + ')',
                    tuple(present_ids),
                )
                row_count = int((cur.fetchone() or {}).get('n', 0))
                if row_count <= SCAN_MODE_MAX_ROWS:
                    return self._search_sessions_scan(
                        cur, query, matcher, present_ids, current_gens_map,
                        filter_clauses, filter_params, limit, offset, snippet_chars, generation,
                    )
            placeholders = ','.join('?' for _ in present_ids)
            where_filters = (' AND ' + ' AND '.join(filter_clauses)) if filter_clauses else ''
            base_sql = (
                "SELECT m.session_id AS session_id, m.source_gens AS source_gens, "
                "       m.seq AS seq, m.ev_type AS ev_type, m.guid AS guid, "
                "       COALESCE(es.surface, 'log-only') AS surface, "
                "       CAST(UNIX_TIMESTAMP(m.ev_time) * 1000 AS SIGNED) AS time_ms "
                "FROM dsh_message_fts f "
                "JOIN dsh_message m ON m.guid = f.guid "
                "LEFT JOIN dsh_event_surface es "
                "  ON es.session_id = m.session_id AND es.source_gens = m.source_gens AND es.seq = m.seq "
                "WHERE MATCH(f.body_tokenized) AGAINST(? IN BOOLEAN MODE) "
                "  AND m.ev_type IN (" + whitelist + ") "
                "  AND COALESCE(m.kind, '') <> 'reasoning' "
                "  AND m.body IS NOT NULL "
                "  AND m.session_id IN (" + placeholders + ")" + where_filters
            )
            needs = offset + limit + 1
            cap = max(512, needs * 8)
            chosen: list[dict[str, Any]] = []
            has_more = False
            while True:
                params: list[Any] = [expression]
                params.extend(SEARCH_EVENTS)
                params.extend(present_ids)
                params.extend(filter_params)
                params.append(cap)
                cur.execute(base_sql + ' LIMIT ?', tuple(params))
                seen: set[str] = set()
                chosen = []
                has_more = False
                enough = False
                while True:
                    batch = cur.fetchmany(256)
                    if not batch:
                        break
                    for row in batch:
                        sid = str(row['session_id'])
                        if sid in seen:
                            continue
                        if int(row['source_gens']) != current_gens_map.get(sid):
                            continue
                        seen.add(sid)
                        if len(seen) <= offset:
                            continue
                        if len(chosen) < limit:
                            chosen.append(row)
                        else:
                            has_more = True
                            enough = True
                            break
                    if enough:
                        break
                if enough or len(seen) >= needs or len(seen) < cap:
                    break
                if cap >= 50000:
                    break
                cap = min(50000, cap * 4)
            bodies = self._fetch_bodies(cur, [str(r['guid']) for r in chosen])
            items = []
            for row in chosen:
                hit = self._hit_from_row(row, bodies.get(str(row['guid']), ''), query, snippet_chars)
                items.append({'sessionId': hit['sessionId'], 'bestMatch': hit})
            return {'ok': True, 'items': items, 'hasMore': has_more, 'generation': generation}

    # ── searchEvents ──

    def search_events(self, payload: dict[str, Any]) -> dict[str, Any]:
        session_id = payload.get('sessionId')
        if not isinstance(session_id, str) or not session_id:
            raise _err(ERR_INVALID_FILTER, 'session-search session id must be text')
        query = normalize_query(payload.get('query'))
        filters = validate_event_filters(payload.get('filters'))
        limit = self._normalize_limit(payload.get('limit'))
        offset = self._normalize_offset(payload.get('offset'))
        snippet_chars = self._normalize_snippet_chars(payload.get('snippetChars'))
        expected = payload.get('expectedGeneration')
        if expected is not None and not isinstance(expected, str):
            raise _err(ERR_INVALID_CURSOR, 'expectedGeneration must be text')
        matcher = _QueryMatcher(query)
        filter_clauses, filter_params = _build_event_where(filters)
        whitelist = ','.join('?' for _ in SEARCH_EVENTS)

        with self._cursor() as cur:
            generation = self._generation(cur, 'events', session_id)
            if expected is not None and expected != generation:
                raise _err(ERR_STALE_CURSOR, 'session-search cursor is stale: corpus changed since it was issued')
            cur.execute(
                'SELECT MAX(source_gens) AS current_gens FROM dsh_message WHERE session_id = ?',
                (session_id,),
            )
            row = cur.fetchone() or {}
            current_gens = row.get('current_gens')
            if matcher.empty or current_gens is None:
                return {'ok': True, 'items': [], 'hasMore': False, 'generation': generation}
            where_parts = [
                'm.session_id = ?',
                'm.source_gens = ?',
                'm.ev_type IN (' + whitelist + ')',
                "COALESCE(m.kind, '') <> 'reasoning'",
                'm.body IS NOT NULL',
            ]
            where_parts.extend(filter_clauses)
            where_parts.extend(["m.body LIKE ? ESCAPE '!'"] * len(matcher.like_patterns))
            params: list[Any] = [session_id, int(current_gens)]
            params.extend(SEARCH_EVENTS)
            params.extend(filter_params)
            params.extend(matcher.like_patterns)
            sql = (
                "SELECT m.session_id AS session_id, m.seq AS seq, m.ev_type AS ev_type, "
                "       m.guid AS guid, COALESCE(es.surface, 'log-only') AS surface, "
                "       CAST(UNIX_TIMESTAMP(m.ev_time) * 1000 AS SIGNED) AS time_ms, "
                "       m.body AS body "
                "FROM dsh_message m "
                "LEFT JOIN dsh_event_surface es "
                "  ON es.session_id = m.session_id AND es.source_gens = m.source_gens AND es.seq = m.seq "
                "WHERE " + ' AND '.join(where_parts)
            )
            cur.execute(sql, tuple(params))
            best_by_seq: dict[int, tuple[tuple[Any, ...], dict[str, Any], str]] = {}
            while True:
                batch = cur.fetchmany(128)
                if not batch:
                    break
                for row in batch:
                    body = row['body'] or ''
                    if not matcher.matches(body):
                        continue
                    count = matcher.match_count(body)
                    seq = int(row['seq'])
                    guid = str(row['guid'])
                    key = (-count, len(body), -int(row['time_ms']), -seq, guid)
                    prev = best_by_seq.get(seq)
                    if prev is None or key < prev[0]:
                        best_by_seq[seq] = (key, row, guid)
            ordered = sorted(best_by_seq.values(), key=lambda item: item[0])
            has_more = len(ordered) > offset + limit
            page_rows = ordered[offset:offset + limit]
            bodies = self._fetch_bodies(cur, [item[2] for item in page_rows])
            items = [self._hit_from_row(row, bodies.get(guid, ''), query, snippet_chars)
                     for _key, row, guid in page_rows]
            return {'ok': True, 'items': items, 'hasMore': has_more, 'generation': generation}
    # ── generation ──

    def generation(self, payload: dict[str, Any]) -> dict[str, Any]:
        scope = payload.get('scope')
        if scope not in ('sessions', 'events'):
            raise _err(ERR_INVALID_FILTER, 'scope must be sessions or events')
        session_id = payload.get('sessionId')
        if scope == 'events' and (not isinstance(session_id, str) or not session_id):
            raise _err(ERR_INVALID_FILTER, 'events scope requires sessionId')
        with self._cursor() as cur:
            generation = self._generation(cur, scope, session_id)
        return {'ok': True, 'generation': generation}
