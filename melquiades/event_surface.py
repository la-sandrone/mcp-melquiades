"""
文件名: melquiades/event_surface.py
摘要: DSH 事件 surface 元数据（current / shadowed；缺行 = log-only）的纯逻辑与入库辅助。
依赖: 无（纯函数）；DB 辅助只使用传入的 MariaDB 兼容对象。

为什么需要这张表（2026-12-16 T19 勘察）：
  · `dsh_message.is_shadowed` 是旧逻辑「body 含 ░ 替换桩」，不是 DSH surface；
  · `dsh_compaction_v2.shadowed_guids` 只覆盖压缩遮蔽，漏 tool/result、system/message 改写；
  · surface 的真源是日志事件上的 surfaceOp：`append` / `{op:'replace',startSeq,endSeq}`。

★ replace 的 startSeq/endSeq 是 **surface 节点顺序**里的区间端点，不是数值大小顺序：
  一次替换会把新事件 seq 插回被替换区间的位置，于是后续替换可能 startSeq > endSeq（数值）
  而位置仍是 start_idx <= end_idx。因此表里为 current 行保存 `surface_ord`（surface 顺序），
  shadowed 行 surface_ord=NULL；缺行按 log-only 处理。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterable

logger = logging.getLogger(__name__)

EVENT_SURFACE_DDL = """
CREATE TABLE IF NOT EXISTS dsh_event_surface (
  session_id   CHAR(44) NOT NULL,
  source_gens  SMALLINT UNSIGNED NOT NULL,
  seq          INT NOT NULL,
  surface      ENUM('current','shadowed') NOT NULL,
  surface_ord  INT DEFAULT NULL COMMENT 'current 节点的 surface 顺序；shadowed 为 NULL',
  PRIMARY KEY (session_id, source_gens, seq),
  KEY idx_event_surface (surface),
  KEY idx_event_surface_order (session_id, source_gens, surface, surface_ord)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci
  COMMENT='DSH 事件 surface（缺行=log-only）；由收割增量维护 + 离线回填'
"""


class SurfaceEventError(ValueError):
    """日志里的 surfaceOp 不在已知形态内（不静默猜）。"""


@contextmanager
def _write_transaction(db: Any):
    """优先用 db.transaction() 保证一批 surface 更新原子；兼容最小 stub。"""
    tx = getattr(db, 'transaction', None)
    if callable(tx):
        with tx() as cur:
            yield cur
        return
    with db.cursor(readonly=False) as cur:
        yield cur


def ensure_event_surface_table(db: Any) -> str:
    """幂等建表。返回 'skipped:already' / 'created'。"""
    try:
        if db.table_exists('dsh_event_surface'):
            return 'skipped:already'
    except AttributeError:
        pass
    db.execute(EVENT_SURFACE_DDL)
    return 'created'


def _event_seq(obj: dict[str, Any]) -> int | None:
    seq = obj.get('seq')
    if isinstance(seq, bool) or not isinstance(seq, int):
        return None
    return seq


def _surface_op(obj: dict[str, Any]) -> tuple[str, int, int] | None:
    """解析一条事件的 surfaceOp → ('append',0,0) / ('replace',start,end) / None。"""
    so = obj.get('surfaceOp')
    if so is None:
        return None
    seq = _event_seq(obj)
    if seq is None:
        raise SurfaceEventError(f'event has surfaceOp but no integer seq: {obj.get("type")!r}')
    if so == 'append':
        return ('append', 0, 0)
    if isinstance(so, dict) and so.get('op') == 'replace':
        # v4 用 startSeq/endSeq；legacy v0 日志用 start/end（迁移时改名，区间语义一致）
        start = so.get('startSeq', so.get('start'))
        end = so.get('endSeq', so.get('end'))
        if (isinstance(start, bool) or not isinstance(start, int)
                or isinstance(end, bool) or not isinstance(end, int)):
            raise SurfaceEventError(
                f'replace surfaceOp at seq {seq} has non-integer range: {so!r}')
        if end >= seq:
            raise SurfaceEventError(
                f'replace surfaceOp at seq {seq} shadows future/own seq endSeq={end}')
        return ('replace', start, end)
    raise SurfaceEventError(f'unsupported surfaceOp at seq {seq}: {so!r}')


def compute_surface_rows(events: Iterable[Any]) -> list[tuple[int, str, int | None]]:
    """按 DSH foldSurface 的节点/替换语义，算出 (seq, surface, surface_ord) 列表。

    只含 current / shadowed；无 surfaceOp 的事件（log-only）不出现。
    · surfaceOp === 'append' → 追加到 surface nodes，记 current；
    · surfaceOp === replace(startSeq,endSeq) → 从 nodes 找端点位置 idx_start/idx_end
      （注意是 surface 顺序，不是数值顺序），区间内节点标 shadowed，原位换成事件 seq。
    """
    nodes: list[int] = []
    shadowed: set[int] = set()
    for obj in events:
        if not isinstance(obj, dict):
            continue
        parsed = _surface_op(obj)
        if parsed is None:
            continue
        kind, start, end = parsed
        seq = _event_seq(obj)
        assert seq is not None
        if kind == 'append':
            nodes.append(seq)
            continue
        try:
            start_idx = nodes.index(start)
            end_idx = nodes.index(end) if end != start else start_idx
        except ValueError as exc:
            raise SurfaceEventError(
                f'replace at seq {seq} references non-surface range {start}..{end}') from exc
        if start_idx > end_idx:
            raise SurfaceEventError(
                f'replace at seq {seq} has reversed surface positions for {start}..{end}')
        removed = nodes[start_idx:end_idx + 1]
        shadowed.update(removed)
        nodes[start_idx:end_idx + 1] = [seq]
    out: list[tuple[int, str, int | None]] = []
    current_set = set(nodes)
    for ord_idx, seq in enumerate(nodes):
        out.append((seq, 'current', ord_idx))
    for seq in shadowed:
        if seq not in current_set:
            out.append((seq, 'shadowed', None))
    out.sort(key=lambda row: row[0])
    return out


def compute_surface_map(events: Iterable[Any]) -> dict[int, str]:
    """兼容/测试用：仅返回 seq → current/shadowed。"""
    return {seq: surface for seq, surface, _ord in compute_surface_rows(events)}


def apply_surface_events(db: Any, session_id: str, gens: int, events: Iterable[Any]) -> int:
    """增量维护 surface。batch 内按事件顺序执行；整体包在事务里避免半应用。"""
    parsed: list[tuple[str, int, int, int]] = []
    for obj in events:
        if not isinstance(obj, dict):
            continue
        op = _surface_op(obj)
        if op is None:
            continue
        kind, start, end = op
        seq = _event_seq(obj)
        assert seq is not None
        parsed.append((kind, seq, start, end))
    if not parsed:
        return 0
    ensure_event_surface_table(db)
    ops = 0
    with _write_transaction(db) as cur:
        for kind, seq, start, end in parsed:
            if kind == 'append':
                # 幂等：该 seq 已有行（cursor 推进失败后的重放）则跳过
                cur.execute(
                    'SELECT surface FROM dsh_event_surface WHERE session_id=? AND source_gens=? AND seq=?',
                    (session_id, int(gens), seq),
                )
                if cur.fetchone() is not None:
                    continue
                cur.execute(
                    'SELECT COALESCE(MAX(surface_ord), -1) AS m FROM dsh_event_surface '
                    "WHERE session_id=? AND source_gens=? AND surface='current'",
                    (session_id, int(gens)),
                )
                next_ord = int((cur.fetchone() or {}).get('m', -1)) + 1
                cur.execute(
                    'INSERT INTO dsh_event_surface (session_id, source_gens, seq, surface, surface_ord) '
                    "VALUES (?,?,?,'current',?) "
                    "ON DUPLICATE KEY UPDATE surface='current', surface_ord=VALUES(surface_ord)",
                    (session_id, int(gens), seq, next_ord),
                )
                ops += 1
                continue
            # replace：幂等——若替换事件 seq 已存在 current，说明已应用过
            cur.execute(
                'SELECT surface, surface_ord FROM dsh_event_surface WHERE session_id=? AND source_gens=? AND seq=?',
                (session_id, int(gens), seq),
            )
            existing = cur.fetchone()
            if existing is not None and existing.get('surface') == 'current':
                continue
            cur.execute(
                "SELECT seq, surface_ord FROM dsh_event_surface WHERE session_id=? AND source_gens=? "
                "AND surface='current' AND seq IN (?,?)",
                (session_id, int(gens), start, end),
            )
            rows = cur.fetchall() or []
            by_seq = {int(r['seq']): int(r['surface_ord']) for r in rows}
            if start not in by_seq or end not in by_seq:
                raise SurfaceEventError(
                    f'replace seq {seq} references nodes not on current surface: {start}..{end}')
            start_ord, end_ord = by_seq[start], by_seq[end]
            if start_ord > end_ord:
                raise SurfaceEventError(
                    f'replace seq {seq} has reversed surface positions: {start}@{start_ord} > {end}@{end_ord}')
            cur.execute(
                "UPDATE dsh_event_surface SET surface='shadowed', surface_ord=NULL "
                "WHERE session_id=? AND source_gens=? AND surface='current' "
                "AND surface_ord BETWEEN ? AND ?",
                (session_id, int(gens), start_ord, end_ord),
            )
            removed = end_ord - start_ord + 1
            if removed > 1:
                cur.execute(
                    "UPDATE dsh_event_surface SET surface_ord = surface_ord - ? "
                    "WHERE session_id=? AND source_gens=? AND surface='current' AND surface_ord > ?",
                    (removed - 1, session_id, int(gens), end_ord),
                )
            cur.execute(
                'INSERT INTO dsh_event_surface (session_id, source_gens, seq, surface, surface_ord) '
                "VALUES (?,?,?,'current',?) "
                "ON DUPLICATE KEY UPDATE surface='current', surface_ord=VALUES(surface_ord)",
                (session_id, int(gens), seq, start_ord),
            )
            ops += 1
    return ops


def reset_surface_session(db: Any, session_id: str, gens: int) -> int:
    """清掉某会话某代的 surface 行（日志被截断/重写时用）。"""
    ensure_event_surface_table(db)
    with _write_transaction(db) as cur:
        cur.execute(
            'DELETE FROM dsh_event_surface WHERE session_id=? AND source_gens=?',
            (session_id, int(gens)),
        )
        return int(cur.rowcount or 0)


def replace_surface_rows(
    db: Any, session_id: str, gens: int, rows: list[tuple[int, str, int | None]]
) -> int:
    """回填用：整会话替换（DELETE + 批量 INSERT）。返回写入行数。"""
    ensure_event_surface_table(db)
    with _write_transaction(db) as cur:
        cur.execute(
            'DELETE FROM dsh_event_surface WHERE session_id=? AND source_gens=?',
            (session_id, int(gens)),
        )
        if rows:
            cur.executemany(
                'INSERT INTO dsh_event_surface (session_id, source_gens, seq, surface, surface_ord) '
                "VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE surface=VALUES(surface), "
                "surface_ord=VALUES(surface_ord)",
                [(session_id, int(gens), int(seq), surface, ord_idx)
                 for seq, surface, ord_idx in rows],
            )
    return len(rows)
