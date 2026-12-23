"""
文件名: melquiades/omnibus.py
摘要: 跨源统一检索 —— 一次查询同时搜「草稿纸 / 会话正文 / 压缩摘要」，
      每个源按其实际能力走 向量 + FULLTEXT + LIKE 三路，归一化后融合排序。

为什么需要它（2026-10-25 用户提出）：
  写长篇小说/设定集的工作区里，「找一句以前写过的东西」天然跨三处：
    · 草稿纸（draftpad）      —— 人写的结论与钦定口径
    · 会话正文（dsh_message） —— 当时怎么讨论出来的，含工具输出
    · 压缩摘要（dsh_compaction）—— 被压掉的上文
  现有的 draftpad_find / archive_find 各自只搜一个源，得手动跑三遍再人工合并。
  omnia_search 把它们合成一次调用，但**不替代**它们——精细模式（vector /
  fulltext / clue / keyword / condition / rerank / expand）仍然在那两个工具里。

能力矩阵（决定了三路覆盖到哪）：
  | 源            | 向量 | FULLTEXT | LIKE |
  |---------------|------|----------|------|
  | draftpad      | ✅   | ✅ bigram | ✅   |
  | dsh_message   | ❌   | ✅ bigram | ✅   |
  | dsh_compaction| ✅   | ✅ bigram | ✅   |
  dsh_message 没有 embedding 列：给它补向量是 14 万行的大工程，暂不做。
  ⇒ 语义（模糊）召回由草稿纸与压缩摘要承担；会话正文靠精确路（bigram 分词
    已支持单字/任意子串）与 LIKE 兜底。工具描述里必须如实说明这一点。

依赖: melquiades.retrieval(Retriever.embed)、melquiades.tokenizer(build_cjk_boolean/escape_like)、
      melquiades.db(MariaDB 封装)
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Optional

from melquiades.rerank import Reranker
from melquiades.session_meta import SessionMetaIndex, UNKNOWN_WORKSPACE
from melquiades.session_policy import (
    build_source_policy_sql,
    explicit_target_note,
    get_archive_index,
    resolve_archived_mode,
    subagent_keys,
)
from melquiades.tokenizer import (build_cjk_boolean, build_cjk_query_v2,
                                  escape_like, has_cjk)

logger = logging.getLogger(__name__)


def _policy_for(source: str, policy_ctx: Any, alias: str) -> tuple[str, tuple]:
    """按 source/alias 生成归档 + subagent 过滤片段；无策略上下文时为空。"""
    if not policy_ctx:
        return "", ()
    mode, archive_index, subagent = policy_ctx
    return build_source_policy_sql(source, mode, alias, archive_index, subagent)

# ── 各源的形状与能力 ────────────────────────────────────────────────
# select: 需要带回的列；vec=是否可用向量路；text=原文列；tok=分词列
SOURCE_SPECS: dict[str, dict[str, Any]] = {
    "draftpad": {
        "label": "草稿纸",
        "table": "draftpad",
        "id_col": "id",
        "text_col": "content",
        "tok_col": "content_tokenized",
        "vec": True,
        "select": "id, session_id, note_key, content, tags, created_at",
        "where": "deleted_at IS NULL",
    },
    "messages": {
        "label": "会话正文",
        "table": "dsh_message",
        "id_col": "guid",
        "text_col": "body",
        "tok_col": "body_tokenized",
        # ★ 2026-11-07 打开：重建后 dsh_message 有了 VECTOR 索引 + 40,698 行真向量。
        #   实测（12 条金标查询，目标会话进前 20）：**关 4/12 → 开 11/12**，
        #   平均耗时 857ms → 839ms（基本不变）。
        #   这是「打捞不出来」的最后一环：查询侧改完、索引建好，但路没开等于白建。
        "vec": True,
        # ★ seq 是 in_context 判定的依据（DESIGN #32）：遮蔽集只记 seq。
        "select": "guid, session_id, seq, ev_type, kind, role, ev_time, body",
        "where": "body IS NOT NULL",
    },
    "compactions": {
        "label": "压缩摘要",
        "table": "dsh_compaction",
        "id_col": "id",
        "text_col": "summary",
        "tok_col": "content_tokenized",
        "vec": True,
        "select": "id, dsh_session, compaction_id, turn_no, occurred_at, summary, shadowed_count",
        "where": "1=1",
    },
}

DEFAULT_SOURCES = ("draftpad", "messages", "compactions")
DEFAULT_MODES = ("vector", "fulltext", "phrase", "like")

# 融合权重：向量偏"像"，FULLTEXT 偏"准"，LIKE 是字面兜底。
# 同一条被多路命中时额外加成（每多一路 +0.08），避免只靠单路的条目压倒多路共识。
# 短语路权重 0.90 —— 比向量路高一倍，因为它是**精确子串**证据（planet 级强信号）。
# 实测（25 个「词里含停词字」的词，precision@20，本库 194k 行）：
#   phrase=0.30 -> 84.0%  0.55 -> 91.6%  0.70 -> 93.0%  0.90 -> **96.6%**
#   不给短语路（vector+fulltext 两路）：36.2%（语义近邻把精确命中挤下去）
# 为什么可以这么高：短语只在 token 数 ≤ PHRASE_MAX_TOKENS 时才挂，命中的是**连续串**，
#   误命中靠 BM25 的 idf 与重排兜底；而这一类查询（生造词/标识符）要的就是精确。
WEIGHTS = {"vector": 0.45, "fulltext": 0.40, "phrase": 0.90, "like": 0.15}
MULTI_ROUTE_BONUS = 0.08


# LIKE 路的固定低分：它没有排序信号（见 _like 的 docstring），只作补充集。
# 0.05 远低于任一真实路的归一化分（0~1），保证它不会挤掉 BM25/向量命中。
LIKE_SUPPLEMENT_SCORE = 0.05

# 同工作区加权系数（DESIGN.md #15）。
# 为什么是「乘 1.25」而不是「加固定分」：分数是归一化到 0~1 的，乘性加权不改变
# 分数分布形状，也不会因为某条原本分低就永远追不上；加性会。
WORKSPACE_BOOST = 1.25

# 上下文窗口口径（DESIGN #32，2026-11-10）。
# 为什么要有它：检索库把**当前上下文窗口里的内容**也建了索引 ⇒ 你正在讨论 X，
#   就不断把 X 写进库（收割 60s 一轮）⇒ 每路 top-limit 被自己占满 ⇒ 历史被挤出池。
# 实测那次：查「维护标记」，前 4 名全是 60 秒前自己写下的推理。
# 判定：命中属于**当前会话**、且其 seq 不在该会话任何压缩档案的遮蔽集里 ⇒ 仍在窗口内。
# 模式：off（不判）| mark（只标注）| demote（后置，默认）| exclude（排除，带回退护栏）
IN_CONTEXT_MODES = ("off", "mark", "demote", "exclude")

# 递补（#17）：去重后不足 limit 时，把每路取数放大这么多倍重跑一次。
# 为什么是乘性放大而不是逐个补：加深取数是**一次 SQL**，逐个补是 N 次。
DEEPEN_FACTOR = 4
MAX_PER_ROUTE = 200

# 短语路（档 1）的 token 上限：超过它就不挂这条路线。
# 理由：短语要求**逐 token 相邻**，整句问句基本恒为 0 命中，白付一次索引查询；
#   而真正的子串需求（生造词 / 标识符 / 路径片段）token 数总是很少。
PHRASE_MAX_TOKENS = 3

# 限定到一场会话时，每路取数的下限（见 search() 里的注释）。
# 实测依据：整句查询在目标场内的排名是第 7~8 名 —— limit=5 时永远取不到。
IN_SESSION_FETCH_FLOOR = 20


@dataclass
class OmnibusHit:
    source: str
    record_id: str
    score: float = 0.0
    matched_by: list[str] = field(default_factory=list)
    snippet: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    # 跨编码器分数（只有进过重排池的才有；None = 没排）
    rerank_score: Optional[float] = None
    # 是否仍在**当前上下文窗口**里（DESIGN #32）：只有 messages 源、
    # 且调用方给了 session 时才可能为 True。
    in_context: bool = False


def _clip(text: str, query: str, width: int = 240) -> str:
    """取命中附近的片段：能定位 query 就居中，否则取开头。"""
    if not text:
        return ""
    flat = " ".join(text.split())
    if not query:
        return flat[:width]
    idx = flat.lower().find(query.lower())
    if idx < 0:
        return flat[:width] + ("…" if len(flat) > width else "")
    lo = max(0, idx - width // 3)
    hi = min(len(flat), lo + width)
    return ("…" if lo > 0 else "") + flat[lo:hi] + ("…" if hi < len(flat) else "")


def _row_meta(source: str, row: dict[str, Any], meta_index=None) -> dict[str, Any]:
    if source == "draftpad":
        # 草稿纸也有 session_id（v2 起降级为 bucket），同样解析工作区/标题：
        # 「这条笔记是哪场对话里写的」是找回上下文的关键线索。
        sid = row.get("session_id") or ""
        title = ws_title = ws_path = ""
        if meta_index is not None and sid:
            try:
                m = meta_index.get(sid)
                title, ws_title, ws_path = m.title, m.workspace_title, m.workspace_path
            except Exception:  # noqa: BLE001
                pass
        return {
            "note_key": row.get("note_key") or "",
            "created_at": str(row.get("created_at") or ""),
            "tags": row.get("tags") or "",
            "session_id": sid,
            "session_title": title,
            "workspace_title": ws_title or (UNKNOWN_WORKSPACE if sid else ""),
            "workspace_path": ws_path,
        }
    if source == "messages":
        sid = row.get("session_id") or ""
        # ★ 把「session-xxxx」变成人能认的东西（DESIGN.md #24/#25）：
        #   工作区 + 会话标题。取不到就如实标「未分类工作区」，**绝不猜**。
        title = ""
        ws_title = ""
        ws_path = ""
        if meta_index is not None and sid:
            try:
                m = meta_index.get(sid)
                title, ws_title, ws_path = m.title, m.workspace_title, m.workspace_path
            except Exception:  # noqa: BLE001 —— 元信息失败不能拖垮检索
                pass
        return {
            "session_id": sid,
            "seq": row.get("seq"),
            "ev_type": row.get("ev_type") or "",
            "kind": row.get("kind") or "",
            "role": row.get("role") or "",
            "ev_time": str(row.get("ev_time") or ""),
            "session_title": title,
            "workspace_title": ws_title or (UNKNOWN_WORKSPACE if sid else ""),
            "workspace_path": ws_path,
        }
    return {
        "dsh_session": row.get("dsh_session") or "",
        "compaction_id": row.get("compaction_id") or "",
        "turn_no": row.get("turn_no"),
        "occurred_at": str(row.get("occurred_at") or ""),
        "shadowed_count": row.get("shadowed_count"),
    }


def session_staleness_note(db, session_id: str, *,
                          max_age_min: int = 90) -> str:
    """给「my_session 传的其实是别人」这个误用一条**可见**的提示（空串 = 不提示）。

    为什么需要它：参数名改成 my_session 之后，误用会大幅减少但不会消失
    （模型读名字是宽松的）。而误用的后果是**静默的**——别人的内容被标成
    「你已经有了」并后置到末位。2026-11-28 那次翻车正是如此。

    判据（保守，宁可漏报不可误报）：该会话最后一条消息早于 max_age_min 分钟 ⇒
    它不可能是「你此刻的上下文窗口」。库不可用/查不到 ⇒ 返回空串（不猜）。
    """
    sid = (session_id or "").strip()
    if not sid or db is None:
        return ""
    if not sid.startswith("session-"):
        sid = "session-" + sid
    try:
        # 同上：允许前缀（库里是 44 字符带 session- 前缀）
        if len(sid) < 44:
            row = db.query_one(
                "SELECT MAX(ev_time) AS t FROM dsh_message WHERE session_id LIKE ?",
                (sid + "%",))
        else:
            row = db.query_one(
                "SELECT MAX(ev_time) AS t FROM dsh_message WHERE session_id=?",
                (sid,))
    except Exception:  # noqa: BLE001 —— 判断不出就别说，绝不猜
        return ""
    if not row or not row.get("t"):
        return ""
    last = row.get("t")
    if isinstance(last, str):
        try:
            last = datetime.fromisoformat(last)
        except ValueError:
            return ""
    if not isinstance(last, datetime):
        return ""
    age_min = (datetime.now() - last).total_seconds() / 60.0
    if age_min <= max_age_min:
        return ""
    hours = age_min / 60.0
    return (f"⚠ my_session={sid[:24]}… 的最后一条消息在 {hours:.1f} 小时前 —— "
            "它多半**不是**你此刻的会话。若你要找的正是这一场，请改传 "
            "in_session=「…」（my_session 只回答「我是谁」）。"
            "本次的「窗口内后置」可能标错了对象。")


class OmnibusSearcher:
    """跨源三路检索器。持有 Retriever（复用其 embed 与 DB 连接）。"""

    def __init__(self, retriever) -> None:
        self._r = retriever
        # 垂直分表的表名覆盖（DESIGN.md「下一版架构」）：空串 = 与主表同表。
        # 用**实例级副本**而不是改模块级字典 —— 改全局会让测试与多实例互相污染。
        self._specs = {k: dict(v) for k, v in SOURCE_SPECS.items()}
        sc = getattr(getattr(retriever, "_cfg", None), "search", None)
        if sc is not None:
            fts_t = str(getattr(sc, "messages_fts_table", "") or "")
            vec_t = str(getattr(sc, "messages_vec_table", "") or "")
            if fts_t:
                self._specs["messages"]["fts_table"] = fts_t
            if vec_t:
                self._specs["messages"]["vec_table"] = vec_t
                self._specs["messages"]["vec"] = True   # 侧表模式下会话正文有向量路

        # 跨编码器精排（DESIGN #31 档 3）。构造失败不能拖垮检索 —— 精排是加分项。
        self._rr = None
        try:
            self._rr = Reranker(sc) if sc is not None else None
        except Exception:  # noqa: BLE001
            self._rr = None

        # 会话元信息（工作区 / 标题）。构造时只**发现** home，真正加载在首次使用，
        # 且失败一律降级为空 —— 元信息挂了不能拖垮检索。
        cfg = getattr(retriever, "_cfg", None)
        try:
            self._meta = SessionMetaIndex.from_dsh_home(
                getattr(cfg, "dsh_home", None),
                getattr(getattr(cfg, "dsh", None), "harness_dir", None),
            )
        except Exception:  # noqa: BLE001
            self._meta = None

    # ── 单源单路 ───────────────────────────────────────────────

    # ── 取数口径：事件白名单 + inbox 档位（DESIGN.md #8/#9/#10）──────────

    # ── 上下文窗口（DESIGN #32）──────────────────────────────────

    def _shadowed_seqs(self, session_id: str) -> set[int]:
        """该会话所有压缩档案的遮蔽 seq 并集；无档案 ⇒ 空集（整场都是活窗口）。

        ★ 必须按会话取：seq 只在会话内唯一（跨会话会撞号，实测两次）。
        ★ 不缓存：压缩发生时遮蔽集在增长，缓存会让判定悄悄过期。
        """
        sid = (session_id or "").strip()
        if sid.startswith("session-"):
            sid = sid[len("session-"):]
        if not sid:
            return set()
        try:
            # ★ 支持前缀（人习惯只报 8 位）：库里 dsh_session 是 36 字符裸 uuid。
            #   精确匹配会把前缀查询变成「空遮蔽集」=「整场都没压过」，
            #   于是那条会话的命中被全部标成 in_context 并后置 —— 静默、且方向相反。
            if len(sid) < 36:
                rows = self._r._db.query(
                    "SELECT shadowed_seqs FROM dsh_compaction WHERE dsh_session LIKE ?",
                    (sid + "%",), readonly=True)
            else:
                rows = self._r._db.query(
                    "SELECT shadowed_seqs FROM dsh_compaction WHERE dsh_session=?",
                    (sid,), readonly=True)
        except Exception as exc:  # noqa: BLE001 —— 判定失败不能拖垮检索
            logger.warning("in_context: 取遮蔽集失败（%s）⇒ 本次不判窗口", exc)
            return set()
        out: set[int] = set()
        for r in rows:
            try:
                out.update(int(x) for x in json.loads(r.get("shadowed_seqs") or "[]"))
            except Exception:  # noqa: BLE001
                continue
        return out

    def _mark_in_context(self, merged: dict, session_id: str) -> tuple[int, int]:
        """给命中打 in_context；返回 (窗口内条数, 遮蔽集大小)。"""
        target = (session_id or "").strip()
        if not target.startswith("session-"):
            target = "session-" + target
        shadow = self._shadowed_seqs(session_id)
        n_ic = 0
        for h in merged.values():
            if h.source != "messages":
                continue
            meta = h.meta or {}
            if (meta.get("session_id") or "") != target:
                continue
            seq = meta.get("seq")
            if seq is None:
                continue
            try:
                h.in_context = int(seq) not in shadow
            except (TypeError, ValueError):
                continue
            if h.in_context:
                n_ic += 1
        return n_ic, len(shadow)

    def _cfg_search(self):
        cfg = getattr(self._r, "_cfg", None)
        return getattr(cfg, "search", None)

    def _stopwords(self) -> tuple:
        sc = self._cfg_search()
        return tuple(getattr(sc, "stopwords", ()) or ())

    @staticmethod
    def _norm_session_id(raw: str) -> str:
        """把会话 id 归一到库里的形态（dsh_message.session_id 存 "session-<uuid>"）。

        为什么必须归一：库里 char(44) = "session-" + 36；而人/环境变量/目录名
        这三种来源给的是三种写法。少一个前缀 ⇒ 0 命中，且**看起来像「没这个会话」**。
        """
        sid = (raw or "").strip()
        if not sid:
            return ""
        return sid if sid.startswith("session-") else "session-" + sid

    def _session_extra(self, source: str, in_session: str) -> tuple[str, tuple]:
        """in_session ⇒ (SQL 片段, 参数)。messages 与 compactions 有「会话」维度。

        ★ 必须在 SQL 里生效，不能掺进 _hydrate：侧表取数先 LIMIT 后过滤，
          一旦把限定放到回表阶段，「前 5 条全不是这一场的」就等于白给
          （实测目标在目标场内排第 7~8）。

        ★ 两个源的列名与格式**都不一样**，别指望一个条件通用：
          messages.session_id  = "session-<uuid>"（44 字符，带前缀）
          dsh_compaction.dsh_session = "<uuid>"（36 字符，裸的）
          2026-11-28 实测：只限 messages 时，压缩摘要照样把别的会话顶上 top-5。

        ★ draftpad **不限定**：草稿纸是跨会话的知识账本，
          按会话过滤会把「你早就写过的那条」筛掉 —— 那是反需求。
        """
        raw = (in_session or "").strip()
        if not raw:
            return "", ()
        sid = self._norm_session_id(raw)          # session-<uuid>
        # ★ 允许**前缀**：人（和模型）报会话习惯只给 8 位（"9ec27135"），
        #   而库里是 44 / 36 字符。精确匹配会把前缀查询变成「0 命中」，
        #   看起来像「没这场会话」—— 本项目的头号大忌（假否定）。
        if source == "messages":
            if len(sid) < 44:
                return "session_id LIKE ?", (sid + "%",)
            return "session_id = ?", (sid,)
        if source == "compactions":
            bare = sid[len("session-"):] if sid.startswith("session-") else sid
            if len(bare) < 36:
                return "dsh_session LIKE ?", (bare + "%",)
            return "dsh_session = ?", (bare,)
        return "", ()

    def _source_extra(self, source: str, in_session: str = "") -> tuple[str, tuple]:
        """返回该源的附加 WHERE 片段与参数（事件白名单 + 会话限定）。

        ★ 白名单而非黑名单：DSH 升级可能新增控制面事件，黑名单会让新类型**默认自己漏进来**
          （症状沉默、延迟发作）。升级适配：与 known-event-types.ts 做差集。
        """
        sess_sql, sess_params = self._session_extra(source, in_session)
        if source != "messages":
            return (sess_sql or "1=1"), sess_params
        sc = self._cfg_search()
        evs = list(getattr(sc, "messages_ev_types", ()) or ())
        inbox = str(getattr(sc, "inbox", "off") or "off")
        if inbox == "only":
            evs = ["agent/inbox/spliced"]
        elif inbox == "both":
            evs = evs + ["agent/inbox/spliced"]
        if not evs:
            return (sess_sql or "1=1"), sess_params
        placeholders = ", ".join(["?"] * len(evs))
        ev_sql = "ev_type IN (" + placeholders + ")"
        ev_params = tuple(evs)
        if sess_sql:
            return "(" + ev_sql + ") AND (" + sess_sql + ")", ev_params + sess_params
        return ev_sql, ev_params

    def _hydrate(self, source: str, pairs: list, query: str) -> list[OmnibusHit]:
        """侧表模式：拿到 (id, score) 后回主表补 meta / snippet。

        ★ 白名单过滤必须在这里再做一次：侧表只存 guid + 那一列，没有 ev_type，
          所以「哪些事件算会话正文」只能在回主表时判。
          被过滤掉的不算孤儿，是**正常过滤**；主表真没有的才是孤儿（要告警）。
        """
        spec = self._specs[source]
        if not pairs:
            return []
        ids = [str(p_[0]) for p_ in pairs]
        ph = ", ".join(["?"] * len(ids))
        extra_sql, extra_params = self._source_extra(source)
        sql = ("SELECT " + spec["select"] + " FROM " + spec["table"] +
               " WHERE " + spec["id_col"] + " IN (" + ph + ") AND (" + extra_sql + ")")
        rows = self._r._db.query(sql, tuple(ids) + extra_params, readonly=True)
        by_id = {str(r.get(spec["id_col"])): r for r in rows}
        out = []
        missing = 0
        for rid, score, mode in pairs:
            row = by_id.get(str(rid))
            if row is None:
                missing += 1
                continue
            h = OmnibusHit(source=source, record_id=str(rid), score=score,
                           matched_by=[mode], meta=_row_meta(source, row, self._meta))
            h.snippet = _clip(str(row.get(spec["text_col"]) or ""), query)
            out.append(h)
        if missing:
            logger.debug("omnibus %s: 侧表命中 %d 条在主表不可见（白名单/已删）",
                         source, missing)
        return out


    def _vec(self, source: str, emb: list[float], limit: int,
             in_session: str = "", policy_ctx: Any = None) -> list[OmnibusHit]:
        # **⚠️ 这是近似检索（ANN），结果不保证精确**
        #
        # MariaDB 的 `VECTOR KEY` 是 HNSW —— 近似最近邻，recall 可以低于 100%，
        # 而且它不会告诉你漏了什么。2026-10-25 在 memoria 的 documents_book_chunk
        # （62.5 万点）上用自查询实测：
        #
        #     自查询 top-1 命中自己： 12/13 = 92%
        #     自己在 top-10 里：      13/13 = 100%
        #     （mhnsw_ef_search=20；调到 400 无任何变化，该参数在 12.3.2 上未见效）
        #
        # 排除过程：IGNORE INDEX 暴力扫描 → 精确正确；Python 手算余弦 → 0.000000；
        # EXPLAIN → 确实走 idx_vec_chunk。所以数据与距离函数都对，是索引给了近似答案。
        #
        # 两条纪律：
        #   1. 可以用它做语义召回（top-k 足够，实测 top-10 100%）——本函数正是此用途；
        #   2. 绝不要用它做精确查找（自查询/判重/找重复/验证是否已入库），那会撞上那 8%。
        #      精确查找走 FULLTEXT 或 LIKE。
        #
        # 表越小 recall 越高（图小、连通性好），但不要假设小表就是 100%。
        # 另注：VEC_DISTANCE（不带 _COSINE）会报 index is not found；建索引时
        # DISTANCE=cosine 必须显式写，否则静默降级为 mhnsw_default_distance（euclidean）。

        spec = self._specs[source]
        if not spec["vec"]:
            return []

        # ★ 侧表模式（DESIGN.md「下一版架构」）：向量列搬到窄表，
        #   主表不再背 VECTOR 索引 —— 这样主表上的 DDL 恢复 INPLACE/INSTANT。
        #   侧表只存 embedded=1 的行，天然避开「17 万条零向量污染 HNSW」。
        vec_table = spec.get("vec_table")
        sess_sql, sess_params = self._session_extra(source, in_session)
        if vec_table:
            qv = json.dumps(emb)
            pol_sql, pol_params = _policy_for(source, policy_ctx, "m")
            # ★ 侧表里没有 session_id ⇒ 有会话限定时必须 JOIN 主表。
            #   2026-11-28 实测：漏了这一支，`in_session` 在向量路上**完全不生效**
            #   （top-5 全是别的会话），而其余路都对 —— 结果看起来「有点相关」，
            #   比整路空手更难发现。
            if sess_sql or pol_sql:
                cond_parts: list[str] = []
                cond_params: list[Any] = []
                if sess_sql:
                    cond_parts.append("(m." + sess_sql + ")")
                    cond_params.extend(sess_params)
                if pol_sql:
                    cond_parts.append("(" + pol_sql + ")")
                    cond_params.extend(pol_params)
                sql = ("SELECT v.guid, VEC_DISTANCE_COSINE(v.v, VEC_FromText(?)) AS _dist "
                       "FROM " + vec_table + " v "
                       "JOIN " + spec["table"] + " m ON m.guid = v.guid "
                       "WHERE " + " AND ".join(cond_parts) + " "
                       "ORDER BY VEC_DISTANCE_COSINE(v.v, VEC_FromText(?)) ASC LIMIT ?")
                rows = self._r._db.query(sql, (qv,) + tuple(cond_params) + (qv, limit),
                                          readonly=True)
            else:
                sql = ("SELECT guid, VEC_DISTANCE_COSINE(v, VEC_FromText(?)) AS _dist "
                       "FROM " + vec_table + " "
                       "ORDER BY VEC_DISTANCE_COSINE(v, VEC_FromText(?)) ASC LIMIT ?")
                rows = self._r._db.query(sql, (qv, qv, limit), readonly=True)
            pairs = [(str(r["guid"]), 1.0 / (1.0 + float(r.get("_dist") or 0.0)), "vector")
                     for r in rows]
            return self._hydrate(source, pairs, "")
        # ★ in_session 必须进 SQL（不能事后过滤）：向量路本来就只给 top-k，
        #   事后过一遍等于「k 条里碰巧有这一场的才算」，而 k 通常取 5。
        pol_sql, pol_params = _policy_for(source, policy_ctx, spec["table"])
        cond_sql = ""
        cond_params: list[Any] = []
        if sess_sql:
            cond_sql += " AND (" + sess_sql + ")"
            cond_params.extend(sess_params)
        if pol_sql:
            cond_sql += " AND (" + pol_sql + ")"
            cond_params.extend(pol_params)
        sql = (
            f"SELECT {spec['select']}, VEC_DISTANCE_COSINE(embedding, q.qv) AS _dist "
            f"FROM {spec['table']}, (SELECT VEC_FromText(?) AS qv) q "
            f"WHERE embedded = 1 AND ({spec['where']}){cond_sql} "
            f"ORDER BY _dist ASC LIMIT ?"
        )
        # ★ 不吞异常：让 search() 记进 degraded_routes（DESIGN.md #16）。
        #   吞掉的表现是「0 命中 + ok:true」—— 比崩溃恶劣得多。
        rows = self._r._db.query(sql, (json.dumps(emb),) + tuple(cond_params) + (limit,),
                                 readonly=True)
        out = []
        for row in rows:
            dist = float(row.get("_dist") or 0.0)
            h = OmnibusHit(
                source=source,
                record_id=str(row.get(spec["id_col"])),
                score=1.0 / (1.0 + dist),
                matched_by=["vector"],
                meta=_row_meta(source, row, self._meta),
            )
            h.snippet = _clip(str(row.get(spec["text_col"]) or ""), "")
            out.append(h)
        return out

    def _fulltext(self, source: str, query: str, limit: int,
                  diag: Optional[dict] = None,
                  in_session: str = "", policy_ctx: Any = None) -> list[OmnibusHit]:
        """全文路。

        ★ 2026-11-07：**messages 源改走 NATURAL LANGUAGE MODE**（DESIGN.md #11 修订）。
          12 条查询实测：目标会话进前 50 从 3/8 → **12/12**，中位排名 4.5，61 ms。
          机制：NL 模式由引擎按 BM25 排序（InnoDB 全文仿 Sphinx），OR 语义不设硬 AND；
          我们只负责**切块 + 丢 unigram**，不再替引擎拼布尔式。
          ⚠️ **禁止与 AND 路做任何融合**（含 RRF）：实测等权/RRF/加成三种都把中位排名
             从 4.5 拉到 7~8 —— AND 路的行基本是 NL 路的子集，给子集加固定分等于降级。
          ⚠️ draftpad / compactions 的 tokenized 是**另一套口径**，保持 BOOLEAN 不动。
        """
        spec = self._specs[source]
        extra_sql, extra_params = self._source_extra(source)
        sess_sql, sess_params = self._session_extra(source, in_session)
        raw_expr = ""
        if source == "messages":
            expr = build_cjk_query_v2(query, self._stopwords())
            # ★ 未剪表达式（A4）：不套停词 —— 剪枝只许削弱精度，绝不许影响「能不能捞到」
            raw_expr = build_cjk_query_v2(query, ())
            mode = "NATURAL LANGUAGE MODE"
            if diag is not None:
                kept = expr.split()
                pruned = [t for t in raw_expr.split() if t not in set(kept)]
                diag.update({"query_expr": expr, "kept": kept, "pruned": pruned,
                             "retried_unpruned": False})
                # A3：剪枝率异常要喊出来 —— 这次误伤的全部损失原本都是静默的
                if pruned and len(pruned) >= len(kept):
                    logger.warning(
                        "stopword pruning removed %d of %d query terms: kept=%r pruned=%r",
                        len(pruned), len(pruned) + len(kept), kept, pruned[:8])
        else:
            expr = build_cjk_boolean(query) if has_cjk(query) else " ".join(
                f"+{w}" for w in query.split() if w
            )
            mode = "BOOLEAN MODE"
        if not expr:
            return []

        # ★ 侧表模式：tokenized 与 FULLTEXT 索引在窄表上，MATCH 在那边做，
        #   再回主表补 meta/snippet。白名单过滤在 _hydrate 里做。
        fts_table = spec.get("fts_table")
        pol_side, pol_side_params = _policy_for(source, policy_ctx, "m")
        pol_main, pol_main_params = _policy_for(source, policy_ctx, spec["table"])

        def _rows(ex: str) -> list[dict[str, Any]]:
            if fts_table:
                col = spec["tok_col"]
                # ★ 有会话限定时必须 JOIN 主表：侧表里没有 session_id，
                #   而「先取 top-k 再过滤」等于把限定变成掷骰子（实测目标在
                #   目标场内排第 7~8 名，k=5 时永远取不到）。
                if sess_sql or pol_side:
                    cond_parts: list[str] = []
                    cond_params: list[Any] = []
                    if sess_sql:
                        cond_parts.append("(m." + sess_sql + ")")
                        cond_params.extend(sess_params)
                    if pol_side:
                        cond_parts.append("(" + pol_side + ")")
                        cond_params.extend(pol_side_params)
                    sql = ("SELECT f.guid, MATCH(f." + col + ") AGAINST(? IN " + mode + ")"
                           " AS _s FROM " + fts_table + " f "
                           "JOIN " + spec["table"] + " m ON m.guid = f.guid "
                           "WHERE MATCH(f." + col + ") AGAINST(? IN " + mode + ") "
                           "AND " + " AND ".join(cond_parts) + " "
                           "ORDER BY _s DESC LIMIT ?")
                    return self._r._db.query(
                        sql, (ex, ex) + tuple(cond_params) + (limit,), readonly=True)
                sql = ("SELECT guid, MATCH(" + col + ") AGAINST(? IN " + mode + ") AS _s "
                       "FROM " + fts_table + " "
                       "WHERE MATCH(" + col + ") AGAINST(? IN " + mode + ") "
                       "ORDER BY _s DESC LIMIT ?")
                return self._r._db.query(sql, (ex, ex, limit), readonly=True)
            where_parts = [
                f"MATCH({spec['tok_col']}) AGAINST(? IN {mode})",
                f"({spec['where']})",
                f"({extra_sql})",
            ]
            where_params: list[Any] = [ex, ex] + list(extra_params)
            if sess_sql:
                where_parts.append(f"({sess_sql})")
                where_params.extend(sess_params)
            if pol_main:
                where_parts.append(f"({pol_main})")
                where_params.extend(pol_main_params)
            sql = (
                f"SELECT {spec['select']}, MATCH({spec['tok_col']}) AGAINST(? IN {mode}) AS _s "
                f"FROM {spec['table']} "
                f"WHERE " + " AND ".join(where_parts) + " ORDER BY _s DESC LIMIT ?"
            )
            # ★ 不吞异常：让 search() 记进 degraded_routes（DESIGN.md #16）
            return self._r._db.query(sql, tuple(where_params) + (limit,), readonly=True)

        rows = _rows(expr)
        # ★ A4：剪枝后 0 命中 ⇒ 用未剪表达式再打一次（NL 是秒级，LIKE 是秒~十几秒）
        if not rows and raw_expr and raw_expr != expr:
            rows = _rows(raw_expr)
            expr = raw_expr
            if diag is not None:
                diag["retried_unpruned"] = True
            logger.info("fulltext 0 hits after pruning; retried unpruned (%s)", source)
        if not rows:
            return []
        top = max(float(r.get("_s") or 0.0) for r in rows) or 1.0
        if fts_table:
            pairs = [(str(r["guid"]), float(r.get("_s") or 0.0) / top, "fulltext")
                     for r in rows]
            return self._hydrate(source, pairs, query)
        out = []
        for row in rows:
            h = OmnibusHit(
                source=source,
                record_id=str(row.get(spec["id_col"])),
                score=float(row.get("_s") or 0.0) / top,
                matched_by=["fulltext"],
                meta=_row_meta(source, row, self._meta),
            )
            h.snippet = _clip(str(row.get(spec["text_col"]) or ""), query)
            out.append(h)
        return out

    def _phrase(self, source: str, query: str, limit: int,
                in_session: str = "", policy_ctx: Any = None) -> list[OmnibusHit]:
        """精确子串路 —— 把 n-gram 倒排当 q-gram 过滤器用（DESIGN #31 档 1）。

        原理：索引侧是 unigram + bigram，**相邻的 bigram 序列就等于原字符串**。
        所以把查询表达式原样包进双引号交给 BOOLEAN MODE 做短语匹配：
          地球化学 -> 查询 "地球 球化 化学" -> 只命中「地球化学」这根连续四字串。
        实测（本库 194k 行）：precision@20 200/200 = 100%，2~10 ms；
          地球化学 6/20 -> 20/20、真空层 0/20 -> 20/20；
          同一件事走 LIKE 要 1.1~1.4 s（`melquiades.harvest` 34 ms vs 1,378 ms）。

        ★ 边界（别写成万能药）：粒度是 **token 序列**，不是字符。
          「melquiades harvest」能命中（index 里是 melquiades + harvest 两 token 相邻），
          但 token 内部的任意子串（`ck_ub`）永远是 0 命中 —— 那只有 LIKE 或字符级
          trigram 索引能解，属于下一版。

        ★ 只在 token 数 ≤ PHRASE_MAX_TOKENS 时挂这条路线：整句问句要求逐 token 相邻
          基本恒为 0 命中，白付一次索引查询。
        """
        spec = self._specs[source]
        expr = build_cjk_query_v2(query, self._stopwords())
        toks = [t for t in expr.split() if t and '"' not in t]
        if not toks or len(toks) > PHRASE_MAX_TOKENS:
            return []
        phrase = '"' + " ".join(toks) + '"'
        fts_table = spec.get("fts_table")
        sess_sql, sess_params = self._session_extra(source, in_session)
        pol_sql, pol_params = _policy_for(source, policy_ctx, "m")
        if fts_table:
            col = spec["tok_col"]
            if sess_sql or pol_sql:
                # 同 _fulltext：侧表没有 session_id，限定必须进 JOIN
                cond_parts: list[str] = []
                cond_params: list[Any] = []
                if sess_sql:
                    cond_parts.append("(m." + sess_sql + ")")
                    cond_params.extend(sess_params)
                if pol_sql:
                    cond_parts.append("(" + pol_sql + ")")
                    cond_params.extend(pol_params)
                sql = ("SELECT f.guid, MATCH(f." + col + ")"
                       " AGAINST(? IN BOOLEAN MODE) AS _s "
                       "FROM " + fts_table + " f "
                       "JOIN " + spec["table"] + " m ON m.guid = f.guid "
                       "WHERE MATCH(f." + col + ") AGAINST(? IN BOOLEAN MODE) "
                       "AND " + " AND ".join(cond_parts) + " "
                       "ORDER BY _s DESC LIMIT ?")
                rows = self._r._db.query(sql, (phrase, phrase) + tuple(cond_params) + (limit,),
                                          readonly=True)
            else:
                sql = ("SELECT guid, MATCH(" + col + ") AGAINST(? IN BOOLEAN MODE) AS _s "
                       "FROM " + fts_table + " "
                       "WHERE MATCH(" + col + ") AGAINST(? IN BOOLEAN MODE) "
                       "ORDER BY _s DESC LIMIT ?")
                rows = self._r._db.query(sql, (phrase, phrase, limit), readonly=True)
            if not rows:
                return []
            top = max(float(r.get("_s") or 0.0) for r in rows) or 1.0
            pairs = [(str(r["guid"]), float(r.get("_s") or 0.0) / top, "phrase")
                     for r in rows]
            return self._hydrate(source, pairs, query)
        return []   # 其它源的 tokenized 是另一套口径，短语语义不成立

    # ── 重排（档 3）──────────────────────────────────────────────

    def _rerank_texts(self, hits: list[OmnibusHit]) -> list[str]:
        """按源批量取**正文**喂给重排器；取不到的用占位符（对齐关系不能乱）。"""
        sc = self._cfg_search()
        caps = dict(getattr(sc, "rerank_doc_chars", {}) or {})
        out = ["(空)"] * len(hits)
        by_src: dict[str, list[int]] = {}
        for i, h in enumerate(hits):
            by_src.setdefault(h.source, []).append(i)
        for src, idxs in by_src.items():
            spec = self._specs.get(src)
            if not spec:
                continue
            cap = int(caps.get(src, 400) or 400)
            id_col = spec["id_col"]
            ids = [hits[i].record_id for i in idxs]
            marks = ",".join(["?"] * len(ids))
            try:
                rows = self._r._db.query(
                    "SELECT " + id_col + " AS _id, " + spec["text_col"] + " AS _txt "
                    "FROM " + spec["table"] + " WHERE " + id_col + " IN (" + marks + ")",
                    tuple(ids), readonly=True)
            except Exception as exc:  # noqa: BLE001 —— 取不到正文就退占位符，别拖垮检索
                logger.warning("rerank text fetch failed (%s): %s", src, exc)
                continue
            got = {str(r["_id"]): str(r["_txt"] or "") for r in rows}
            for i in idxs:
                txt = got.get(str(hits[i].record_id), "")
                out[i] = (txt[:cap] if txt else "(空)")
        return out

    def _like(self, source: str, query: str, limit: int,
              in_session: str = "", policy_ctx: Any = None) -> list[OmnibusHit]:
        """字面兜底路 —— **保留，但退出排序**（DESIGN.md #14）。

        保留的真实理由（实测得出，别再写错）：
          ① **词内子串**：`v30` / `13228v3` / `muerdagos` —— FULLTEXT 要整词命中；
          ② **脏 tokenized 兜底**：75 行历史数据的变音字符被旧正则丢掉（`Muérdago`→`Mu`+`rdago`），
             这些只有 LIKE 捞得到；
          ③ 重建窗口内的最后一道网。
        保留的理由**不是** collation：实测 LIKE 与 FULLTEXT **都**折叠重音/大小写/上标
          （283/283、5517/5517、251/251、190/190）。

        为什么不给它排序：布尔子串匹配**没有相关性信号**（命中即全等）。
          密度法（tf/len）是 BM25 的退化形式（缺 IDF、缺 k1/b 饱和），与引擎的 BM25 不可比 ——
          拿伪分去融合等于往排序里掺噪声。故 score 固定极低，只作补充集。

        ORDER BY 保留 `id_col DESC`：对 draftpad 是「按日期倒序」（语义正确，当初拍板的就是它），
          对 messages 是随机 —— 但既然不参与排序，随机与否不再影响榜单。
        """
        spec = self._specs[source]
        if not query.strip():
            return []
        extra_sql, extra_params = self._source_extra(source, in_session)
        pol_sql, pol_params = _policy_for(source, policy_ctx, spec["table"])
        cond_sql = ""
        cond_params: list[Any] = []
        if pol_sql:
            cond_sql = " AND (" + pol_sql + ")"
            cond_params = list(pol_params)
        sql = (
            f"SELECT {spec['select']} FROM {spec['table']} "
            f"WHERE {spec['text_col']} LIKE ? ESCAPE '\\\\' AND ({spec['where']}) "
            f"AND ({extra_sql}){cond_sql} ORDER BY {spec['id_col']} DESC LIMIT ?"
        )
        rows = self._r._db.query(
            sql, (f"%{escape_like(query)}%",) + tuple(extra_params) + tuple(cond_params) + (limit,),
            readonly=True
        )
        out = []
        for row in rows:
            h = OmnibusHit(
                source=source,
                record_id=str(row.get(spec["id_col"])),
                score=LIKE_SUPPLEMENT_SCORE,
                matched_by=["like"],
                meta=_row_meta(source, row, self._meta),
            )
            h.snippet = _clip(str(row.get(spec["text_col"]) or ""), query)
            out.append(h)
        return out

    # ── 主入口 ─────────────────────────────────────────────────

    def search(
        self,
        query: str,
        limit: int = 5,
        sources: Optional[list[str]] = None,
        modes: Optional[list[str]] = None,
        per_source_limit: int = 0,
        workspace_mode: str = "off",
        current_cwd: str = "",
        rerank: Optional[bool] = None,
        in_session: str = "",
        my_session: str = "",
        in_context: str = "",
        archived: str = "",
    ) -> dict[str, Any]:
        """三路 × 多源，归一化融合。

        ★ 取数口径（2026-10-25 拍板 + 2026-11-07 修订，见 DESIGN.md #17）：

          每路取数    ：`limit` 条（**同分不截断** —— 宁可略多，也不把并列组切一半）
          去重前合计  ：≤ 源数 × 路数 × limit（3×3 时最多 9×limit）
          去重        ：按 (source, record_id) 折叠，留最高分，matched_by 合并
          去重后下限  ：< limit 条不同记录 ⇒ **从更低排名递补**（加深取数重跑一次）
          去重后上限  ：源数 × 路数 × limit（**同分不截**）

        ★ 与 10-25 拍板的关系：那次反对的是「截断回 limit（5 条）」——宽取后窄截会把
          「只有某一路命中、分数偏低」的独特结果挤掉。本次上限是 9×limit（15 条量级），
          仍远大于 limit ⇒ 10-25 的核心不变；新增的只是**下限**。

        返回 {"hits": [...], "stats": {...}, "notes": [...]}
        """
        query = (query or "").strip()
        srcs = [s for s in (sources or DEFAULT_SOURCES) if s in self._specs]
        mds = [m for m in (modes or DEFAULT_MODES) if m in WEIGHTS]
        notes: list[str] = []
        per_route_n = int(per_source_limit or limit)
        cfg = getattr(self._r, "_cfg", None)
        archive_mode = resolve_archived_mode(archived, cfg) if cfg is not None else "include"
        explicit_session = (in_session or "").strip()
        archive_index = None
        subagent = None
        policy_ctx: Any = None
        if cfg is not None:
            archive_index = get_archive_index(cfg)
            archive_index.refresh()
            subagent = subagent_keys(getattr(self._r, "_db", None),
                                     getattr(cfg, "sessions_path", None))
            for w in archive_index.warnings():
                notes.append("⚠ 归档名单警告: " + w)
            if explicit_session:
                note = explicit_target_note(archive_index, explicit_session,
                                            db=getattr(self._r, "_db", None),
                                            subagent=subagent)
                if note:
                    notes.append(note)
            else:
                policy_ctx = (archive_mode, archive_index, subagent)
                has_session_sources = any(s in ("messages", "compactions") for s in srcs)
                if not has_session_sources:
                    pass
                elif archive_mode == "only":
                    notes.append("归档口径 archived=only：仅检索已归档会话；subagent 始终排除")
                elif archive_mode == "include":
                    notes.append("归档口径 archived=include：含已归档会话；subagent 始终排除")
                else:
                    notes.append(
                        "归档口径 archived=exclude：已排除现行 home 的 %d 个已归档会话"
                        "与 %d 个 subagent 会话"
                        % (len(archive_index.current_archived), len(subagent.bare)))
        # ★ 限定到一场会话时，每路取数不能还是 limit：域小 ⇒ 多取几乎不花钱，
        #   少取却会把正确答案挡在池外。实测（2026-11-28）：一条整句查询在该场内的
        #   融合排名是第 7~8 名 ⇒ limit=5 时**永远取不到**，取到 20 才稳。
        if (in_session or "").strip() and per_route_n < IN_SESSION_FETCH_FLOOR:
            per_route_n = IN_SESSION_FETCH_FLOOR
            notes.append(
                "检索域已限定到会话 %s（messages + compactions；draftpad 是跨会话账本，"
                "不按会话过滤）：每路至少取 %d 条（域小，多取不花钱；"
                "否则整句查询的正确答案会落在第 7~8 名之外）"
                % (self._norm_session_id(in_session), per_route_n))

        if not query:
            return {"hits": [], "stats": {}, "notes": ["查询串为空"]}

        emb = None
        if "vector" in mds and any(self._specs[s]["vec"] for s in srcs):
            emb = self._r.embed(query)
            if emb is None:
                notes.append("向量路不可用（BGE 全部端点失败），本次只走全文与 LIKE")

        diag: dict[str, dict] = {}

        def _fold(per_route: dict[tuple[str, str], list[OmnibusHit]]):
            """把逐路命中折成一张表：同一条记录跨路累加，多路命中给加成。"""
            merged: dict[tuple[str, str], OmnibusHit] = {}
            for (src, mode), hits in per_route.items():
                w = WEIGHTS[mode]
                for h in hits:
                    key = (h.source, h.record_id)
                    cur = merged.get(key)
                    if cur is None:
                        h.score = h.score * w
                        merged[key] = h
                    else:
                        cur.score += h.score * w
                        if mode not in cur.matched_by:
                            cur.matched_by.append(mode)
                        if not cur.snippet:
                            cur.snippet = h.snippet
            for h in merged.values():
                h.score += MULTI_ROUTE_BONUS * (len(h.matched_by) - 1)
            return merged

        def _run_routes(per_n: int, with_like: bool = False):
            """跑一遍所有 (源, 路) 并融合。返回 (merged, per_route, degraded)。

            ★ A5（2026-11-07）：LIKE 路**默认不跑**，只在「全文 + 向量都 0 命中」时
              才降级跑。实测本库 194k 行 / 442 MB body：查 %量子退火% 2.01 s、
              查 %zzqxneverthere% 3.94 s（命中即停 0.03 s）—— 稀词查询每次白付
              2~4 秒，而它的分数固定 0.05（没有相关性信号）。memoria 那边同坑实测 16 s。
            """
            per_route: dict[tuple[str, str], list[OmnibusHit]] = {}
            degraded: list[dict] = []
            for src in srcs:
                plan = []
                if "vector" in mds and emb is not None:
                    plan.append(("vector",
                                 lambda s=src, p=policy_ctx: self._vec(
                                     s, emb, per_n, in_session, p)))
                if "fulltext" in mds:
                    plan.append(("fulltext",
                                 lambda s=src, p=policy_ctx: self._fulltext(
                                     s, query, per_n, diag.setdefault(s, {}), in_session, p)))
                if "phrase" in mds and src == "messages":
                    plan.append(("phrase",
                                 lambda s=src, p=policy_ctx: self._phrase(
                                     s, query, per_n, in_session, p)))
                if "like" in mds and with_like:
                    plan.append(("like",
                                 lambda s=src, p=policy_ctx: self._like(
                                     s, query, per_n, in_session, p)))
                for mode, fn in plan:
                    # ★ 逐路捕获（#16）：某一路挂了要**说出来**，不能静默返回 0 命中。
                    #   实测风险：桥持一条长连接，WSL relay 抖一次就可能废掉它 ——
                    #   那时三路全空，而 UI 显示的是「没搜到」，不是「桥挂了」。
                    try:
                        per_route[(src, mode)] = fn()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("omnibus route failed (%s/%s): %s", src, mode, exc)
                        degraded.append({"source": src, "route": mode,
                                         "error": type(exc).__name__ + ": " + str(exc)[:160]})
                        per_route[(src, mode)] = []

            return _fold(per_route), per_route, degraded

        # 明确的 like-only 请求（modes=("like",)）就直接跑，不走降级逻辑
        like_first = ("like" in mds) and not any(
            m in mds for m in ("vector", "fulltext", "phrase"))
        merged, per_route, degraded = _run_routes(per_route_n, with_like=like_first)

        # ── A5：**全文全空** ⇒ 才降级到 LIKE 字面兜底 ──
        #   ★ 判据修订（审计文档写的是「全文 + 向量都空」）：向量路没有阈值，
        #     任何查询都能返回 top-k —— 按原判据 LIKE 永远不可达，等于把这条
        #     唯一能捞「标识符片段 / 路径子串」的路**静默删掉**。
        #     真正的信号是「字面上一个都没匹配上」，所以看全文路。
        if "like" in mds and not like_first and not any(
                per_route.get((src, "fulltext")) for src in srcs):
            for src in srcs:
                try:
                    per_route[(src, "like")] = self._like(
                        src, query, per_route_n, "", policy_ctx)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("omnibus route failed (%s/like): %s", src, exc)
                    degraded.append({"source": src, "route": "like",
                                     "error": type(exc).__name__ + ": " + str(exc)[:160]})
            # ★ 只把 like 的命并进来，**不能重折整张表**：per_route 里存的是同一批
            #   OmnibusHit 对象，重折会对已经乘过权重的向量/全文命中再乘一次。
            for key, hit in _fold({k: v for k, v in per_route.items()
                                   if k[1] == "like"}).items():
                cur = merged.get(key)
                if cur is None:
                    merged[key] = hit
                else:
                    cur.score += hit.score
                    cur.matched_by += [m for m in hit.matched_by
                                       if m not in cur.matched_by]
            if merged:
                notes.append("全文与向量均 0 命中，已降级到 LIKE 字面兜底"
                             "（无相关性信号，权重 %.2f）" % WEIGHTS["like"])

        # ── 下限保证：去重后不足 limit 条 ⇒ 加深取数重跑一次（#17「递补」）──
        #   ★ 守卫 `merged` 非空：0 命中时加深**必然还是 0**（LIMIT 5 都拿不到，
        #     LIMIT 20 更拿不到），白白把 LIKE 的全表扫跑两遍（实测单次可达 2s）。
        #     真正需要递补的是「各路取到的行高度重合，去重后塌缩」那种情形。
        if 0 < len(merged) < limit:
            deep = min(max(per_route_n * DEEPEN_FACTOR, limit * DEEPEN_FACTOR), MAX_PER_ROUTE)
            if deep > per_route_n:
                before = len(merged)
                merged, per_route, degraded = _run_routes(deep, with_like=like_first)
                per_route_n = deep
                notes.append("去重后仅 %d 条 < limit=%d，已加深取数至每路 %d 条（现 %d 条）"
                             % (before, limit, deep, len(merged)))

        # ── ④ 上下文窗口（DESIGN #32）──
        #   为什么排在重排之前：要先把候选集确定下来，重排只负责池内顺序。
        ic_mode = (in_context or "").strip().lower() or ("demote" if my_session else "off")
        if ic_mode not in IN_CONTEXT_MODES:
            notes.append("⚠ in_context=%r 不认识，按 off 处理（可选 %s）"
                         % (in_context, "/".join(IN_CONTEXT_MODES)))
            ic_mode = "off"
        ic_excluded: list = []
        if ic_mode != "off" and my_session:
            n_ic, n_shadow = self._mark_in_context(merged, my_session)
            notes.append("上下文窗口：会话 %s 已压 %d 条 seq ⇒ 窗口内命中 %d 条（mode=%s）"
                         % (my_session, n_shadow, n_ic, ic_mode))
            if ic_mode == "exclude" and n_ic:
                ic_excluded = [h for h in merged.values() if h.in_context]
                merged = {k: v for k, v in merged.items() if not v.in_context}

        # ── 工作区作用（#15）：默认 boost，可选 filter，绝不猜 ──
        #   为什么默认是加权而不是硬过滤：跨工作区找回是真实需求
        #   （本次排查就是从 melquiades 找冰质星球的东西），硬过滤会让这个能力消失。
        if workspace_mode in ("boost", "filter") and current_cwd:
            cur = os.path.normpath(current_cwd)

            def _in_workspace(h) -> bool:
                wp = (h.meta or {}).get("workspace_path") or ""
                return bool(wp) and os.path.normpath(wp) == cur

            if workspace_mode == "filter":
                kept = [h for h in merged.values()
                        if _in_workspace(h) or not (h.meta or {}).get("workspace_path")]
                notes.append("工作区硬过滤：%d → %d 条（无工作区信息的结果保留）"
                             % (len(merged), len(kept)))
                merged = {(h.source, h.record_id): h for h in kept}
            else:
                boosted = 0
                for h in merged.values():
                    if _in_workspace(h):
                        h.score *= WORKSPACE_BOOST
                        boosted += 1
                if boosted:
                    notes.append("同工作区加权 ×%.2f：%d 条" % (WORKSPACE_BOOST, boosted))

        # ── 归档 / subagent 标记（include / only 模式或显式指定时可见）──
        if archive_index is not None:
            db_for_status = getattr(self._r, "_db", None)
            for h in merged.values():
                if h.source not in ("messages", "compactions"):
                    continue
                key = "session_id" if h.source == "messages" else "dsh_session"
                sid = str((h.meta or {}).get(key) or "")
                if not sid:
                    continue
                if explicit_session:
                    h.meta["archived"] = bool(
                        archive_index.status(sid, db=db_for_status).archived)
                else:
                    h.meta["archived"] = archive_index.is_archived_current(sid)
                h.meta["subagent"] = bool(subagent.contains(sid)) if subagent is not None else False

        ranked = sorted(merged.values(), key=lambda x: -x.score)

        # ── 档 3：跨编码器精排（DESIGN #31）──────────────────────────
        # ★ 它只治「排得准」，一格召回都补不了（池外的东西它看不见）—— 所以必须
        #   在候选集已经定了之后才排，绝不能拿它替代短语路/稀有词那类召回手段。
        # ★ 只对**池内**重排，池外保持融合序追加：重排失败的退路就是融合序本身。
        sc = self._cfg_search()
        want_rr = bool(getattr(sc, "rerank_enabled", False)) if rerank is None else bool(rerank)
        rr_info: dict[str, Any] = {"applied": False}
        if (self._rr is not None and want_rr and len(ranked) > 1
                and any(m in mds for m in ("vector", "fulltext", "phrase"))):
            pool = min(int(getattr(sc, "rerank_pool", 30) or 30), len(ranked))
            head = ranked[:pool]
            docs = self._rerank_texts(head)
            outcome = self._rr.score(query, docs)
            if outcome.ok:
                ordered = [head[i] for i in outcome.order if 0 <= i < len(head)]
                for pos, i in enumerate(outcome.order):
                    if 0 <= i < len(head) and pos < len(outcome.scores):
                        head[i].rerank_score = outcome.scores[pos]
                before_ids = {h.record_id for h in head[:limit]}
                after_ids = {h.record_id for h in ordered[:limit]}
                ranked = ordered + ranked[pool:]
                rr_info = {"applied": True, "pool": pool, "moved": len(after_ids - before_ids),
                           "model": getattr(sc, "rerank_model", ""),
                           "latency_ms": outcome.latency_ms, "tokens": outcome.tokens}
                notes.append("跨编码器重排：池 %d 条，top-%d 换入 %d 条（%d ms）"
                             % (pool, limit, rr_info["moved"], outcome.latency_ms))
            else:
                # 失败必须说出来（铁律：显式降级）—— 不许静默按融合序交差
                rr_info = {"applied": False, "error": (outcome.error or "")[:200]}
                notes.append("⚠ 重排失败，已退回融合序：%s" % (outcome.error or "")[:120])

        # ── ④ 降权：窗口内的**排到末位**（不删）──
        #   为什么不用乘分：重排已经按自己的分数重排过，乘分会互相打架；
        #   稳定分区的语义直白——「还在，但你上下文里已经有了」。
        if ic_mode == "demote":
            ic_hits = [h for h in ranked if h.in_context]
            if ic_hits:
                ranked = [h for h in ranked if not h.in_context] + ic_hits
                notes.append("窗口内 %d 条已后置（不删；要整段排除传 in_context=exclude）"
                             % len(ic_hits))
        # ── ④ 护栏：排除后 0 条 ⇒ 回退并明说，绝不静默交空 ──
        if ic_mode == "exclude" and not ranked and ic_excluded:
            ranked = sorted(ic_excluded, key=lambda x: -x.score)
            notes.append("⚠ 排除窗口内容后 0 条 ⇒ 已回退：这些命中**都在你当前上下文里**，"
                         "不需要再检索（要原文请直接看上文）")

        # ── 上限：源数 × 路数 × limit，**同分不截** ──
        hard_cap = max(limit * len(srcs) * len(mds), limit)
        if len(ranked) > hard_cap:
            cut = ranked[hard_cap - 1].score
            kept = [h for h in ranked if h.score >= cut]
            notes.append("去重后 %d 条，超出上限 %d，按分数截断（同分保留）→ %d 条"
                         % (len(ranked), hard_cap, len(kept)))
            ranked = kept

        stats = {
            "sources": {s: len([h for h in ranked if h.source == s]) for s in srcs},
            "routes": {m: sum(len(v) for (s, mm), v in per_route.items() if mm == m) for m in mds},
            "vector_available": emb is not None,
            "per_route_limit": per_route_n,
            "hard_cap": hard_cap,
            "returned_after_dedup": len(ranked),
            "degraded_routes": degraded,
            # ★ ④：窗口口径必须可审计——否则「为什么这条没排前面」又变成静默行为。
            "in_context": {"mode": ic_mode, "my_session": my_session,
                           "hits": sum(1 for h in ranked if h.in_context)},
            # ★ #36：检索域必须可审计 —— 「这次只搜了一场」要能被看见，
            #   否则「0 命中」又会被误读成「库里没有」。
            "in_session": self._norm_session_id(in_session),
            # ★ A3：把「查询侧到底用了哪些词、丢了哪些词」变成可审计对象。
            #   这次误伤的全部损失原本都是静默的 —— 剪枝必须在第一眼被看到。
            "query_terms": diag,
            "rerank": rr_info,
            "archived": {
                "mode": archive_mode,
                "current_home_archived": len(archive_index.current_archived)
                if archive_index is not None else 0,
                "subagent": len(subagent.bare) if subagent is not None else 0,
            },
        }
        if degraded:
            notes.append("⚠ 有 %d 条检索路失败（结果可能不全）：%s"
                         % (len(degraded),
                            "; ".join(d["source"] + "/" + d["route"] for d in degraded)))
        if not self._specs["messages"]["vec"]:
            notes.append(
                "会话正文的向量列存在（已嵌 16.5%），但**没有 VECTOR 索引** —— "
                "无索引时 VEC_DISTANCE_COSINE 退化为全表暴力扫 20.6 万×1024 维，"
                "故该源当前只走全文 + LIKE；语义召回由草稿纸与压缩摘要承担"
            )
        return {"hits": ranked, "stats": stats, "notes": notes}

def format_hits(result: dict[str, Any]) -> str:
    """把结果格式化成 MCP 工具返回的文本。"""
    hits: list[OmnibusHit] = result["hits"]
    stats = result.get("stats") or {}
    notes = result.get("notes") or []

    if not hits:
        msg = ["未命中。"]
        if notes:
            msg += ["", "注：" + "；".join(notes)]
        return "\n".join(msg)

    label_of = {k: v["label"] for k, v in SOURCE_SPECS.items()}
    lines = [
        f"命中 {len(hits)} 条 | 按源: "
        + ", ".join(f"{label_of[s]}={n}" for s, n in stats.get("sources", {}).items())
        + f" | 各路原始命中: " + ", ".join(f"{k}={v}" for k, v in stats.get("routes", {}).items())
    ]
    if notes:
        lines.append("注：" + "；".join(notes))
    lines.append("")

    for i, h in enumerate(hits, 1):
        meta = h.meta
        tag = "/".join(h.matched_by)
        flags = ""
        if meta.get("archived"):
            flags += " [已归档]"
        if meta.get("subagent"):
            flags += " [子智能体]"
        lines.append(f"[{i}] 「{label_of[h.source]}」score={h.score:.3f} 路由={tag}{flags}")
        if h.source == "messages":
            # ★ 必须给出**完整 guid**：调用方下一步就是 message_neighbors(guid)，
            #   只显示 session_id 等于给了结果却接不上下一步（2026-10-25 实测踩到）。
            lines.append(
                f"    guid={h.record_id}"
                f" · 会话 {meta['session_id'][:20]}… · {meta['ev_type']}/{meta['kind']}"
                f" · {meta['ev_time']}"
            )
        elif h.source == "draftpad":
            lines.append(f"    笔记 #{h.record_id} · {meta.get('note_key','')[:40]} · {meta['created_at']}")
        else:
            lines.append(
                f"    压缩档案 #{h.record_id} · 会话 {meta['dsh_session'][:20]}…"
                f" · {meta['occurred_at']} · 遮蔽 {meta.get('shadowed_count')} 条"
            )
        lines.append("    " + (h.snippet or "(无正文)"))
        lines.append("")

    lines.append(
        "回溯指引: 草稿纸命中 → draftpad_find 精确模式复检（或按 id 取全文）；"
        "压缩摘要命中 → archive_expand(record_id) 取指针，再 archive_fetch 回查原文；"
        "会话正文命中 → 按 session_id + ev_time 定位到那次会话"
    )
    return "\n".join(lines)
