"""
文件名: melquiades/quote.py
摘要: 原话/引文检索 —— **字符级子串扫描**，不经分词、不经排序、不经数据库。
依赖: zstandard, ./harvest/reader

【为什么单独存在这条路】（2026-11-28，案例与数字见 CHANGELOG 同日条目）

  用户/模型常常给的是**一整句原话**。这类查询在排序路（向量 + NL 全文 + 重排）
  上是结构性劣势，实测：

    整句切成 14 个 unigram/bigram ⇒ NL 全文命中 27,158 条（占库 9.2%）
    ⇒ 目标文档第 221 名，而每路只取 limit(5) 条 ⇒ **永远进不了候选池**。

  同一句话走字符级扫描：全库 255 个文件 / 1.7 GB 原文 / 命中 3 组。

  结论：这不是「排序不够好」，是**查询与通道不匹配**。引文查询的答案是 1 条，
  用排序去找它等于在 2.7 万个候选里抽签；而子串扫描根本不需要排名。

【三条设计纪律】

  ① **标点归一**：用户背下来的引文几乎从不逐字复现——
     原文「说是原神剧情，对，说是拉美革命历史，更对」，
     查询「说是原神剧情对，说是拉美革命历史更对」（两个逗号丢了）。
     做法不是把原文归一（那要重写 1.7 GB 文本），而是把**查询编译成正则**：
     相邻两字之间允许任意「非单词字符」。于是「剧情，对」与「剧情对」等价，
     而「剧情」与「剧对对对」不等价 —— 因为汉字本身是单词字符，跳不过去。

  ② **最短长度**：归一后 < MIN_QUOTE_CHARS 直接拒绝。
     两个字的子串在全库命中十几万条 —— 那不是检索，是抽样。
     拒绝要显式报错并指路，不许静默返回「0 命中」（假否定是本项目头号大忌）。

  ③ **不建索引**：直接扫 zstd 原文。成本实测足够低（见下），
     而建字符级 trigram 索引要 ×2~3 存储且要维护第二份真相。
     先证明这条路的判据站得住，再谈索引。

【性能记录（2026-11-28，同一台机器，同一批 255 个文件）】

    逐字符 Python 循环归一    全库 **104 s**   ← 第一版，错了
    re.sub 归一 + str.find     全库 **104 s**   （re.sub 只有 32 MB/s，且 4 线程不并行：
                                                 re 与 str 操作都不释放 GIL）
    **本方案：正则里带标点间隙** 45 MB / **0.015 s**（≈3000 MB/s，走的是字面前缀快扫）

  差别不在算法，在「谁在跑那个循环」。任何新的过滤条件都必须先问：
  它是 C 层一次过，还是 Python 逐元素？

【作用域】只扫**当前 live 的 domus**（cfg.sessions_path），
  不扫旧 domus 与 backups/（那是导出副本，扫了既慢又制造两份真相）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Iterable, Optional, Pattern

import zstandard as zstd

from melquiades.harvest.extract import event_full_text
from melquiades.harvest.reader import read_new_lines, session_id_from_path

logger = logging.getLogger(__name__)

# 归一后短于此长度的查询拒绝执行（见模块头 ②）
MIN_QUOTE_CHARS = 4

# 片段前后各留多少**原文**字符
SNIPPET_PAD = 60

# 并发扫文件的线程数（解压释放 GIL，能重叠；匹配不释放，但单文件已到毫秒级）
DEFAULT_WORKERS = 4

# 「垃圾字符」= 非单词字符 + 下划线：标点、空白、引号、括号、JSON 分隔符。
# ★ 用 \\W 而不是自写字符类，是为了让带变音拉丁（Rosaría）、西里尔、希腊文
#   都算「内容」而不是「间隙」—— 自写 [a-z0-9汉字] 会把 í 当成间隙，
#   于是 Rosaría 能与 Rosa+任意杂字+ria 匹配，而这类错误从来不报错。
_JUNK_ONCE = re.compile(r"[\W_]", re.UNICODE)
_JUNK_RUN = re.compile(r"[\W_]+", re.UNICODE)
_JUNK_GAP = r"[\W_]*"


# ── 归一（只用于长度校验与展示，不用于扫原文）──────────────────────


def normalize(text: str) -> str:
    """只留字母/数字/汉字，ASCII 折小写。**不做**全库归一——太慢（见模块头）。"""
    return _JUNK_RUN.sub("", text).lower()


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """归一 + 「归一位置 → 原文位置」映射（只在**命中后**取片段时才需要）。

    为什么不在扫描时用：那要对 1.7 GB 语料逐字符建映射（Python 循环，30 MB/s）。
    扫描走正则（C 层，3000 MB/s），映射只在少数命中处对**事件正文**做一次。

    ★ 保留判定必须与 normalize 逐字一致 —— 故复用 _JUNK_ONCE，
      不另写 ch.isalnum()（两者在组合符号上有差，差一次片段就整体偏。
    """
    out: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        if not _JUNK_ONCE.match(ch):
            out.append(ch.lower() if ch.isascii() else ch)
            idx.append(i)
    return "".join(out), idx


def compile_quote(query: str, min_chars: int = MIN_QUOTE_CHARS) -> Pattern[str]:
    """把查询编译成「字间允许标点」的正则。

    为什么不在原文上做归一：归一要先重写 1.7 GB 文本（32 MB/s ⇒ 一分钟），
    而把**查询**（几十字）编译成正则几乎免费，扫的时候走 C 层的字面前缀快扫。

    抛 ValueError：低于 min_chars（默认 MIN_QUOTE_CHARS；限定到单个会话时调用方可
    传 3 —— 「联邦制」这类 3 字区分词在单文件扫描下不会引爆全库）。
    """
    needle = normalize(query)
    min_chars = max(1, int(min_chars))
    if len(needle) < min_chars:
        raise ValueError(
            f"query 归一后只有 {len(needle)} 个有效字符（至少 {min_chars}）；"
            "太短会命中全库。请给一段原话，或改用 omnia_search 走语义路。"
        )
    body = _JUNK_GAP.join(re.escape(ch) for ch in needle)
    return re.compile(body, re.UNICODE)


def _snippet(raw: str, start: int, end: int) -> str:
    """按原文坐标切一段可读片段（换行压空格，标注两端截断）。"""
    lo = max(0, start - SNIPPET_PAD)
    hi = min(len(raw), max(end, start) + SNIPPET_PAD)
    frag = raw[lo:hi].replace("\r", " ").replace("\n", " ")
    frag = " ".join(frag.split())
    if lo > 0:
        frag = "…" + frag
    if hi < len(raw):
        frag = frag + "…"
    return frag


def _body_snippet(line: str, needle: str) -> str:
    """从**事件正文**取片段；解析失败/定位不到就返回空串（调用方退回原始行）。

    为什么值得多花一遍：jsonl 原始行里命中点周围是 `"}],"source":{"kind":"user"…`，
    截出来一半是结构噪声。正文是干净的 —— 只是标点没了，所以要重新定位一次。
    """
    try:
        ev = json.loads(line)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(ev, dict):
        return ""
    # ★ include_reasoning=True（DESIGN #42）：推理块在**扫描路径**里可见，
    #   否则「只出现在 reasoning 里的引文」会退化成一段未清洗的 JSON 行。
    #   注意这不改「原文」口径 —— archive_fetch 仍然只给正文。
    body = event_full_text(ev, include_reasoning=True)
    if not body:
        return ""
    pos = normalize(body).find(needle)
    if pos < 0:
        return ""
    _norm, idx_map = normalize_with_map(body)
    start = idx_map[pos] if pos < len(idx_map) else 0
    last = min(pos + len(needle), len(idx_map)) - 1
    end = idx_map[last] + 1 if last >= 0 else start
    return _snippet(body, start, end)


def _line_of(text: str, off: int) -> str:
    """off 所在整行（jsonl 一拍一行；行内不会有裸换行）。"""
    lo = text.rfind("\n", 0, off) + 1
    hi = text.find("\n", off)
    return text[lo:(hi if hi >= 0 else len(text))]


def _parse_line(line: str) -> tuple[Optional[int], str]:
    """从一行 jsonl 取 (seq, ev_type)。取不到就给 (None, "")，不抛。"""
    seq, ev_type, _root = _parse_line_meta(line)
    return seq, ev_type


def _parse_line_meta(line: str) -> tuple[Optional[int], str, str]:
    """从一行 jsonl 取 (seq, ev_type, echo_root)。

    echo_root 把同一次工具调用的多层记录（tool/call 参数、tool/ptc-dispatch 子结果、
    tool/result 汇总）归到同一个根调用 id 上，供同源回显折叠使用。拿不到就给空串。
    """
    try:
        ev = json.loads(line)
    except Exception:  # noqa: BLE001 —— 截断/半帧行是正常现象，不该炸整轮
        return None, "", ""
    if not isinstance(ev, dict):
        return None, "", ""
    s = ev.get("seq")
    typ = str(ev.get("type") or "")
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    root = ""
    if typ == "tool/call":
        root = str(data.get("callId") or "")
    elif typ in ("tool/ptc-dispatch", "tool/ptc-dispatch-start"):
        root = str(data.get("rootCallId") or "")
    elif typ == "tool/result":
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        root = str(msg.get("toolCallId") or data.get("toolCallId") or "")
    return (s if isinstance(s, int) else None), typ, root


@dataclass
class QuoteHit:
    """一条原话命中。字段刻意扁平 —— 它要直接喂给 archive_fetch / message_neighbors。"""

    path: str
    session_id: str
    seq: Optional[int]
    ev_type: str
    offset: int
    snippet: str
    # 同一事件内 debug 命中次数（一个 assistant 消息可能在 reasoning/tool-arg 里重复出现）
    occurrences: int = 1
    # 同一根工具调用的其他回显事件被折叠进来的数量（tool/call + ptc-dispatch + tool/result）
    folded: int = 0
    # 同源回显根调用 id（见 _parse_line_meta）；空串表示不是工具事件
    echo_root: str = ""


@dataclass
class QuoteScanStats:
    """一次扫描的覆盖面 —— 「0 命中」必须能与「扫了 0 个文件」区分开。"""

    files_scanned: int = 0
    files_scanned_ok: int = 0
    files_failed: int = 0
    lines_scanned: int = 0
    chars_scanned: int = 0
    took_ms: int = 0
    errors: list[str] = field(default_factory=list)


def read_all_text(path: str) -> str:
    """整文件读成 str。**不复用 read_new_lines** —— 它是给增量尾巴用的。

    实测（2026-11-28，全库 255 文件 / 1.74 GB 原文）：
      read_new_lines：**66 s**（逐帧新建 decompressobj，且每帧把剩余缓冲整块传入，
                      帧多时是 O(帧数 × 剩余字节) 的复制）
      stream_reader(read_across_frames)：**5.3 s**
    它俩的正确用途不同：增量续读要帧边界与半帧容错，所以 read_new_lines 留在那里；
    这里要的是「整份扫一遍」，用流式读整块。

    ★ 失败必须抛：静默返回空串 = 这个文件被当成「已经扫过、没有」，正是本项目最怕的假否定。
    """
    try:
        with open(path, "rb") as fh:
            dctx = zstd.ZstdDecompressor()
            with dctx.stream_reader(fh, read_across_frames=True) as reader:
                return reader.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 —— 半帧/损坏文件退回逐帧路径，仍失败才抛
        res = read_new_lines(path, 0)
        if res.error:
            raise RuntimeError(res.error)
        return b"\n".join(res.lines).decode("utf-8", "replace")


def scan_log(
    path: str,
    pattern: Pattern[str],
    needle: str = "",
    limit: int = 20,
) -> tuple[list[QuoteHit], int, int]:
    """扫**一个**会话日志。返回 (命中, 行数, 字符数)。

    needle 是**归一后**的查询串（与 pattern 同源）。给了它，片段就从**事件正文**里取
    （干净的中文/表格），而不是从 jsonl 原始行取 —— 后者会把 `"source":{"kind":…`
    这类结构噪声一起截进片段，读者还得自己做减法。
    """
    text = read_all_text(path)
    # 行数要能对账：以换行结尾的文件，行数 = 换行数；不以换行结尾则 +1
    nl = text.count("\n")
    n_lines = (nl if text.endswith("\n") else nl + 1) if text else 0

    # ★ 统一成 dsh_message.session_id 的形态（带 session- 前缀）：
    #   命中要能原样喂给 in_session / message_neighbors；而 reader 返回的是**裸 uuid**，
    #   少一个前缀就会「0 命中」，且看起来像「没这场会话」。
    raw_sid = session_id_from_path(path)
    sid = raw_sid if raw_sid.startswith("session-") else "session-" + raw_sid
    hits: list[QuoteHit] = []
    seen_lines: set[int] = set()
    line_hit: dict[int, QuoteHit] = {}
    echo_hit: dict[str, QuoteHit] = {}
    full = False
    for m in pattern.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        if line_start in seen_lines:
            # 同一事件里的第 2..N 次匹配：不新增行，只累加该事件命中次数
            prev = line_hit.get(line_start)
            if prev is not None:
                prev.occurrences += 1
            continue
        if full:
            break
        seen_lines.add(line_start)
        line = _line_of(text, m.start())
        seq, ev_type, echo_root = _parse_line_meta(line)
        # 同源回显折叠：同一次工具调用的多层事件只保留第一条（通常是 tool/call 或首条结果）
        if echo_root and echo_root in echo_hit:
            echo_hit[echo_root].folded += 1
            continue
        snippet = _body_snippet(line, needle) if needle else ""
        if not snippet:
            snippet = _snippet(text, m.start(), m.end())
        h = QuoteHit(
            path=path,
            session_id=sid,
            seq=seq,
            ev_type=ev_type,
            offset=m.start(),
            snippet=snippet,
            echo_root=echo_root,
        )
        if echo_root:
            echo_hit[echo_root] = h
        line_hit[line_start] = h
        hits.append(h)
        if len(hits) >= limit:
            full = True
    return hits, n_lines, len(text)


def scan_logs(
    paths: Iterable[str],
    query: str,
    *,
    limit: int = 20,
    per_source: int = 0,
    workers: int = DEFAULT_WORKERS,
    max_files: int = 0,
    min_chars: int = MIN_QUOTE_CHARS,
) -> tuple[list[QuoteHit], QuoteScanStats]:
    """扫多个会话日志（线程池；每个文件内部顺序扫、命中满额即停）。

    统计里的 files_scanned / lines_scanned / chars_scanned 是用来**证明覆盖面**的 ——
    没扫过的地方不许说「没有」。

    per_source：**每个文件（= 每场会话）最多收几条**。
      ★ 这不是显示层的截断，是**收集层**的限流。区别很要紧：当前这场会话因为
        「你刚把引文写进工具调用」而命中暴涨，一上来就能把 limit 吃满，
        别的场连被扫到的机会都没有（实测 12 条全来自当前的自己）。
        显示层再限流也救不回没扫的部分。

    抛 ValueError：query 归一后太短（见 compile_quote）。
    """
    pattern = compile_quote(query, min_chars=min_chars)
    needle = normalize(query)
    stats = QuoteScanStats()
    t0 = time.monotonic()
    plist = list(paths)
    if max_files and max_files > 0:
        plist = plist[:max_files]
    stats.files_scanned = len(plist)
    if not plist:
        stats.took_ms = int((time.monotonic() - t0) * 1000)
        return [], stats

    hits: list[QuoteHit] = []
    # ★ 分批提交：命中够了就别把剩下几百个文件也扫完（全量一次提交，
    #   with 退出时会 wait 全部完成，早停等于没停）。
    batch_size = max(1, min(workers * 4, len(plist)))
    done = False
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(plist)))) as pool:
        for i in range(0, len(plist), batch_size):
            batch = plist[i:i + batch_size]
            futures = [
                (pool.submit(scan_log, p, pattern, needle,
                             min(limit, per_source) if per_source > 0 else limit), p)
                for p in batch
            ]
            for fut, p in futures:
                try:
                    got, n_lines, n_chars = fut.result()
                except Exception as exc:  # noqa: BLE001 —— 单文件失败不毁整轮，但必须记
                    stats.files_failed += 1
                    stats.errors.append(
                        f"{os.path.basename(os.path.dirname(p))}: {exc}")
                    continue
                stats.files_scanned_ok += 1
                stats.lines_scanned += n_lines
                stats.chars_scanned += n_chars
                hits.extend(got)
                if len(hits) >= limit:
                    done = True
                    break
            if done:
                break
    stats.took_ms = int((time.monotonic() - t0) * 1000)
    return hits[:limit], stats


def group_by_session(
    hits: list[QuoteHit],
    per_session: int = 3,
) -> list[tuple[str, list[QuoteHit]]]:
    """按会话归并命中，每场最多保留 per_session 条（保持首次出现顺序）。

    ★ 为什么必须限每场条数：调试时**当前这场**会因为「你刚把引文写进工具调用」
      而命中暴涨。实测一次 20 条上限里 20 条全来自当前的自己 —— 名额被吃光，
      真正要找的历史会话连展示的机会都没有。限流之后每场都有位置，
      而「哪场是你自己」一眼可见（场 id 与 system prompt 里的一致）。
    """
    order: list[str] = []
    bucket: dict[str, list[QuoteHit]] = {}
    for h in hits:
        if h.session_id not in bucket:
            bucket[h.session_id] = []
            order.append(h.session_id)
        if len(bucket[h.session_id]) < per_session:
            bucket[h.session_id].append(h)
    return [(sid, bucket[sid]) for sid in order]
