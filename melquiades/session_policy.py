"""
文件名: melquiades/session_policy.py
摘要: 会话级检索口径 —— DSH 已归档会话与 subagent 子智能体会话的判定、缓存与 SQL 过滤。
依赖: melquiades.session_meta(normalize_session_id), melquiades.tokenizer(escape_like)

官方口径（2026-12-23 核实，DSH v0.3.0-rc.2）:
  · 已归档：workspace 领域（version 2）global.archivedSessionIds 中的 Session id 集合；
    运行时真相源是 ctx.workspaceRegistry.archivedSessionIds。
  · 持久化：storages/workspace.json（JSON single 布局，字段 global.archivedSessionIds）。
  · 归档不删除日志；会话仍在 sessions/，仍被收割 ⇒ 检索默认必须自行排除。
  · 子智能体（subagent）：DSH 对 subagent 会话使用裸 UUID id（目录名也是裸 UUID，
    主会话是 session-<uuid>）；官方 list_session 从不返回 subagent 会话。
  · 多 home 口径：会话属于哪个 home，就按哪个 home 的归档名单判定；
    未显式点名会话的全局检索，以【现行 live home】的归档名单为基准。

为什么不在 MariaDB 里复制一份归档状态：workspace.json 是 DSH 的唯一真相源，
多存一份只会制造「数据巴别塔」与时序差；这里按 mtime/size 缓存，变了就重读。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from melquiades.session_meta import normalize_session_id
from melquiades.tokenizer import escape_like

logger = logging.getLogger(__name__)

ARCHIVED_MODES = ("exclude", "include", "only")
ARCHIVED_DEFAULT_ON_EXCLUDE = True

# DSH 会话目录名：主会话 session-<uuid>；subagent 裸 <uuid>。
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def strip_session_prefix(session_id: str) -> str:
    s = (session_id or "").strip()
    return s[len("session-"):] if s.startswith("session-") else s


def _norm_archived_ids(raw: Any, warnings: list[str], where: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        warnings.append(f"{where}: archivedSessionIds 不是数组（{type(raw).__name__}）")
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(normalize_session_id(item))
        else:
            warnings.append(f"{where}: archivedSessionIds 含非字符串项 {item!r}")
    return out


def discover_homes(dsh_home: Optional[str], harness_dir: Optional[str]) -> list[Path]:
    """当前活 home 优先，其后按名排序列出 harness_dir 下的 dsh-domus*。"""
    homes: list[Path] = []
    seen: set[str] = set()

    def _add(p: Any) -> None:
        if not p:
            return
        path = Path(str(p))
        key = str(path)
        try:
            key = str(path.resolve())
        except OSError:
            pass
        if key not in seen:
            seen.add(key)
            homes.append(path)

    if dsh_home:
        _add(dsh_home)
    if harness_dir:
        try:
            for p in sorted(Path(str(harness_dir)).glob("dsh-domus*")):
                if p.is_dir() and (p / "storages").is_dir():
                    _add(p)
        except OSError:
            pass
    return homes


@dataclass
class HomeArchiveState:
    home: Path
    archived: frozenset[str] = frozenset()
    members: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()
    stat_key: Optional[tuple[int, int]] = None
    loaded_file: str = ""


def _workspace_file(home: Path) -> Optional[Path]:
    primary = home / "storages" / "workspace.json"
    if primary.is_file():
        return primary
    # per-record 布局：<root>/<unit>/global.json（当前部署不用，做兼容读）。
    per_record = home / "storages" / "workspace" / "global.json"
    if per_record.is_file():
        return per_record
    return None


def _load_home_state(home: Path, current_home: Optional[Path]) -> HomeArchiveState:
    file = _workspace_file(home)
    warnings: list[str] = []
    if file is None:
        if current_home is not None and _same_path(home, current_home):
            sessions = home / "sessions"
            try:
                has_sessions = sessions.is_dir() and next(sessions.glob("*/*"), None) is not None
            except OSError:
                has_sessions = False
            if has_sessions:
                warnings.append(
                    f"{home}: 找不到 storages/workspace.json（会话存在）；归档名单按空处理")
        return HomeArchiveState(home=home, warnings=tuple(warnings))
    try:
        st = file.stat()
        stat_key = (int(st.st_mtime_ns), int(st.st_size))
    except OSError as exc:
        return HomeArchiveState(home=home, warnings=(f"{file}: stat 失败: {exc}",))

    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return HomeArchiveState(home=home,
                                warnings=(f"{file}: 读取/解析失败（{type(exc).__name__}: {exc}）；归档名单按空处理",),
                                stat_key=stat_key, loaded_file=str(file))
    if not isinstance(data, dict):
        return HomeArchiveState(home=home,
                                warnings=(f"{file}: 顶层不是 JSON 对象；归档名单按空处理",),
                                stat_key=stat_key, loaded_file=str(file))

    unit = data.get("unit")
    if not isinstance(unit, dict) or unit.get("name") != "workspace":
        warnings.append(f"{file}: unit 不是 workspace（{unit!r}）——继续尝试读取 global")
    elif unit.get("version") != 2:
        warnings.append(
            f"{file}: workspace 领域版本为 {unit.get('version')!r}（期望 2）；归档字段可能有变")

    glob = data.get("global")
    if glob is None and "record" in data:
        # per-record 布局：{version, record: <global value>}
        rec = data.get("record")
        if isinstance(rec, dict):
            glob = rec
    archived: list[str] = []
    members: set[str] = set()
    if isinstance(glob, dict):
        archived = _norm_archived_ids(glob.get("archivedSessionIds"), warnings, str(file))
    elif glob is not None:
        warnings.append(f"{file}: global 不是对象（{type(glob).__name__}）")
    tables = data.get("tables")
    if isinstance(tables, dict):
        workspaces = tables.get("workspaces")
        if isinstance(workspaces, dict):
            for w in workspaces.values():
                if isinstance(w, dict):
                    for sid in (w.get("sessionIds") or []):
                        if isinstance(sid, str) and sid.strip():
                            members.add(normalize_session_id(sid))
    return HomeArchiveState(
        home=home,
        archived=frozenset(archived),
        members=frozenset(members),
        warnings=tuple(warnings),
        stat_key=stat_key,
        loaded_file=str(file),
    )


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


class SessionArchiveIndex:
    """DSH 归档名单的只读缓存（mtime/size 变化即重读）。"""

    def __init__(self, homes: Sequence[Path], current_home: Optional[Path] = None) -> None:
        self.homes = [Path(h) for h in homes]
        self.current_home = Path(current_home) if current_home is not None else (
            self.homes[0] if self.homes else None)
        self._states: dict[str, HomeArchiveState] = {}

    def _refresh_home(self, home: Path) -> HomeArchiveState:
        key = str(home)
        file = _workspace_file(home)
        stat_key: Optional[tuple[int, int]] = None
        if file is not None:
            try:
                st = file.stat()
                stat_key = (int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                stat_key = None
        old = self._states.get(key)
        if old is not None and old.stat_key == stat_key and old.loaded_file == (str(file) if file else ""):
            return old
        state = _load_home_state(home, self.current_home)
        self._states[key] = state
        return state

    def refresh(self) -> None:
        for home in self.homes:
            self._refresh_home(home)

    def state_for(self, home: Optional[Path]) -> HomeArchiveState:
        if home is None:
            home = self.current_home
        if home is None:
            return HomeArchiveState(home=Path("."))
        return self._refresh_home(Path(home))

    @property
    def current_state(self) -> HomeArchiveState:
        return self.state_for(self.current_home)

    @property
    def current_archived(self) -> frozenset[str]:
        return self.current_state.archived

    def archived_variants(self) -> tuple[str, ...]:
        """当前 home 的归档 id（同时含 session-<uuid> 与裸 uuid 两种形态）。"""
        vals: set[str] = set()
        for sid in self.current_archived:
            vals.add(sid)
            vals.add(strip_session_prefix(sid))
        return tuple(sorted(vals))

    def warnings(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        ordered = ([self.current_home] if self.current_home else []) + self.homes
        for home in ordered:
            if home is None:
                continue
            state = self._states.get(str(home))
            if state is None:
                continue
            for w in state.warnings:
                if w not in seen:
                    seen.add(w)
                    out.append(w)
        return out

    def locate_home(self, session_id: str, db: Any = None) -> Optional[Path]:
        """找某 session 所属的 home；找不到时回落到现行 home。"""
        sid = normalize_session_id(session_id)
        bare = strip_session_prefix(sid)
        if not bare:
            return self.current_home
        try:
            if sid in self.current_state.members:
                return self.current_home
        except Exception:  # noqa: BLE001
            pass
        # ① DB 游标路径（最可靠：已收割的会话都有 log_path）
        if db is not None:
            pat_full = f"%/session-{escape_like(bare)}/%"
            pat_bare = f"%/{escape_like(bare)}/%"
            try:
                rows = db.query(
                    "SELECT DISTINCT log_path FROM dsh_message_cursor "
                    "WHERE log_path LIKE ? ESCAPE '\\\\' OR log_path LIKE ? ESCAPE '\\\\'",
                    (pat_full, pat_bare), readonly=True) or []
            except Exception:  # noqa: BLE001
                rows = []
            found: list[Path] = []
            for r in rows:
                p = str(r.get("log_path") or "")
                idx = p.find("/sessions/")
                if idx > 0:
                    found.append(Path(p[:idx]))
            if found:
                if self.current_home is not None:
                    for h in found:
                        if _same_path(h, self.current_home):
                            return self.current_home
                return found[0]
        # ② 扫各 home 的 sessions 目录
        for home in self.homes:
            root = home / "sessions"
            for pat in (f"*/session-{bare}", f"*/{bare}"):
                try:
                    if next(root.glob(pat), None) is not None:
                        return home
                except OSError:
                    continue
        return self.current_home

    def status(self, session_id: str, db: Any = None,
               home: Optional[Path] = None) -> "ArchiveStatus":
        home = Path(home) if home is not None else self.locate_home(session_id, db)
        state = self.state_for(home)
        sid = normalize_session_id(session_id)
        archived = sid in state.archived
        # 允许显式前缀（in_session / session 以 8 位 uuid 前缀传）：只做唯一前缀匹配。
        if not archived and len("session-") < len(sid) < 44:
            hits = [a for a in state.archived if a.startswith(sid)]
            archived = len(hits) == 1
        return ArchiveStatus(archived=archived, home=home,
                             warnings=state.warnings)

    def is_archived_current(self, session_id: str) -> bool:
        return normalize_session_id(session_id) in self.current_archived


@dataclass(frozen=True)
class ArchiveStatus:
    archived: bool = False
    home: Optional[Path] = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubagentKeys:
    """subagent 会话的 UUID 集合（裸 uuid 与 session-<uuid> 两种形态都记）。"""

    bare: frozenset[str] = frozenset()
    prefixed: frozenset[str] = frozenset()

    def contains(self, session_id: str) -> bool:
        return strip_session_prefix(session_id) in self.bare

    def variants(self) -> tuple[str, ...]:
        return tuple(sorted(self.bare | self.prefixed))


def subagent_keys(db: Any = None, sessions_path: Any = None) -> SubagentKeys:
    """从收割游标与 live sessions 目录识别 subagent 会话（裸 UUID 目录/id）。"""
    bare: set[str] = set()
    if db is not None:
        try:
            rows = db.query("SELECT DISTINCT log_path FROM dsh_message_cursor",
                            readonly=True) or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent_keys: 读 dsh_message_cursor 失败: %s", exc)
            rows = []
        for r in rows:
            parent = Path(str(r.get("log_path") or "")).parent.name
            if parent and not parent.startswith("session-") and UUID_RE.match(parent):
                bare.add(parent)
    if sessions_path:
        try:
            for d in Path(str(sessions_path)).glob("*/*"):
                if d.is_dir() and not d.name.startswith("session-") and UUID_RE.match(d.name):
                    bare.add(d.name)
        except OSError:
            pass
    return SubagentKeys(bare=frozenset(bare),
                        prefixed=frozenset("session-" + b for b in bare))


def resolve_archived_mode(raw: Optional[str], cfg: Any) -> str:
    """解析 archived 模式：空串 ⇒ 按 config.dsh.exclude_archived_sessions 取默认。"""
    mode = (raw or "").strip().lower()
    if not mode:
        enabled = getattr(getattr(cfg, "dsh", None),
                          "exclude_archived_sessions", ARCHIVED_DEFAULT_ON_EXCLUDE)
        mode = "exclude" if bool(enabled) else "include"
    if mode not in ARCHIVED_MODES:
        raise ValueError(
            "archived 只能是 exclude / include / only（得到 %r）" % (raw,))
    return mode


def build_source_policy_sql(source: str, mode: str, alias: str,
                            archive_index: SessionArchiveIndex,
                            subagent: SubagentKeys) -> tuple[str, tuple[Any, ...]]:
    """按来源生成 SQL 过滤片段（含限定符 alias；无 alias 时传表名）。"""
    if source == "messages":
        column = "session_id"
    elif source == "compactions":
        column = "dsh_session"
    else:
        return "", ()
    col = f"{alias}.{column}" if alias else column
    arch = list(archive_index.archived_variants())
    sub = list(subagent.variants())
    parts: list[str] = []
    params: list[Any] = []

    def _marks(n: int) -> str:
        return ",".join("?" for _ in range(n))

    if mode == "only":
        if not arch:
            return "1=0", ()
        parts.append(f"{col} IN ({_marks(len(arch))})")
        params.extend(arch)
    elif mode == "exclude":
        vals = sorted(set(arch) | set(sub))
        if vals:
            parts.append(f"{col} NOT IN ({_marks(len(vals))})")
            params.extend(vals)
        return " AND ".join(parts), tuple(params)
    elif mode == "include":
        if sub:
            parts.append(f"{col} NOT IN ({_marks(len(sub))})")
            params.extend(sub)
        return " AND ".join(parts), tuple(params)
    else:
        raise ValueError("未知 archived 模式: %r" % (mode,))

    # mode == only：归档之外还要排除 subagent
    if sub:
        parts.append(f"{col} NOT IN ({_marks(len(sub))})")
        params.extend(sub)
    return " AND ".join(parts), tuple(params)


def explicit_target_note(archive_index: SessionArchiveIndex, session_id: str,
                         db: Any = None, subagent: Optional[SubagentKeys] = None) -> str:
    """显式按 id 访问已归档 / subagent 会话时的可见提示（绝不静默）。"""
    lines: list[str] = []
    try:
        st = archive_index.status(session_id, db=db)
        if st.archived:
            lines.append("⚠ 注意：该会话已归档（DSH workspace archive），内容很可能过时；"
                         "下面按显式指定会话返回。")
    except Exception:  # noqa: BLE001
        pass
    if subagent is not None and subagent.contains(session_id):
        lines.append("⚠ 注意：该会话是 subagent 子智能体会话（已按显式指定会话返回）。")
    return "\n".join(lines)


def brief_archive_warning(archive_index: SessionArchiveIndex, session_id: str,
                          db: Any = None,
                          subagent: Optional[SubagentKeys] = None) -> str:
    """给固定输出 schema 的 DSH 工具用的短警告（前缀贴到 snippet 上）。"""
    bits: list[str] = []
    try:
        if archive_index.status(session_id, db=db).archived:
            bits.append("⚠ 该会话已归档，内容很可能过时。")
    except Exception:  # noqa: BLE001
        pass
    if subagent is not None and subagent.contains(session_id):
        bits.append("⚠ 该会话是 subagent 子智能体会话。")
    return " ".join(bits)


def filter_allowed_sessions(allowed_ids: Sequence[str], cfg: Any, db: Any,
                            mode_raw: Optional[str] = None,
                            exempt_ids: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """HTTP 桥用：按配置排除已归档与 subagent 会话；返回 (allowed, warnings)。"""
    mode = resolve_archived_mode(mode_raw, cfg)
    idx = get_archive_index(cfg)
    idx.refresh()
    sub = subagent_keys(db, getattr(cfg, "sessions_path", None))
    warnings = idx.warnings()
    exempt = {normalize_session_id(s) for s in (exempt_ids or ()) if isinstance(s, str) and s.strip()}
    out: list[str] = []
    archived = idx.current_archived
    for raw in allowed_ids:
        sid = str(raw)
        if normalize_session_id(sid) in exempt:
            out.append(sid)          # 显式点名的会话：放行（显式 override；归档提示另贴）
            continue
        if sub.contains(sid):
            continue
        if mode == "exclude" and normalize_session_id(sid) in archived:
            continue
        out.append(sid)
    return out, warnings


_ARCHIVE_CACHE: dict[tuple[str, ...], SessionArchiveIndex] = {}


def get_archive_index(cfg: Any) -> SessionArchiveIndex:
    """进程级缓存（按 home 列表）。mtime 缓存由 SessionArchiveIndex 自己维护。"""
    current = None
    try:
        current = getattr(cfg, "dsh_home", None)
    except Exception:  # noqa: BLE001
        current = None
    harness_dir = getattr(getattr(cfg, "dsh", None), "harness_dir", None)
    homes = discover_homes(str(current) if current else None, harness_dir)
    key = tuple(str(p) for p in homes)
    idx = _ARCHIVE_CACHE.get(key)
    if idx is None:
        idx = SessionArchiveIndex(homes, Path(str(current)) if current else None)
        _ARCHIVE_CACHE[key] = idx
    return idx


def reset_archive_cache() -> None:
    """测试/重载用：清空进程级缓存。"""
    _ARCHIVE_CACHE.clear()
