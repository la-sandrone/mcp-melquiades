#!/usr/bin/env python3
# 文件名: tools/backfill_event_surface.py
# 摘要: 一次性/可重跑回填 dsh_event_surface（从当前 DSH 会话日志计算 surface）。
#       只读日志 + 写小表；不在 MCP 启动路径上，不影响搜索。
# 依赖: melquiades.{config,dbcore,event_surface}, harvest.{runner,reader}

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from melquiades.config import Config, default_config_path
from melquiades.dbcore import MariaDB
from melquiades.event_surface import (
    SurfaceEventError,
    compute_surface_rows,
    ensure_event_surface_table,
    replace_surface_rows,
)
from melquiades.harvest.reader import read_new_lines, split_lines_to_events
from melquiades.harvest.runner import _gens_of_filename, discover_session_logs


def _session_id_of(path: str, events: list[dict]) -> str:
    for obj in events:
        if isinstance(obj, dict) and obj.get('type') == 'session' and isinstance(obj.get('id'), str):
            return obj['id']
    parent = Path(path).parent.name
    return parent if parent.startswith('session-') else parent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='回填 DSH 事件 surface 表（dsh_event_surface）')
    ap.add_argument('--config', default=str(default_config_path()), help='config.yaml 路径')
    ap.add_argument('--limit', type=int, default=0, help='只处理前 N 个日志（测试用）')
    ap.add_argument('--session', default='', help='只处理指定 session_id 的日志')
    args = ap.parse_args(argv)

    cfg = Config.load(args.config)
    logs = discover_session_logs(cfg.sessions_path)
    if args.session:
        logs = [p for p in logs if args.session in p]
    if args.limit and args.limit > 0:
        logs = logs[:args.limit]
    print(f'sessions_path={cfg.sessions_path} logs={len(logs)}', flush=True)

    db = MariaDB(cfg.mariadb)
    ensure_event_surface_table(db)

    t0 = time.monotonic()
    done = 0
    total_rows = 0
    errors: list[str] = []
    for path in logs:
        done += 1
        try:
            gens = _gens_of_filename(Path(path).name)
            if gens is None:
                raise ValueError(f'非会话日志名: {Path(path).name}')
            res = read_new_lines(path, 0, 0)
            if res.error:
                raise RuntimeError(res.error)
            events = split_lines_to_events(res.lines)
            session_id = _session_id_of(path, events)
            if not session_id.startswith('session-'):
                session_id = f'session-{session_id}'
            rows = compute_surface_rows(events)
            n = replace_surface_rows(db, session_id, gens, rows)
            total_rows += n
            if done % 20 == 0 or done == len(logs):
                elapsed = time.monotonic() - t0
                print(f'[{done}/{len(logs)}] rows={total_rows} elapsed={elapsed:.1f}s', flush=True)
        except (SurfaceEventError, ValueError, RuntimeError) as exc:
            msg = f'{path}: {type(exc).__name__}: {exc}'
            errors.append(msg)
            print('ERROR', msg, file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001
            msg = f'{path}: {type(exc).__name__}: {exc}'
            errors.append(msg)
            print('ERROR', msg, file=sys.stderr, flush=True)

    elapsed = time.monotonic() - t0
    print(f'done logs={done} rows={total_rows} errors={len(errors)} elapsed={elapsed:.1f}s')
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
