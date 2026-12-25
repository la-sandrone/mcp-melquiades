#!/usr/bin/env python3
"""重建 dsh_fork_family（fork 家族 canonical 表，2026-12-25 P1）。

用法:
  python3 tools/rebuild_fork_family.py            # 重算并写入 MariaDB
  python3 tools/rebuild_fork_family.py --dry-run  # 只算不写
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from melquiades.config import Config          # noqa: E402
from melquiades.dbcore import MariaDB         # noqa: E402
from melquiades.fork_family import rebuild_fork_family  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = Config.load(args.config)
    db = MariaDB(cfg.mariadb)
    summary = rebuild_fork_family(db, cfg, dry_run=args.dry_run)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())