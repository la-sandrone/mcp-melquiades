# CHANGELOG

格式：按日期倒序。每条记「**为什么**」而不只是「改了什么」——因为半年后回来看，
动机比 diff 更难重建。

---

## 2026-12-25 — P1.1 检索题治理：虚词边界变体 / 短语路扩容 / token_df 稀有词 / 最少 5 条

### 动机

坏例「墨西哥的联邦制」暴露：区分词 联邦制 在 core df=264（墨西哥 2636），
但 bigram 查询把「的」两侧的 `哥的`(df255)/`的联`(df670) 也带进来；短语路因 6 token
被上限 3 跳过；且 `墨西哥 联邦制` 拼合前的短语因缺跨块 bigram `哥联` 恒 0 命中。
同时 `session_grep_quote('联邦制')` 被 ≥4 字下限直接拒（归档 seq 3463 现场）。

### 变更

- `tokenizer.py`：`cjk_query_variants`（仅夹在两个汉字之间的单字停词切空格；切开后必须
  ≥2 段且每段 ≥2 字，所以 目的论/的确/为了了解 不生成变体）；`build_cjk_phrase_v2`
  拼合汉字间空白再取连续 bigram（`墨西哥 联邦制` → `墨西 西哥 哥联 联邦 邦制`）。
- `omnibus.py`：`_fulltext` / `_phrase` 对变体列表逐个执行并 RRF 融合（K=60）；
  `PHRASE_MAX_TOKENS` 3→5；消息 core 接入稀有词必选：`token_df` 查 df≤600 的最稀有 token，
  跳过含单字停词的 bigram 与封顶项，以 `+rare rest` BOOLEAN 查询；返回 <5 条自动退回 NL。
  实测 `墨西哥的联邦制`：短语 target rank2、全文 rank3、默认融合 no-rerank rank2、rerank rank4；
  自动选中 `邦制`(df266)，不再被 `哥的`(df255) 噪声带走。
- `search()`：`messages,messages_aux` 时 messages 路由分 core/aux 两次取数再拼接，避免 aux
  在侧表 top-k 阶段挤掉 core 候选（`墨西哥的联邦制` 在 core / all 下均 rank4）。
- `melquiades/token_df.py`：表 `dsh_token_df(scope,token,df,capped,computed_at_ms)`；
  scope=messages_core 按需 FULLTEXT 计数并封顶 1001，缓存 7 天；live 已建表并写入首批 token。
- **每类查询结果最少 5 条**：`OmnibusSearcher.search` 的 limit/per_source_limit 下限 5，
  并贯穿 `omnia_search`、`draftpad_find/browse`、`archive_find/list`、`session_grep_quote`
  （per_session 也下限 5）、`compaction_grep`；server 工具描述同步写明下限。
- `session_grep_quote`：指定 `session=` 时归一后有效字符下限 4→3（仅单会话扫描；137ms 量级），
  实测 `scan_logs(query='联邦制', min_chars=3)` 在 75278311 日志命中 5 条 / 85 ms。
- `tools/bench/bad_cases.json` 增加 `2026-12-25-mexico-federalism`：query 墨西哥的联邦制，
  aliases 墨西哥 联邦制 / 墨西哥联邦制，目标 seq=3566；默认 rerank 下三者 rank 4/2/2。
  原 提瓦特 坏例仍缺目标（core 候选深度/embedding 另案）。
- 测试：新增 `tests/test_token_df.py`；`test_tokenizer.py` 加变体与短语拼合；
  `test_quote.py` 加 scoped 3 字；`test_surface.py` 加 limit 下限 5。全量 pytest 通过。

### 基准

- 金标 12 条（默认 rerank）：@5=12/12、@10=12/12、@20=12/12、MRR=0.903
  （P1 前基线 @5=11/12、MRR=0.931；12 条小样本，金标扩到 30–50 仍是欠账）。
- 坏例 2 条（默认 rerank）：`墨西哥的联邦制` rank4，`墨西哥 联邦制`/`墨西哥联邦制` rank2；
  `提瓦特 小号墨西哥` 四个别名 messages 目标仍未进 top-20（未回归）。
- 重放 200 条（默认 rerank，按当年工具路径）：recall@20=0.510、命中率 93.0%、MRR=0.674。
  195 条 draftpad_find + 5 条 archive_find 基本不经本轮改动路径；其中 1 次 archive_find 的
  messages/fulltext 路由在跑批时遇 DB `Lost connection`（显式 degraded，未静默）。

### 重启后 live 验证（2026-12-25 20:42 重启 MCP）

- 首次调用 omnia_search 回用法卡（isError）；第二次正常执行。
- `omnia_search("墨西哥的联邦制", limit=2, archived="include")`：返回 20 条，目标 seq=3566
  rank 2（第 1 名 86b4c4ab 为同主题旧索引摘要）；fork 家族/副本折叠/检索面 notes 正常。
- `session_grep_quote("联邦制", session=75278311-…, limit=2, per_session=2)`：返回 5 条 / 92 ms
  （单会话 3 字下限 + 最少 5 条生效）。
- `draftpad_find("墨西哥 联邦制", limit=2)`：返回 5 条（下限 5 生效）。
- 顺手修正 `retrieval.py` 全文无命中时过时的 `innodb_ft_min_token_size=3` 文案。

---
## 2026-12-25 — P1 检索面治理（messages core/aux）与 fork 家族 canonical 表

### 动机

P0 折叠掉同内容副本后，坏例「提瓦特 小号墨西哥」仍不进 top-20：dsh_message 1.09M 行里
核心正文（user/assistant 文本，~248k）与 reasoning（~230k）/ tool*（~500k）混在同一个
FULLTEXT/向量索引里；同时 fork 关系无表可查，只能逐次在 in_context 用锚点临时猜。

### 变更

- `omnibus.py` 检索面（2026-12-25）：`_event_filter_sql` 把事件白名单与检索面合成一条 SQL
  条件（core = `ev_type IN ('user/message','assistant/message') AND kind='text'`，aux = NOT core，
  all = 不限；白名单外事件仍排除），侧表（vec/fts）分支 JOIN 主表使过滤发生在 LIMIT 之前；
  `_source_extra` / `_hydrate` / `_vec` / `_fulltext` / `_phrase` / `_like` 全部传 surface。
  默认 core；`sources` 支持伪源 `messages_aux`（只回显）与同时给 `messages,messages_aux`
  （全查并把 aux ×0.35 降权）；notes/stats 记录 `messages_surface`，结果标 `[工具/推理]`。
  `search()` 的 notes 明确提示如何查回显。新增 `tests/test_surface.py`。
- `fork_family.py`（新）+ `tools/rebuild_fork_family.py`：表 `dsh_fork_family`
  （session_id PK, family_id, parent_session_id, inherited_event_count, depth, is_canonical,
  family_size, created_at_ms, computed_at, method）。用 projcache `inheritedEventCount` 界定
  前缀，锚点取继承前缀末尾 8 个 `(seq, body_sha256)`，≥7 命中连边，union-find 成家族；
  根取 inherited 最小（并列取 createdAt 最早）；parent 取共享锚点且 inherited 严格更小的最大者。
  已实跑：439 会话 / 280 家族 / 159 个 fork 会话 / 2,690 条共享前缀边。实测 75278311 属于
  family=6aea16c3…（42 场），parent=96307dae…，inherited=3007，depth=22；3c7edb60 同家族
  （inherited=2524）。
- `omnibus.py` 接入 fork 表：命中 meta 增加 fork_family/fork_canonical/fork_parent/fork_depth/
  fork_family_size；format_hits 对多会话家族显示 canonical/父；`_lineage_shadow_seqs` 额外沿
  parent 链合并祖先 < inherited 的遮蔽 seq（75278311 遮蔽 193→649，含 2071）。
  新增 `tests/test_fork_family.py`。
- 坏例基线重测：`提瓦特 小号墨西哥` 的 top-20 仍无目标原话（rank 550 in core NL fulltext），
  但 top 结果已从工具回显变成核心消息；draftpad 1908/1962 仍不在 top-20。

---

## 2026-12-25 — P0 检索质量：内容折叠 / 原话去重 / 归档回退 / in_context 窗口 / 首次调用教育 + P1 分词统一

### 动机

复盘 session 75278311 turn 122–124 的检索：fork 副本占满结果（81.8% 消息正文重复；关键句
横跨 27 个会话；fulltext top-8 是同一份 15KB 工具回显的 8 个副本），目标 user/message 的
BM25 排名被 7,266 条自身回显压到下面；`session_grep_quote` 同一事件内重复命中 9 次却占满
每场名额；`archive_fetch` 对非连续遮蔽集按 seq 检索全拒；`session_event_read` 对裸 uuid
误报「outside caller workspace」；`in_context` 在 fork 下因只读本会话遮蔽集而反向 demote；
draftpad/compaction 的 `content_tokenized` 约 2/3 仍是 jieba 词切，而查询侧按 bigram AND，
导致相关笔记（如 id1908）全文路 0 命中、只能靠向量噪声。

### 变更

- `omnibus.py`：messages 源带回 `body_sha256`；每条路多取 4× 候选后按内容哈希折叠（再做
  一次跨路折叠），代表记录保留最高分并汇总 `matched_by`/`copies`；结果里显示「同内容另见
  N 条 / M 个会话副本」。
- `quote.py` / `server.py`：`session_grep_quote` 每个事件只产一条（附本事件命中次数），同
  一工具调用（`tool/call` / `ptc-dispatch` / `tool/result`）按 `callId`/`rootCallId`
  折叠同源回显；`per_session` 按事件数计。
- `server.py`：`archive_fetch` 对同一会话日志里存在但不在本档案遮蔽集的 seq 显式标注并
  回退读源日志；找不到时列出合法 seq 指针；`archive_list` 明示 seq 散点是否连续。
- `omnibus.py`：`in_context` 改为「seq > 最大被压 seq（沿 fork 血缘合并父会话前缀内遮蔽）」；
  血缘用 projcache `inheritedEventCount` 做边界、继承前缀末尾锚点事件找共享前缀会话。
  工具描述改为「my_session 先调 session_info()」——本部署 system prompt 不写会话 id。
- `strict_server.py`：新增 `educate_first_call`（默认开，环境变量
  `MELQUIADES_FIRST_CALL_EDUCATION=0` 可关）：每工具首次合法调用只回用法卡不执行（非法
  调用本来就回用法卡）；`reset_first_call_education()`。C 语言式参数校验保持（未知键/缺必填/
  错类型一律用法卡）。错误卡/首次调用卡改以 MCP `CallToolResult(isError=true)` 返回
  （SEP-1303）：DSH mcp-client 会转成 `McpToolError(MCP_TOOL_ERROR)`，模型仍能看到卡全文；
  `call_tool_result()` 给出带 `is_error` 的完整结果，`call_tool()` 保留内容块列表兼容旧调用。
- 分词统一：`draftpad_write`/`draftpad_amend`、`harvest/store.insert_compaction`、
  `backfill.backfill_tokenized` 改用 `tokenize_cjk_ub_v2`；`build_cjk_boolean` 与 v2 切分
  对齐（`iter_chunks`）。已重建 `draftpad`（2062 行）与 `dsh_compaction`（282 行）的
  `content_tokenized`；验证 id1908/1962 现可被全文路命中。
- 外部补丁（非本仓）：`@deepseek-ai/dsh-tool-session-query` 的 `targetId` 接受
  裸 uuid（自动补 `session-`），`authorizeTarget` 区分 NOT_FOUND 与 UNAUTHORIZED 并在
  未授权消息提示正确格式（lib/index.js + src/workspace-access.ts）。运行时实际加载的是
  `原始代码研究/v0.3.0-rc.2/packages/experimental/tool-session-query`（不是 profile 的
  node_modules 副本）——两处均已补，需重启 DSH 生效。
- 坏例回归集：新增 `tools/bench/bad_cases.json`（`提瓦特 小号墨西哥`：期望原话
  guid=346056…（3c7edb60 seq 2071）、draftpad 1908/1962、压缩段 2450），
  `tools/bench_search.py --bad-cases` 输出各目标名次；2026-12-25 修复前基线：2450 第 1 名，
  其余 target 未进 top-20。另修一处装饰器错位（helper 插在 `@mcp.tool` 与 `def archive_fetch`
  之间，导致注册成 `_seq_preview` 而 `archive_fetch` 掉线），并加回归测试。

### 验证

- `tests/test_content_fold.py`（新增）、`test_quote.py`、`test_in_context.py`、
  `test_tokenizer.py`、`test_tool_descriptions.py` 更新并通过全量 pytest。

---

## 2026-12-23 — 检索默认排除已归档会话与 subagent 子会话（`archived` 口径）

### 动机

DSH 的 workspace 领域 v2 把已归档会话 id 存在 `global.archivedSessionIds`（官方判定：
`ctx.workspaceRegistry.archivedSessionIds`；`list_session` 默认排除，Web 侧栏搜索默认隐藏）。
但官方 `session-query` 引擎本身不按归档过滤——T19 接管后 `session_search` 与 melquiades
的 MCP 搜索都会把归档旧版一起召回。实测当前库 979,817 行消息中 707,596 行（72.2%）属于
119 个已归档会话（120 个归档 id，占现行 home 295 个会话目录的 40.7%）；用户用分叉对话
改内容后归档旧版，默认搜索因此被陈旧版本占满。另外官方 `list_session` 还排除 subagent 会话，
而我们的 `dsh_message` 搜索此前不排（80 个裸 UUID 子智能体会话）。

### 变更

- 新增 `melquiades/session_policy.py`：读取各 home `storages/workspace.json`（校验
  `unit.name=workspace`、`version=2`；mtime/size 变化重读；解析失败或版本不符进 warnings）；
  `archivedSessionIds` 规范成 `session-<uuid>`；识别 subagent 会话（游标日志目录名为裸 UUID；
  实测 80/80 与会话头 `origin=subagent` 一致）；提供 SQL 过滤片段与 `archived` 模式解析。
- 多 home 口径：全局检索以**现行 live home** 的归档名单为基准；显式点 id 时按其所属 home
  （游标 log_path → home）判定；找不到才回落现行 home。
- 配置新增 `dsh.exclude_archived_sessions: true`（`config.yaml` / `config.example.yaml` /
  `DshConfig`，坏类型抛 ValueError）；false 时默认改 `include`，但 subagent 始终排除。
- `omnia_search` / `session_grep_quote` / `archive_find` 新增 `archived` 参数：
  `exclude`（默认，按配置）/ `include` / `only`；过滤在 SQL LIMIT 之前（侧表路补 JOIN 主表），
  命中标注 `[已归档]` / `[子智能体]`，输出显示口径计数或归档名单警告。
- 显式按 id 访问（`in_session=`、`session=`、`record_id=`、`guid=`、T19 `searchEvents`）仍放行，
  返回顶部明确提示「该会话已归档（内容很可能过时）」或「subagent」；`archive_expand/fetch`、
  `archive_list`、`compaction_grep`、`message_neighbors` 同步带提示。
- T19 HTTP 桥 `/session-query/sessions` 在调用后端前按配置过滤 `allowedSessionIds`（归档 +
  subagent）；`/session-query/events` 显式会话放行。draftpad 不排除（跨会话知识账本）。
- T19 插件把 `session_ids` 过滤器转成 `explicitSessionIds` 传给桥；桥对这些显式点名的会话放行，
  并把「已归档，内容很可能过时」作为 snippet 前缀输出（DSH 官方工具输出 schema 没有 notes 位）。
- 没有把归档状态复制进 MariaDB（不造第二真相源）；归档名单不可读时只在结果中警告，不静默当空。

### 验证

- 新增 `tests/test_session_policy.py`（11 项）并跑全量 pytest（139 passed）；
- 实库只读实测：`archive_find(archived=exclude)` 16 条命中 0 条归档会话，`include` 4 条归档，
  `only` 7/7 全归档；`session_grep_quote` exclude 扫描 176 文件（排除 120 归档 + 75 subagent），
  include 296 文件；`omnia_search` 三模式命中分布正确；桥过滤保留主会话、剔除归档与 subagent。
- DSH 重启后复验（2026-12-23 19:25）：新桥进程启动，现行 home 归档集合 121 个；
  `POST /session-query/sessions` 对纯归档 allowed 集合返回空，带 `explicitSessionIds` 返回 1 条
  且 snippet 带归档前缀；`/events` 显式归档返回命中并带前缀；MCP 各工具与 `session_search`
  默认结果均未见已归档会话。

---

## 2026-12-16 — T19：MariaDB 接管 DSH `sessionQuery` 搜索（新增侧表 `dsh_event_surface` + HTTP 桥端点 + DSH 插件）

### 动机

DSH 内置 `session-query-sqlite` 首次搜索整库重建，超过工具 30s 超时后索引仍为空、
下次再从头重建，会话检索永远不可用。本工作区改为让 MariaDB 已有 `dsh_message` /
`dsh_message_fts` 直接出结果：新增只读查询模块 `melquiades/session_query.py`，
HTTP 桥增加 `/session-query/{sessions,events,generation}`，并交付 DSH host 插件
`plugins/dsh-session-query-mariadb`（继承 `SessionQueryEngine`，仅实现两个 abstract 搜索方法）。

### 关键决策

- 不重建索引、不扫描日志：搜索直接查既有 MySQL/MariaDB 表；启动不连数据库，故障在搜索时 fail-loud。
- 新增 `dsh_event_surface`（`current`/`shadowed`，缺行=`log-only`）：`dsh_message.is_shadowed` 与
  `dsh_compaction_v2.shadowed_guids` 都不是真 surface；replace 按 surface 顺序维护（存在数值 `startSeq > endSeq`）。
- 中文复用既有 bigram FULLTEXT；单会话搜索改为会话索引扫描以规避全局 FTS 过滤无命中的满分扫描；
  session 搜索小集合走扫描、大集合走 FTS 无 ORDER BY 流式。
- 游标绑定规范化请求 fingerprint + 语料世代 hash（来自 `dsh_message_cursor`），陈旧报 `SESSION_QUERY_STALE_CURSOR`。
 - 游标绑定规范化请求 fingerprint + 语料世代 hash（来自 `dsh_message_cursor`），陈旧报 `SESSION_QUERY_STALE_CURSOR`。
 - 上线挂载：profile `web` 用符号链接接入插件（profile `node_modules/dsh-session-query-mariadb` → 插件目录；
   插件目录内 `node_modules` → profile 的 `profiles/node_modules` 以解析 peer 依赖）；`session-query-sqlite` disabled、
   `session-query-mariadb` 启用、`tool-session-query` 启用。实际 DSH 工具已验证：`session_search("口径")` 返回 6 条；
   `session_event_search("MariaDB")`、过滤组合、`session_trace`、`session_event_read` 均正常；无 `SESSION_QUERY_*` 错误。
 - **失败经验（上线现场）**：在 DSH Web 运行中直接改 profile `cordis.patch.yml` 会触发 `dsh-hmr` 实时重载；
   我们的 patch 同时禁用 `session-query-sqlite`（当时唯一 `sessionQuery` 提供方）并加入新 provider，
   新 provider 未及时激活时 `ctx.sessionQuery` 空缺；`SessionController.static inject` 依赖 `sessionQuery`，
   因此 `sessionController` 停用，网关报 `session/cancel: active Service "sessionController" is unavailable`，
   会话交互冻结。上游 `session-query` 明确无 fallback；`dsh-hmr` 对失败的替换版本「旧版不恢复、缺依赖条目等待」。
   **教训**：切换 `sessionQuery` 这种核心服务提供方必须停机后改 profile（或先在隔离 profile 验证），
   不能编辑运行中的 profile patch；本次最终用 `cordis.patch.yml.old` / `.new` 停机 `mv` 改名完成切换。
 - 完整交接、查询语义、限制与验证记录见 `T19-sessionQuery-MariaDB-交接说明.md`；失败复盘见
   `T19-sessionQuery-MariaDB-失败经验.md`；文献调研与设计依据见 `T19-sessionQuery-MariaDB-研究笔记.md`。

---

## 2026-12-09 — 连接错误折叠（connect_error_fold）：同一条 110 只说一次

### 动机：**这是为 WSL 上游的 110 错误专门设的，不是通用降噪**

先把因果关系钉死：这条折叠的**唯一**服务对象是
`Can't connect to server on '127.0.0.1' (110)` —— 一个**不属于本项目的 bug**。

WSL2 `networkingMode=mirrored` 把 127/8 的 TCP/UDP 用策略路由拽出 `lo`
（`ip route get 127.0.0.1` → `... dev loopback0 table 127`），于是连本机 Windows 侧
的服务实际走 loopback relay；relay 偶发把端口/校验和算错，内核认不出 ⇒ SYN 重传全废
⇒ 吃满 `connect_timeout` ⇒ `errno 110`。上游三个 issue 至今**全部 open**：

- microsoft/WSL#40343 — SYN-ACK 回到错误的临时端口（多人独立复现）
- microsoft/WSL#41137 — relay dial 错目的端口 / 校验和 14 字节偏移
- microsoft/WSL#10855 — connect 挂到 timeout 用尽（2023 年开，未修）

**它修不了、也不影响使用**（重试一次就成），所以本项目的应对只能是"让它的代价小一点"：
2026-10-30 把 `connect_timeout` 从 30 压到 5，单次卡顿从 30 秒降到 6 秒。
但**条数没变**——WSL mirrored 的 relay 仍每 91 秒一轮地偶发一次，
而每次卡顿固定产出**一对**日志：

```
20:51:21 WARNING  DB 连接失败（第 1/7 次，单次上限 5s，累计 5.0s），1.0s 后重试：(110)
20:51:22 WARNING  DB 连接已恢复（此前失败 1 次，累计 6.0s）
20:51:27 WARNING  DB 连接失败（...）
20:51:28 WARNING  DB 连接已恢复（...）
```

每 6 秒一对、整夜不止。**信息量在第一对之后就是零**——病因早已定案、修不了、
也不影响使用，剩下的纯是噪音。所以把"同一 errno 只说一次"做成可配置行为。

★ 换句话说：**这是给一个上游 bug 打的降噪补丁，不是对"错误"本身的政策。**
  判据在这里 —— 一旦 WSL 修好，这个配置项应当被**清空**（见 `config.yaml` 的拆除条件：
  #40343 / #41137 关闭且 release note 提到 port/checksum 修复，加上「睡 60s → 连一次」
  ×300 轮 0 命中）。届时若还把 `[110]` 留在配置里，那才是真正的"掩盖问题"。

### 变更

新配置项 `mariadb.connect_error_fold`（**折叠错误列表**），默认 `[110]`。

| 情形 | 行为 |
|------|------|
| errno 在折叠列表、本进程**第一次** | WARNING 一条，并写明"此后同类只记 DEBUG" |
| errno 在折叠列表、已经报过 | **DEBUG**（默认级别不可见 = 静默消化） |
| errno 不在折叠列表 | 保持原噪声闸门（首次 WARNING、后续 INFO） |
| 本次序列里全被折叠 | 连"已恢复"也一起降 DEBUG，避免"静默失败 + 突兀恢复" |
| 7 次尝试全废（放弃） | **仍无条件 ERROR 一条**，并报出其中折叠了几次 |

### 两个实现上的关键点

**① 折叠的是消息里的 OS errno，不是 `exc.errno`。**
mariadb 连接器把 `errno` 填成**连接器层**错误码——连不上/超时一律 `2002`，
真正的 `110` 只出现在消息文本里。照 `.errno` 折叠会变成"折叠所有连接失败"，
等于把 1040/1045 这类**该看**的错误一起吞掉。所以 `_os_errno()` 先从消息里
取 `(\d+)`，取不到才退回 `.errno`。

**② 折叠状态是模块级、不是实例级。**
同一进程里可能有多个 `MariaDB` 实例（server 单例 / cli / omnibus_http 各自 new），
而"这条错误已经告诉过你了"是**进程级**事实——按实例折叠会把同一条消息重复三遍。
占坑用锁包住"查 + 加"，否则并发下两条线程会同时判定自己是第一个。

### 为什么不是彻底静默

降的是 DEBUG 而不是删掉：**信息没丢，只是默认不可见**。
哪天要查"到底还犯不犯、犯了几次"，把 logger 调到 DEBUG 就能看见；
而放弃（真故障）永远 ERROR，不参与折叠。

### 验收

新增 `tests/test_db_fold.py`（6 条，桩替换 `mariadb.connect`，不连库）：
首报一次 → 第二次静默；非折叠 errno 每次都报；空列表 = 关闭折叠；
`.errno=2002` 但消息含 `(110)` 时按 110 折叠；配置规范化与坏值拒绝。
全套 `pytest` 119 passed。

---

## 2026-12-01 — 工具面严格化：首行带签名、未知参数在协议层就拒、缺参数回用法卡

### 起因（两场真实事故，同一个病根）

1. `archive_grep({pattern: "零长度黑条"})` —— 未知键被 MCP SDK **静默丢弃**
   （SDK 的 `ArgModelBase` 默认 `extra='ignore'`），函数拿空 query 继续跑，
   回了一句"query 不能为空"。模型读到的是**业务错误**，不是"你参数名写错了"。
2. `search_docs({tags: [...]})`（memoria）—— `tags` 是**字符串**不是数组；
   第一次漏传 tags 时**成功返回了无关结果**，模型据此断言"KB 里没有原神剧情库"——假否定。

更上游的一层：PTC 呈现下模型**看不到 inputSchema**，只看得到描述首行（按需加载目录
也只取首行 ≤160 字符）。参数面全靠"记"，记错没人纠。

### 改了什么

- **新增 `melquiades/strict.py`**
  · `harden_schema()`：把 SDK 的 `ArgModelBase` 打成 `extra='forbid'` ⇒ 生成的
    inputSchema 带 `additionalProperties: false` ⇒ 写错参数名**在调用前**就被拒。
    必须在 `@mcp.tool` 装饰器执行前调用（参数模型在装饰时生成）。
  · `card(fn, missing=…, note=…, hint=…)`：用法卡渲染器。签名与参数表**从 inspect 现场推导**，
    不手写、不会漂；末尾自动列本 server 的其他工具（"你要的可能就是它们"）。
- **14 个工具**（原 15 个）全部：描述首行改成 `名字(签名)→ 一句话`（≤160 字符）；
  叠上 `@strict.register` 以便兄弟工具列举。
- **5 处极简错误换成用法卡**：`draftpad_write(content)` / `draftpad_amend(text|ids)` /
  `scan_quote(query)` / `archive_grep(query)`。
- **撤掉 `_message_context_text` 的工具注册**：它是内部纯逻辑（第一个参数是 `db`），
  暴露给模型等于要求模型传一个它拿不到的连接对象。公共入口 `message_context` 不动。
- **新增 `tests/test_tool_descriptions.py`**（4 条）：首行带签名且 ≤160、参数 schema 闭合、
  内部辅助不暴露、每个工具都登记过。让这四条靠测试守住，不靠"记得"。

### 为什么不选另外两条路

- **给 SDK 的 error 加包装**：做不到。`model_dump_one_level()` 只遍历 `model_fields`，
  未知键在验证阶段就被丢掉了，**根本到不了工具函数**——所以只能从 schema 层关。
- **每个工具手写一份 usage 字符串**：会漂。签名的唯一真相是 `inspect.signature(fn)`，
  卡里直接渲染它；首行的一致性由测试守。

---

## 2026-12-01（下午）— 弃用 FastMCP，改自建 StrictServer

### 为什么

FastMCP 在调用函数前完成校验，且没有"校验失败返回什么"的钩子，于是模型看到的是：

```
1 validation error for archive_grepArguments
bogus
  Extra inputs are not permitted [type=extra_forbidden, ...]
    For further information visit https://errors.pydantic.dev/2.13/v/extra_forbidden
```

**它不知道正确用法是什么**，而这正是它唯一需要的信息。

### 改了什么

- **新增 `melquiades/strict_server.py`**：保留 `@mcp.tool(description=...)` 写法，
  自己握 `list_tools`/`call_tool`：schema 由签名生成；调用前校验未知键/缺必填/空串/类型；
  错误渲染成**用法卡**（完整用法 + 参数表 + 兄弟工具）。
- **`_REQUIRED` 语义必填表**：本 server 的参数为了兼容性好都写了默认值
  （`query=""`、`limit=5`），`inspect.signature` 判不出必填 ⇒ 用表显式声明。
  例：`archive_grep(query="")` 以前会一路跑到 SQL 层返回"未命中"，现在直接回用法卡。
  注意 `archive_fetch` **不在表里**（record_id / guid 二选一，标必填会误伤 guid 路径）。
- 入口 `mcp.run()` → `stdio_server()` 循环（HTTP bridge 与 scheduler 的启动/收尾不变）。
- `strict.py` 保留（用法卡仍用它列举兄弟工具），但 `harden_schema()` 不再需要
  —— 参数模型不再经过 SDK。

### 实测（真 stdio 握手，不是进程内单测）

| 调用 | 改前 | 改后 |
|---|---|---|
| `archive_grep({})` | 空 query 一路跑到 SQL，返回"未命中" | **用法卡**（缺少 query） |
| `archive_grep({query:""})` | 同上 | **用法卡** |
| `archive_grep({query:"x", bogus:1})` | pydantic `extra_forbidden` | **用法卡**（多余 bogus） |

---

## 2026-11-28 — 原话/引文路（`scan_quote`）+ 检索域改用 `in_session` / `my_session`

### 起因

用户让「倒序在 session-9ec27135 里搜这句话，读读附近的讨论」。四个查询全落空：

| # | 动作 | 返回 | 真实情况 |
|---|---|---|---|
| ① | `archive_grep(session=…, query=整句)` | 未命中 + 提示「先换词族」 | 目标**不在它的检索域里** |
| ② | 照提示换词族 ×3 | 3 / 6 / 6 条 | 全是别处的同词异义内容 |
| ③ | 读 `session_projcache/sessions/*.json` | 0.5 MB，0 命中 | **诱饵**：它不是会话日志 |
| ④ | `zstd -dc … | grep` | 一次命中 seq 4283 | 正解 |

真相：引文在**未压缩的尾部**（seq 4278 / 4282 / 4283），而该会话只有 1 段压缩档案
（id=932，遮蔽 548 条，seq 1323..3831）⇒ **覆盖率 548/4708 = 11.6%**。

### 五条机制（都给得出数字）

1. **覆盖率不披露**：消息写「1 段并集 548 条」，读起来像「整场 548 条 / 都搜了」。
   数字对、含义错 —— 于是「0 命中」被读成「词不对」。
2. **引文与排序路不匹配**：整句切 14 个 unigram/bigram ⇒ NL 全文命中 **27,158 条**
   （占库 9.2%）⇒ 目标 **第 221 名**；每路只取 `limit`=5 ⇒ 永远进不了候选池。
   做过的对照：排除本会话后仍第 203 名；`in_context=demote` 只在**池内**重排，救不了池外。
3. **逐字子串也会 0 命中**：原文「说是原神剧情**，对，**说是拉美革命历史**，更对**」，
   而查询丢了两个逗号 ⇒ 不做标点归一就没有精确通道。
4. **参数同名反义**：`archive_grep(session=)` 指「搜哪一场」，
   `search_OMNIA(session=)` 指「我是谁」。用户话术「在 session-X 里搜」必然踩错。
   实测代价：把目标会话传成 `session=` ⇒ 它的命中被标「已在你上文里」并**后置**。
5. **诱饵文件**：`storages/session_projcache/sessions/session-<uuid>.json` 名字几乎等于
   「会话文件」，却不含 message 正文。

### 改了什么

- **新增 `melquiades/quote.py` + 工具 `scan_quote`**：字符级扫描，不经分词、不经排序、
  不查库。做法是把**查询**编译成「字间允许标点」的正则（`[\W_]*` 连接各字），
  而不是把原文归一 —— 后者要重写 1.7 GB 文本。
  实测：全库 255 文件 / 610,155 行 / **1,744.9 MB 原文 / 5.2 秒**；指定会话 **57 ms**。
  同一查询命中 3 场会话，目标 seq 4278/4282/4283 全在。
- **`search_OMNIA`：删 `session`，改双参数 `in_session` / `my_session`**（用户拍板「真删，
  不留墓碑」）。`in_session` = 要找哪一场（只在 messages 源生效），`my_session` = 我是谁
  （只喂「在窗口」判定）。
  - 侧表路（`dsh_message_fts` 没有 session_id）带会话限定时必须 **JOIN 主表**：
    「先取 top-k 再过滤」等于把限定变成掷骰子。实测限定到该场后目标 **第 1~2 名**
    （全库时第 221 名）。
  - 会话 id 支持**前缀**（`9ec27135`）：库里是 44 字符，精确匹配会把前缀变成假否定。
    同一修法也补到 `_shadowed_seqs()`（原先前缀 ⇒ 空遮蔽集 ⇒ 整场被判「在窗口内」）。
  - 新增 `session_staleness_note()`：`my_session` 指向的会话最后一条消息早于 90 分钟 ⇒
    在结果前**明说**「这多半不是你自己，请改传 in_session」。判断不出就不出声。
- **`archive_grep` 未命中必带覆盖率诊断**：「共 N 条事件 / 档案覆盖 M 条（x%）/ 实际 seq 跨度 /
  其余 K 条在域外」，并把「换词族」降为**最后**一条提示。
- **`harvest/runner.py`**：抽出模块级 `discover_session_logs()`，收割器与 `scan_quote` 共用
  同一份枚举（含代数选择规则）。抄第二份 = 两份真相，症状是「某条路永远找不到新会话」。

### 测试

- `tests/test_quote.py`（14 条）：标点归一、变音字母不许被当间隙、最短长度必须**报错**、
  跨标点命中、不许跨内容字命中、多帧日志读全文、按场限流。
- `tests/test_in_context.py`（14 条）：参数名契约（**没有** `session`）、`my_session` 只标
  自己那一场、`in_session` 只在 messages 生效、前缀归一、带限定必须 JOIN、staleness 判据。
  此前这条口径**零测试覆盖**（包括它上线那次）。

### 重启后实测发现的三处问题（同日补丁）

工具上线后按真实案例复跑，暴露出三个「只在默认参数下才出现」的毛病：

1. **本场把名额吃满（收集层没限流）**。`per_session` 原本只作用于显示，而 `limit`
   在**收集阶段**就截断了 —— 全库搜 12 条，12 条全来自当前这场（它包含刚才 debug
   写下的引文），目标会话 9ec27135 一条都没显示。
   ⇒ `per_session` 下沉到收集层（`scan_logs(per_source=…)`），每场最多收 N 条；
   `scan_quote` 加 `my_session`，把本场**排最后**并标「（本场）」。
   实测同一次全库扫描：从「1 场 12 条」变成「3 场 6 条」，目标场排第 2。
2. **`in_session` + `limit=5` 仍取不到**。域小了但融合排名没变：整句查询在目标场内
   排第 7~8 名，而每路只取 `limit` 条。⇒ 限定到一场时给每路取数下限
   `IN_SESSION_FETCH_FLOOR = 20`（域小，多取几乎不花钱）。
3. **旧参数 `session=` 被客户端静默丢弃**。实测 `search_OMNIA(session=…)` 既不报错
   也不生效 —— 于是「以为限定了一场，其实搜了全库」，结果看起来完全正常。
   ⇒ 保留同名参数作为**防呆线**：传了就立刻 ERROR 并指路。这不是兼容别名，
   它永远不会静默做旧的事。

顺带：片段改为从**事件正文**取（`event_full_text`），不再从 jsonl 原始行截
—— 原先命中点周围常是未转义的结构噪声，读起来还要自己做减法。

**第二轮验证（同一晚，用户重启后）又抓到两条「限定只覆盖了一部分」：**

4. **向量路漏了侧表分支**。messages 的向量列已搬到窄表 `dsh_message_vec`，
   而限定只加在主表那一支 ⇒ 其余路都限定住了，只有向量路还在搜全库。
   症状比空手更坏：结果「看起来有点相关」，但全来自别的会话。
   ⇒ 侧表分支同样 JOIN 主表。测试：`test_vec_side_table_with_in_session_joins_main_table`。
5. **压缩摘要没被限定**。`in_session` 原本只作用 messages，于是 top-5 被**别的会话的**
   压缩摘要顶上。而 `dsh_compaction.dsh_session` 本来就是会话维度（裸 uuid，36 字符，
   与 `messages.session_id` 的 44 字符带前缀不同）⇒ 两个源各写各的条件。
   `draftpad` **刻意不限定**（跨会话知识账本，按会话过滤会把你早就写过的那条筛掉），
   并在返回的 note 里写明「本次限定到哪些源」。

修完实测：`search_OMNIA(query=整句, in_session="9ec27135")`（**默认 limit=5**）的
前两名就是 seq 4283 / 4282 —— 正是本次事故里「怎么都捞不到」的那两条。

### 案例全文与复算入口

> `用户笔记/检索/2026-11-28-引文查询-覆盖率与限定漂移.md`

- 复算脚本：`tools/replay/probe_quote_recall.py`（只读，一次算完四个数：
  档案覆盖率 / 整句的候选规模与目标名次 / 限定后的名次 / 扫描命中与耗时）。
- 实测（2026-11-28 22:37）：覆盖率 548/4709 = 11.6%、候选 27,307、目标第 280 名、
  限定后第 7 名、扫描单场 60 ms / 全库 5,369 ms。

### reasoning 算不算「原文」—— **已拍板：不算（A）**

`event_full_text` 只收 `text` 键，不收 `reasoning` 键。后果：只在推理里出现过的内容，
`archive_grep` / `archive_fetch` 都够不到（本次案例的 seq 4283 正是如此）。

**用户裁定（2026-11-28）：保持现状 —— 原文 = 正文；reasoning 只在扫描路径可见。**
理由（三个选项里选了最保守那个）：并进去等于改「原文」的定义，`archive_fetch` 的
输出会成倍变长，而推理不是档案要陈列的东西。

落地方式：

- `event_full_text(ev, include_reasoning=False)` —— **开关默认关闭**，口径不漂移；
  `tests/test_extract_contract.py::test_event_full_text_reasoning_is_opt_in` 钉住它。
- **只有 `scan_quote` 取片段时传 True**（扫描/展示用途）。于是「只出现在推理里的引文」
  在 `scan_quote` 里展示为干净正文，在 `archive_fetch` 里仍然够不到 —— 这是有意的分工。

**残留（不再动）**：`agent/inbox/spliced` 事件不在 `event_full_text` 的类型白名单里，
所以该类命中（如 seq 4278）的片段仍退回未清洗的原始行。它与同内容的 `user/message`
事件重复，功能上不缺东西，只是难看。

### 没做（留给下一轮）

- `scan_quote` 只扫当前 live domus；旧 domus 与 `backups/` 是导出副本，刻意不扫
  （两份真相）。需要时再说，不加开关就不加。
- 字符级 trigram 索引（`TODO-SEARCH-NEXT` #2）：本次证明**扫描已经够快**，先别建索引。

## 2026-11-10 — 段级找回：跨段并查 + 段明细 + 「在窗口」口径

### 起因

一次真实失效：长会话被压缩 4 次，用户在 t195 问「之前聊过为什么拉丁贵族控制教会会遭反弹」，
agent 连查三次全空，最后靠解压原始日志 `grep` 才找到。真相是内容在 `seq 5550/5551/5553`，
属于第 3 段（id=865），而它查的是第 2 段（id=864）——**一个字的差别**。
更隐蔽的一层：检索库把**当前上下文窗口**里的内容也建了索引，于是「越讨论某词越搜不到它的历史」。

> 案例全文与取证数字：`用户笔记/检索/2026-11-10-压缩找回-段边界失效与在窗口污染.md`
> 决策：DESIGN.md「已拍板（2026-11-10 · 段边界与「在窗口」口径）」#32–#35

### 改了什么

- **`omnibus.py`**：`OmnibusHit.in_context` + `_shadowed_seqs()` / `_mark_in_context()`；
  `search()` 增 `session` / `in_context` 两个参数（off / mark / **demote 默认** / exclude）。
  exclude 排空时**回退并明说**，绝不静默交空。messages 源 select 补 `seq`（判定依据）。
- **`server.py`**：
  - `archive_grep(record_id, query, limit, session)`——`session` 给定时跨该会话全部段并查、
    命中标注 `[段 N]`；未命中时列出兄弟段并声明「只代表这一段没有」，并提示换词族。
  - 新增 `archive_list(session)`：段明细（id/turn/遮蔽数/**真实 seq 跨度**/摘要首句）。
  - `search_OMNIA(session, in_context)` 透传；工具描述写清「你的会话 id 在 system prompt 里」。
  - 措辞修正：`archive_expand` 的「位置跨度」标明 **不是 seq 区间**；`archive_find` 明说
    「摘要是整场累计梗概，不能回答是哪一段」。
- **`tools/replay/replay_segment_recall.py`**（新）：金标重放，12 项断言。

### 实测（2026-11-10 18:15）

```
③ archive_list  → 4 段，865 同时报出 seq 5083..7049 与 surface 5661..6545
① archive_grep(session=f25a9bc0, 诺曼) → 命中 7 条，金标 5550/5551/5553 全中且标「段 865」
① archive_grep(record_id=864, 诺曼)      → 未命中 + 列出其余 3 段 + 「只代表这一段」
④ 不传 session：top-4 全是当前会话 60 秒前的自述（污染复现）
④ 传 session+demote：当前会话 8 条后置，前 4 名全部换成别的会话
13/13 PASS
```

### 已知限制

- 维护标记（`maintenance.enabled`）**只在进程启动时读取**：改配置不会停掉已在跑的收割器，
  必须重启 MCP 才生效。本次已实测确认（代码里 `_harvest_allowed()` 读 `self._runner._cfg`）。
- `in_context` 的 seq 比对未带 `source_gens`：跨代际（v3→v4 重编号）会有误判窗口，
  目前靠「当前会话通常只有一代」兜住，属已知欠债。

---

## 2026-11-08 — 开发工具：`pyrightconfig.json`（语义导航 + 类型边界）

### 起因

改检索 / 分表这类跨模块工作时，`grep` 只能给字符串命中。「这个函数还有谁在调」
「`get_db` 定义在哪」在 `core/` 那串依赖链上全靠文本搜索，容易漏也容易误判。
加一份 pyright 配置，让编辑器 / agent 能走 `findReferences` / `goToDefinition`，
把「查」从猜变成问。

### 改了什么

- 新增 `pyrightconfig.json`：`include` = `melquiades/` `tools/` `tests/` `download_models.py`；
  `exclude` = `_backup/` `plugins/` `logs/`；`typeCheckingMode: off` —— **只要导航，不接管类型检查**，
  免得给一个跑得好好的仓塞进几百条无关报错。
- `venv` 钉 `<venv-dir>`：启动器 `mcp服务.toml` 里 `vpy = ${va}/bin/python3`、
  `va = ${home}/ai-services`，服务本就跑在这个 venv 上。**类型检查与运行时必须指同一解释器**，
  否则会出现「编辑器说有、跑起来说没装」。
- `.gitignore` 加 `.pyright/`（防御性：当前实测未生成该目录）。

### 实测

`pyright --outputjson`：**102 个文件 / 0 error / 1 warning / 6.3 s**。
唯一 warning 是 `melquiades/cli.py:183` 的注解用了 `Any`；该文件第 14 行有
`from __future__ import annotations`，注解不求值 ⇒ 不是运行时错误，**未改代码**。

### 性质

纯开发期工具，不影响运行；随下次更新一并发布。

---

## 2026-11-07（夜）— 自造词检索：短语路 + 重排接入统一检索

### 起因

A1–A8 收口后仍有两类失败：查「地球化学」出来一堆杂烩（6/20）、查「Bartlett 是不是 化学家」捞不到（第 15）。
用户点明这是主场景：**这个工具大部分时间在找自造词**。

拆开是三件事，不是两件（详见 `用户笔记/检索/2026-11-07-自造词检索-短语约束与稀有词实测.md`）：

| | 现象 | 库里有没有 | 手段 |
|---|---|---|---|
| T1 边界歧义 | 地球化学 / 真空层 | **有** | 短语 / 位置约束 |
| T2 稀有词被淹 | Bartlett / 硅基生命 | **有** | 低频词必选 |
| T3 真 OOV | 库里根本没有 | 没有 | 子词 / 语义路（向量路已在做） |

⇒ 扩词表、继续调停词表对 T1/T2 **无效**：自造词不在任何词表里，只存在于字符串里。

### 改了什么（档 1 + 档 3；档 2 进待办）

| 档 | 改动 | 文件 |
|---|---|---|
| **1** | 新增**短语路** `_phrase`：查询表达式包双引号走 BOOLEAN MODE，靠 bigram 相邻 = 精确子串。只在 token 数 ≤ `PHRASE_MAX_TOKENS`(3) 且源为 messages 时挂，权重 **0.90** | `omnibus.py` |
| **3** | 统一检索接入**跨编码器重排**（`Reranker` 早已存在，一直只服务草稿纸/压缩档案）。池 30，失败**显式降级**并写进 notes | `omnibus.py` |
| 附带 | `search()` 新增 `rerank` 参数（None=跟随配置）；stats 新增 `rerank` | `omnibus.py` |
| 新增 | `tools/extract_replay_calls.py` + `tools/bench/replay_golden.json`：从 12 个会话导出抽**当年真实的回查调用**当考核标准（脱敏内置） | `tools/` |
| 新增 | `bench_search.py --replay`：按**当年调用的那条路**重放（草稿纸走 Retriever.find，跨源走 omnibus） | `tools/` |

### 实测

| 基准 | 改造前 | 短语路 | 短语路 + 重排 |
|---|---|---|---|
| precision@20（25 个含停词字的词） | 36.2%（vector+fulltext） | **96.6%** | — |
| 金标 12 条 @5 / @10 / MRR | 9 / 9 / 0.653 | 10 / 10 / 0.800 | **11 / 12 / 0.931** |
| 重放 40 条 recall@20 / 命中率 | 0.367 / 92.5% | 0.367 / 92.5% | **0.472 / 95.0%** |
| 单次查询耗时 | 260–600 ms | +0–30 ms | +200–620 ms |

两条老失败项：`硅基生命` 第 28 → **第 6**；`Bartlett 是不是 化学家` 第 15 → **第 1**。

### 边界（写进代码注释，别把短语当万能药）

短语路的粒度是 **token 序列**，不是字符：`melquiades harvest` 34 ms 命中（索引里两 token 相邻），
但 **token 内子串** `ck_ub` **永远 0 命中** —— 那只有 LIKE（1.1–1.4 s）或字符级 trigram 索引能解，属下一版。

### 顺手纠正一条错引

早先记录里的「substring-match density, Clarke & Smucker 2026, arXiv 2608.02751」——该 ID 现在解析为
《Search, Inspect, Fetch: Exploiting Structure-Aware Boolean Retrieval for Deep-Search Agents》，不是那篇。

---

## 2026-11-07（晚）— 检索同源缺陷 A1–A8 收口：停词不再切字符，改成过滤 token

### 起因

memoria 分表那轮把「搜不出来」拆成七个机制；跨项目清单 `TODO-SEARCH-AUDIT.md` 断言
本仓是同一套 CJK 口径、大概率同款。逐条实测后：**A1/A2/A3/A4/A5 成立，A6/A7/A8 不成立**
（A6 已闭，A7/A8 无同款）。

### 改了什么

| 项 | 改动 | 文件 |
|---|---|---|
| **A2** | 查询侧废掉 `split_by_stopwords`（子串替换，会改 token 边界），改与索引侧共用 `iter_chunks`；停词只做 **token 相等过滤** | `tokenizer.py` |
| A2 附 | 跨词边界噪声仍在**多字**停词上抑制（标死其覆盖的字位，不让 bigram 跨它拼接）—— 保留旧实现的初衷，去掉它的伤害 | `tokenizer.py` |
| **A1** | 单字停词 49 → 9（的了吗呢吧啊呀哦嗯），其余 40 个是高频构词成分 | `config.py` |
| **A3** | `search()` 的 stats 增加 `query_terms`（kept / pruned / retried_unpruned）；剪枝数 ≥ 留下数时打 WARNING | `omnibus.py` |
| **A4** | 全文路剪枝后 0 命中 ⇒ 用**未剪**表达式再打一次，仍 0 才算空 | `omnibus.py` |
| **A5** | LIKE 兜底从「每次查询都跑」改成「全文全空时才跑」 | `omnibus.py` |
| 新增 | `tools/bench_search.py` + `tools/bench/golden.json`（12 条金标，目标会话由词反查） | `tools/` |
| 新增 | 6 条 A1/A2 不变量测试 | `tests/test_tokenizer.py` |

### 实测（同一把尺子；`--legacy` 复刻改造前口径）

| 基准 | legacy | current |
|---|---|---|
| precision@20（25 个「词里含停词字」的词） | **44.7%**（219/490） | **93.2%**（466/500） |
| 12 条金标 @5 / @10 / @20 / MRR | 9 / 9 / 10 / 0.653 | 9 / 9 / 10 / 0.653 |
| 12 条金标平均耗时 | 774 ms | **261 ms** |

precision 那一列是这次真正的病：查「归还」「心得」「地球化学」时旧口径 top-20 **一条都不含该词**
（查询被切成单字「归」「心」「球化 化学」）。金标那 12 条的关键词都不含停词字，所以名次不动——
**这不是「没效果」，是那把尺子对这次改动免疫**（DESIGN #30 记了这个教训）。

### 顺手纠了几处口径（文档写错的地方）

- **A1 单字数**：文档写 62，实测 **49**（117 条停词里）。
- **A8 复跑 SQL**：侧表主键是 `guid` 不是 `id`，照文档敲 `v.id = m.id` 直接 `Unknown column`。
- **A2 验收判据**：`query_token ⊆ index_token` **测不出这个 bug**（切碎后退化成单字，
  单字本来就在索引里）；真判据是「真词必须产出自己的 bigram」。
- **A5 触发判据**：文档写「全文 + 向量都空」，但**向量路没有阈值**，任何查询都能返回 top-k
  ⇒ 按原判据 LIKE 永远不可达，等于把唯一能捞「标识符片段 / 路径子串」的路静默删掉。
  改成「全文全空」：实测缺席查询 190 ms → 2.9 s（只在这种查询上付这笔钱）。

### 遗留

- **维护标志正挂着**（`maintenance.enabled=true`，本次改造窗口）。清标志 + 重启 MCP 才生效。
- 仍失败的 2 条金标（`硅基生命` 第 28、`Bartlett 是不是 化学家` 第 15）与停词无关，
  是 OR 语义下高频词淹没稀有词——属排序问题，留给下一轮。

---

## 2026-11-07 — dsh_message 整表重建 + 垂直分表：把「打捞不出来」拆成七个机制逐个治

### 起因

侧边栏统一检索捞不到旧会话内容（`session-35e1830e`）。
调研后发现**不是单一 bug，是七个机制叠在一起**，每一个单独看都像「没搜到」：

| # | 机制 | 实测 |
|---|---|---|
| ① | 每路只取 5 条，而结果里 58% 是重复行 | 40,218 个重复组 / 120,281 行 |
| ② | NL 查询被拼成 AND bigram，退化成「全词都命中才算」 | `等离子体生命算不算生命` → 2 条，目标 0 条 |
| ③ | 当前会话自己污染结果 | `等离子生命` → 当前会话第 1、目标第 2 |
| ④ | 会话正文**没有向量路**（列存在，33,993/206,163 已嵌，但无 VECTOR 索引） | — |
| ⑤ | LIKE 路 `ORDER BY guid DESC` = 随机序 | — |
| ⑥ | 没有工作区/标题维度，结果只有裸 session_id | — |
| ⑦ | 静默降级：3 条路 `except → return []` 却报 `ok:true` | — |

### 治了什么

**分词口径（v2）**：旧正则 `([CJK]+)|(\w+)` 会把「拉丁/数字紧邻汉字」整段吞掉
（`X射线等离子体` → 一个 token）。39,409 行（19.1%）受影响。
新 `tokenize_cjk_ub_v2` 先按字符类切块再各自处理；12 类语料实测——俄文/希腊文/
变音拉丁/全角标点/emoji/天城文/标识符**行为完全不变**，只有四类「吞汉字」变好。
另有 75 行是 2026-10-25 前的旧正则遗留（`Muérdago` → `Mu`+`rdago`，é 被丢），一并归零。

**查询侧改 NATURAL LANGUAGE MODE**：12 条金标实测，目标会话进前 50 从 3/8 → **12/12**，
中位排名 4.5，61 ms。我们只负责「按停止词切块 + 丢 unigram」，排序交给引擎的 BM25。
⚠️ **禁止与 AND 路融合**（含 RRF）——三种融合都把中位排名从 4.5 拉到 7~8。

**事件白名单**：`user/message` / `assistant/message` / `tool/result` / `tool/call` /
`tool/ptc-dispatch`。丢掉 `agent/inbox/spliced`（12,220 行，99.9% 与同会话 `user/message`
逐字相同）、`system/message`（含 44,883 字符系统提示词）、`compaction/summary`（压缩源已单独收）。
**用白名单不用黑名单**：DSH 升级新增的控制面事件会「默认自己漏进来」，症状沉默且延迟发作。

**向量路**：重建后 `dsh_message` 有了 VECTOR 索引。
实测（12 条金标，top-20）：关 1/12 → **开 5/12**，MRR 0.038 → 0.243，耗时不变。

**LIKE 退出排序**：它没有相关性信号（布尔子串匹配全等），原先固定 `score=1.0` 会挤掉
BM25/向量命中。改为固定 0.05 的补充集。保留理由不是 collation（实测 LIKE 与 FULLTEXT
**都**折叠重音/大小写），而是**词内子串**（`v30`、`13228v3`）和脏 tokenized 兜底。

**降级上报**：三路改为逐路捕获，失败进 `stats.degraded_routes` 并在 notes 里点名。
吞掉的表现是「0 命中 + ok:true」，比崩溃恶劣得多。

**去重后下限**：去重后不足 limit 时按 ×4 加深取数重跑一次；0 命中不重跑（加深必然是 0，
白白把 LIKE 的全表扫跑两遍）。上限改为 源×路×limit 且**同分不截**。

**工作区维度**：新增 `session_meta.py`，从 `workspace.json`（全量，3 ms 映射 170 会话）+
`session_projcache`（懒加载标题，4–22 ms）。检索结果带「工作区 › 会话标题」，
支持 boost（×1.25，默认）/ filter / off 三态。

### 垂直分表（本次的架构改动）

审计发现 `dsh_message` 4.14 GB 里：`embedding` 807 MB（**只有 16.5% 行有真向量，
其余 17 万行各存 4 KB 零**）、`body_tokenized` 719 MB、`body` 445 MB。

拆成三张表后：

| 表 | 体积 | 内容 |
|---|---|---|
| `dsh_message` | 3,817 → **748 MB** | 元数据 + `body` |
| `dsh_message_fts` | 932 MB | `body_tokenized` + FULLTEXT |
| `dsh_message_vec` | ~163 MB | 向量，**只存已嵌的 40,698 行** |

**分表后检索反而更好**（@5 5→9，MRR 0.243→0.336，836→674 ms）：
主表的 VECTOR 索引里塞着 151,215 条完全相同的零向量，HNSW 图被污染；
侧表只有真向量，图是干净的。**「只存已嵌的行」不只是省空间，它是质量修复。**

### 顺带修的既存 bug

`insert_messages` 的 VALUES **错位一位**：`is_shadowed` 位写的是字面量 `0`，
`is_index` 位吃掉了一个 `?` ⇒ 遮蔽标记全落进 `is_index`，`is_shadowed` 20 万行恒为 0。
实测：含 `░` 的 1,750 行全部 `is_shadowed=0 / is_index=1`，数量完全吻合。
`compaction_v2.py` 里早就记着「实测 4/4 样本该列全为 0」——**症状有人记了，病根没人找**。

### 否决的两个方案（有数据）

- **按源归一化**：MRR 0.225 → 0.087。除以源内最高分等于把各源第一名拉平，
  而权重本来已经表达过偏好——重复施加，把权重信息抹掉。代码已删（不留开关）。
- **提高 fulltext 权重**：@5 在 0.40–0.65 完全平坦，@20 非单调抖动，MRR 单调下降。
  第一轮扫到「0.70 → 11/12」差点写进结论，细扫同档只有 9/12 —— **12 条样本 ±2 是噪声**。

### 工具

`tools/rebuild_dsh_message.py`（整表重建，可续跑）、`tools/split_tables.py`（垂直分表）、
`tools/finish_rebuild.py`（盯进度 + 自动验算切换）、`tools/watch_progress.py`（长 SQL 进度）、
`tools/run_rebuild.cmd`（Windows 侧启动器）。

## 2026-10-31 — 110 排查的否证记录：offload 不可行，只剩等微软

**这一条不记"改了什么"，只记"试过什么、为什么没用"。**
留它的唯一目的：让下一个人（很可能还是我）不必再花一个晚上重复这三个实验。

### 否证一：随机 SYN 丢包（09-22 的原始结论）

把 5% 失败率反推成单包丢包率：p⁴ = 0.05 ⇒ **p = 0.473**。loopback 上不可能。
模型自相矛盾，作废。真正机制见 2026-10-30 条目（relay 改错端口）。

### 否证二：端口耗尽 / TIME_WAIT

- 症状不匹配：端口耗尽是 `EADDRNOTAVAIL(99)`「Cannot assign requested address」，
  不是 `ETIMEDOUT(110)`。
- 水位不匹配：对 9002 的 TIME_WAIT 峰值 660 / 临时端口池 4096 = **16%**。
- 已有缓解：`tcp_tw_reuse=2` 在 loopback 上允许复用。
- 顺带否掉的传闻：Windows 动态端口范围异常 —— 实测 `netsh int ipv4 show dynamicport tcp`
  = `49152 + 16384`，默认值。

### 否证三：checksum offload（2026-10-30 20:42 → 10-31 06:23，约 9.7 小时）

```
sudo ethtool -K loopback0 tx off        # 假设：relay 对"推迟计算"的校验和补算错位置
```

| 窗口 | 事件 / harvest 圈 | 比例 |
|---|---|---|
| 改前基线 | 47 / 268 | 17.5% |
| 改后 9.7h | **55 / 172** | **32%** |

**无改善**；改后第一次失败在 `20:43:37`，距改动仅 37 秒。已回滚
（`ethtool -K loopback0 tx on`），连通性复查 OK，系统无残留。

**为什么这个假设从一开始就不该被指望**（方向性错误，记下来以免重犯）：

`#40343` 的抓包里 **SYN 发出去时端口是对的**（41264），**回来时才错**（指到 36677）。
⇒ 病灶在**返回路径**，与 WSL 的发送侧无关，关 tx offload 命中不了。
而 `#41137` 的「端口值 = 从 TCP 头前 14 字节起算的校验和」说明是**生成侧**把校验和
写到了错偏移 ⇒ **接收侧（rx offload）怎么设都算不回来，故 rx off 也不必试。**

### 顺带测清的结构事实：失败成「坏窗」，不是均匀分布

整夜 **136 次事件 / 65 个坏窗**：多数坏窗只 1 次（≈6s 后自己恢复）；
最长一窗 `04:20:00` 起**连续 10 次 ≈ 60 秒**，那一分钟里每条连接都失败。

三条推论（其中两条推翻了 10-30 条目里的说法）：

1. **A 的收益集中在"孤立命中"**：命中一次省 25s（30s→6s）。
   但**长窗下超时长短等价**——都卡到窗口结束为止。
   故 10-30 条目里"一夜省下 22 分钟"的说法**粗糙，作废**。
2. **保活（D）划掉**：坏窗内每条连接都失败，保活只会多刷日志。
   它只对"空闲导致映射失效"的模型有效，而那个模型不成立。
3. **`DB 连接连续失败` 整夜 0 条**：7 次尝试从未抽空，`connect_retry_budget_sec=60` 够用。

### 连带作废的其他路线

- **B（mysqld bind LAN 地址绕开 relay）**：用户口径是"一旦暴露就按公网服务器精神防御"，
  而当前 `ssl_cert=NULL`（TLS 根本没证书）、`local_infile=1`、单账号全库读写——
  为少几条 110 去配齐这一整套，性价比不成立。且 mirrored 下发夹流量的源地址
  就是宿主机自己，防火墙无法区分"来自 WSL"与"来自局域网邻居"，最小暴露表达不出来。
- **切回 NAT**：mirrored 是刚需（大量服务在 WSL↔Windows 边界上来回），出局。
- **C（MariaDB 搬进 WSL）**：9p 文件性能 / VHDX 膨胀，且已有 20~30GB 生产数据，否决。
- **"localhost 域名 + 动态解析"**：能让 NAT 重新可行从而根除，但它引入一个必须永活的
  服务发现层——为 6 秒的偶发卡顿新增一个单点故障，账不成立。

### 结论

能做的都做完了，**剩下的只有等微软修**。拆除条件见 `config.yaml` 同段注释
（#40343 或 #41137 关闭 + 「睡 60s → 连一次」×300 轮 0 命中）。
6 秒的偶发卡顿全部发生在后台 harvest 线程，不影响交互。

---

## 2026-10-30 — 删除旧连接实现（db.py / search.py），并把连接重试改成「短超时 + 多尝试」

### 动机

两条线，其实是同一件事的两面：**把"遗留"和"照旧"都清掉**。

1. **旧实现真的没人用了**。`db.py` 是铁律一之前的连接池版本（614 行，`class Database`），
   `search.py` 的存在意义就是消费它（`Searcher.__init__(db: "Database")` 还留着一个
   指向已死类的字符串注解）。全仓核查：无 `import`、无 `importlib`/`__import__`
   动态加载、无字符串形式的模块名引用。DESIGN.md 早就拍板"去池化"、IMPLEMENTATION.md
   也记着"属遗留"，但文件一直躺在包里——**记录写了不等于执行了**。
2. **旧超时标定是错的**。09-22 的结论把 `Can't connect to server on '127.0.0.1' (110)`
   判成"偶发 SYN 丢包"，于是把 `connect_timeout` 从 10 提到 30 来"容忍"。
   实际病因是 WSL2 mirrored 的策略路由——127/8 的 TCP/UDP 被拽出 `lo` 走 Windows
   侧 loopback relay，relay 偶发改错端口（microsoft/WSL#40343、#41137、#10855，均 open）。
   于是 SYN 的重传**被同样地改错**，必然吃满整个闸门；下一次连接换端口才通。

### 变更

**1. 删除死代码**
- `melquiades/db.py`（614 行，连接池）、`melquiades/search.py`（只消费前者）
- `README.md` 目录树、`IMPLEMENTATION.md` 待办 #7、`DESIGN.md` 决策记录同步标注

**2. 重试参数重标定（配置 + 默认值）**

| 参数 | 旧 | 新 |
|---|---|---|
| `connect_timeout` | 30 | 5 |
| `connect_retries` | 3 | 6（共 7 次尝试） |
| `connect_retry_budget_sec` | 45 | 60 |

依据：`web.log` 里 792 次失败**全部**是"第 1/4 次、已耗时 30.0s"（重试一次必成），
而黑洞窗口按**挂钟时间**关闭（15:37:48 失败 / 15:37:49 成功）——等得久买不到成功率，
只买到痛苦。短超时把单次卡顿从 30s 压到 5s 级，靠次数覆盖同一窗口。

**3. 修掉"预算不是硬上限"**：旧实现只在退避**前**查预算，30s×4 实测跑到 61s，
而配置声明是 45s。现在每次尝试前按剩余预算裁剪单次 `connect_timeout`。

**4. 噪声闸门**：首次失败 WARNING、后续降 INFO、最终连上补一条
`DB 连接已恢复（此前失败 N 次，累计 Xs）`——短超时下一个窗口会连出好几条相同告警，
不压的话比原来更吵。

**5. 顺手改掉一处失真的注释**：`tools/replay/conn_forensics.py` 的 `SLOW_SEC`
原写着"与 MariaDB 配置 connect_timeout=10 同源"，早已不是那个值，也不再需要同源。

### 验收

`tools/replay/verify_db_retry.py` 六条全 PASS，新增第 ⑥ 条为预算硬上限的回归锁
（budget=8s + timeout=5s × 7 次，实测 7.01s 停在预算内）。

### 拆除条件（别半年后又来重查一遍为什么是 5 而不是 30）

**两条都满足**才动这组参数：

1. `microsoft/WSL#40343` 或 `#41137` **关闭**，且 release note 提到 loopback 的
   port / checksum 修复。升级 WSL 后**先看这两条的 state，别只看版本号**——
   本机 WSL 3.0.3.0 时它们全 open，且 2026-10-24 还有人开同类新 issue。
2. 跑一次「睡 60s → 连一次」×300 轮，**0 次命中**。
   ⚠️ 连打不睡是另一个 regime：100 次连打对 `127.0.0.1:9999` 与
   `192.168.10.229:9999` 都是 100% 立刻 RST，**测不出任何东西**。

两条都成立 → 可把 `connect_timeout` 调回 15~30 并摘掉 `dbcore` 的噪声闸门。
只成立 ① → 留参数（可能还有别的黑洞）；只成立 ② → 留参数（可能只是运气）。

### 上线后首批实测（2026-10-30 20:19，重启加载新代码）

```
20:19:43 WARNING  DB 连接失败（第 1/7 次，单次上限 5s，累计 5.0s），1.0s 后重试：(110)
20:19:44 WARNING  DB 连接已恢复（此前失败 1 次，累计 6.0s）
20:19:49 WARNING  DB 连接失败（第 1/7 次，单次上限 5s，累计 5.0s），1.0s 后重试：(110)
20:19:50 WARNING  DB 连接已恢复（此前失败 1 次，累计 6.0s）
```

单次事件 **30s → 6.0s**，`DB 连接连续失败` 0 条。

> **2026-10-31 修正**：本节曾据此断言"中招按连接发生、**不是**持续窗口"。
> 整夜数据推翻了这个二选一——**两种形态都有**：既有孤立命中，也有持续 60 秒的坏窗
> （`04:20:00` 起连续 10 次失败）内每条都失败。结论（短超时 + 多尝试最优）不变，
> 但"坏窗内超时长短等价"这一条要记住。详见 2026-10-31 条目。

这组数据当时还**修正了一条错误推理**：原先以为"黑洞窗口按挂钟时间关闭"，
据此改判为"中招按连接发生、**不是**持续窗口"。
（后来证明这个二选一本身就是错的——两种形态都有，见上方 10-31 修正。
结论始终不变：短超时 + 多尝试；变的只是理由。）

### 不动的东西

- 查询**途中**失败仍绝不自动重试（写重放会双插）——铁律没动。
- `schema.py` 保留（它 `ensure_all_vectors` / `ensure_embedded_column` /
  `ensure_vocab_tables` 都在用，接收的正是 `dbcore.MariaDB`）。

---

## 2026-10-25 — 桥的端口发现与失败可诊断（补 0.2.1 的 webRuntime 陷阱）

### 动机

桥接进 DSH 后暴露两个问题，都是「配置要人肉对齐」造成的：

1. **端口写两处**：桥监听哪个端口在 `config.yaml` 的 `[bridge] port`，插件去哪个
   端口找在 `cordis.patch.yml` 的 `endpoint`。不一致的症状只是「连不上」。
2. **「连不上」吞掉了所有死法**：MCP 没起 / 端口被占 / 桥线程退 / 配置关掉，
   在插件侧完全同形。

顺带记一个**装不上的坑**（不属于桥本身，但同批踩的）：
DSH `0.2.1-alpha.2` 起 `webRuntime` 服务被移除、改 `webStartup`。官方原文：
「A profile that injects `webRuntime` now **waits for a service that never mounts**」。
插件的 `apply()` 因此从未执行、路由从未注册，表现为侧栏 `HTTP 405`——而 405 来自
静态 dist 兜底，不是插件代码。**症状指向请求处理，真凶在注册环节。**

### 变更

**发现文件 `~/.melquiades/bridge.json`**

桥启动时写、退出时删。插件每次请求前读它（端口**以桥为准**，`endpoint` 只是兜底）：

| 发现文件 | 插件行为 |
|---|---|
| `ok:true` | 用它写的 `base` |
| `ok:false` | 桥尝试过但失败 → 把 `error` 原文给用户 |
| 不存在 | 回退 `endpoint`，报错指向「MCP 可能没起」 |

失败路径也写文件（`_write_bridge_failure`），所以「为什么没起」不需要翻日志。

**`/health` 补运行态**：`uptime_s` / `pid` / `requests` / `started_at`。

**保活：明确不做。** `serve_forever()` 不会自己退出；唯一会死的是端口被占，
而那重试只会与手动跑的 standalone 抢端口。改为把死法如实暴露。

**插件侧 `inject` 修正**：`webRuntime` → `webStartup`；`dsh.client.inject` 与
`peerDependencies` 删掉从未 import 的包（声明不存在的模块只会多一个失败面）。

### 一个自己造又被自己抓到的静默错误

`readDiscovery()` 最初写成 `require('node:fs')` —— host 是 **ESM**，`require` 不存在，
异常被本函数的 `catch` 吞掉 → 永远返回 `null` → **发现机制看似实现、实际从不生效**。
所有测试「通过」，只是那条分支永远走不到。教训与「以静默降级为耻」同源：
`catch { return null }` 这种兜底，必须在注释里写清「什么情况下允许它发生」。

### 验证

发现机制 8/8（桥写文件 / health 新字段 / 插件忽略过时 endpoint / 三种死法可分辨 /
退出时清理）；插件静态 17/17、转发 e2e 9/9。

---

## 2026-10-25 — HTTP 桥：把统一检索接进 DSH Web UI

### 动机

`search_OMNIA` 只有模型能调。人和模型的检索入口不对称：想说「这话我之前是不是
说过」，得先让模型代劳。要给人一个入口，就需要把检索能力暴露成 HTTP。

**为什么不把检索逻辑搬到 JS 侧**：三路候选 + RRF 融合 + 归一化排序只有一份实现，
在 `omnibus.py`。让插件直连 MariaDB 再写一遍 = 制造第二份真相源（本项目吃过
「数据巴别塔」的亏）。所以 Node 只做 UI 与转发。

### 变更

**新增 `melquiades/omnibus_http.py`**（零新依赖，标准库 `http.server`）

```
GET  /health   → {ok, db, sources, modes}
POST /search   → {ok, hits, stats, notes, took_ms, limit_semantics}
POST /context  → {ok, text}
```

**与 MCP 同生共死**：桥不是独立进程，而是 MCP 进程内的 **daemon 线程**
（`_start_http_bridge()` / `_stop_http_bridge()`，照 `harvest/scheduler.py` 的模式）。

- MCP 起来桥就在，MCP 死桥就没了 → 不留孤儿进程占端口
- 端口被占（EADDRINUSE）**只告警不致命**：MCP 是本命，桥是附件
- `[bridge] enabled: false` 可整段关掉（省一条数据库连接）

**线程安全**：桥**自建一条 MariaDB 连接**，不复用 MCP 的 `_db`。
mariadb 连接对象不是线程安全的，主线程随时在跑工具、两条线程共用一个连接会互踩 cursor。

**顺带修掉一处隐患**：`do_context` 原本把桥的 db 赋值给 `server._db` 全局再调工具壳。
独立进程时无害，**进程内模式下是实打实的数据竞争**——主线程随时可能读 `_db`，
而桥线程刚把它换掉。改成把 `message_context` 的查询体抽成
`_message_context_text(db, ...)`，两边各传各的连接：

```python
# MCP 工具壳
def message_context(...):  return _message_context_text(_db, ...)
# HTTP 桥
text = mcp_server._message_context_text(st["db"], ...)
```

**踩到并修掉的坑**：`modes` 传字符串时被逐字符遍历
（`"fulltext"` → `['f','u','l',...]`），过滤后一个合法 mode 都不剩，表现为
`hits=0` 且 `took_ms=0.0`。静默出错最难查。已加 `_as_list()` 显式分流，
接受「逗号分隔字符串」与「JSON 数组」两种形状。

### 验证

- 进程内模式 6/6：起得来 / health / 全文命中 / **context 不改 `server._db` 全局** /
  停掉后端口不响应 / 端口被占时降级不抛
- 全链路（真桥 + 真 DB + 真向量路）5/5：跨语言（中文查「拜占庭」→ 命中俄文书那场对话）、
  CJK 短词「口径」、messages 命中后展开上下文
- 实测耗时：全路首次 2.0s（含 embedding 冷启动），之后 ~174ms

### 生效条件

**MCP 进程需重启**——已启动的进程不会重载模块。DSH 侧重启后桥随之上线。

---

## 2026-10-25 — CJK 检索改 bigram、新增跨源检索、多语言修正

### 动机

1. **jieba 分词会漏**：词典覆盖头部，自造词/专业术语切错边界（`布恩迪亚计算机`、
   `火用`），实测约 30% 漏搜。资料库里全是这类词。
2. **`innodb_ft_min_token_size` 默认 3 会丢掉所有 1–2 字中文词**：`口径`、`修正`
   这类词进不了索引，FULLTEXT 返回 0 而 LIKE 能中。
3. 需要一个「在草稿纸 + 会话正文 + 压缩摘要里一次找齐」的入口。

### 变更

**CJK 检索：jieba → unigram + bigram**（依据 Lucene `CJKBigramFilter(outputUnigrams=true)`）

- `melquiades/tokenizer.py`：新增 `tokenize_cjk_ub()` / `build_cjk_boolean()`。
  旧的 `tokenize()`（jieba）保留给 legacy 路径。
- `melquiades/db.py`：`content_tokenized` 由 `TEXT` 改 `MEDIUMTEXT`
  （bigram 会把文本膨胀 2–3 倍，最大 content 22,116 字符撑爆 65535）。
- `melquiades/harvest/message_runner.py`：写入时计算 `body_tokenized`。
- `melquiades/retrieval.py`：全文路改走 bigram 布尔串。
- **数据已回填**：`draftpad` 1,802 行 / `dsh_message` 14 万行 / `dsh_compaction` 181 行，
  与 LIKE 逐条对拍一致。

**非 CJK 分支扩到全 Unicode 字母**（关键修正）

```python
# 旧：只认 ASCII，西里尔/希腊/带变音拉丁整段丢弃
_CJK_CHUNK_RE = re.compile(f"[{_CJK_HAN}]+|[A-Za-z0-9_]+")
# 新：两段 alternation，顺序即优先级
_CJK_CHUNK_RE = re.compile(f"([{_CJK_HAN}]+)|(\\w+)", re.UNICODE)
```

**新增 `omnibus.py` + `search_OMNIA`**

跨 `draftpad` / `dsh_message` / `dsh_compaction` 三源，各源按规定能力跑
向量 / FULLTEXT / LIKE 三路，归一化融合。

**取数口径（用户拍板，别改回「宽取后窄截」）**：`limit` 是**每一路各取多少条**，
三路各取 limit → 按 (source, id) 去重 → **剩多少给多少，不截断回 limit**。
理由：宽取后窄截会挤掉「只有某一路命中、分数偏低」的独特结果，而那类最不该漏。

**新增 `message_context(guid, before, after)`**

`search_OMNIA` 只能给片段，看清前后文要靠它。按 `line_no` 排序取**相邻 N 条记录**
（不能按 `line_no ± N` 取窗口——line_no 是事件物理行号，抄录器跳过 chunk 家族后是稀疏的）。

**修复：会话正文命中不显示 guid**

`search_OMNIA` 的 messages 源原来只显示 `session_id`，但 `message_context` 要的是
`guid` —— 等于给了结果却接不上下一步。已改为显示完整 64 位 guid。

### 数据库调优（与 memoria 同一实例）

- `innodb_ft_min_token_size` 3 → **1**（`my.ini`，需重启；`SET GLOBAL` 会静默无效）
- `innodb_ft_sort_pll_degree` 2 → **8**、`innodb_ft_cache_size` 64M → **512M**
- `dsh_message.body_sha256` **加索引**（原本没有 → 每条 UPDATE 全表扫 14 万行，
  385 ms；一批 32 条 = 11.7 秒，占任务 73% 时间。补索引后 **188 倍**提速）

### 文档

`README.md` 加了三段警告：① Zipf 长尾 + Unicode 边缘情况 ② 数据量已到中小型网站
级别、请严肃对待性能与 MariaDB/MySQL 差异 ③ 向量检索是近似的（ANN）。

工具描述（`draftpad_find` / `archive_find` / `search_OMNIA`）补了 ANN 与多语言边界
——**下游 LLM 消费者必须知情**。


### ⚠️ 大坑：带 FULLTEXT 的表，改列注释也要重建整表

**症状**：想改 `content_tokenized` 的列注释（`jieba` → `bigram`），
`ALTER TABLE ... MODIFY COLUMN ... COMMENT '...'` 卡住/重建十几 GB。

**实测对比**：

| 表 | `ALGORITHM` | 结果 |
|---|---|---|
| **无 FULLTEXT**（试探用） | `INSTANT` | ✅ 成功，**25.9 ms** |
| **有 FULLTEXT**（真实表） | `INSTANT` | ❌ `ERROR 1846` |
| 同上 | `NOCOPY` | ❌ `ERROR 1846` |
| 同上 | `COPY` | ✅ 但**重建整表 + 重建 FTS**（17 GB → 1–1.5 小时） |

**错误信息里的 Reason 才是关键**：

```
ALGORITHM=INSTANT is not supported.
Reason: InnoDB presently supports one FULLTEXT index creation at a time.
Try ALGORITHM=COPY
```

**不是「改注释要重建」，而是「表上有 FULLTEXT 时 InnoDB 的 ALTER 实现不支持
非 COPY 算法」**——跟注释内容、跟列类型都无关。这是 MariaDB 的实现限制。

**结论 / 纪律**：

- ❌ **不要为了改一个注释单独跑 `MODIFY COLUMN`**
- ✅ **攒着**：下次真要动这张表时（改列类型、加索引、分词口径再变），
  把 `MODIFY COLUMN ... COMMENT` 一起写进**同一条 ALTER**，一次 COPY 全解决
- ⚠️ 也别想着「先删 FULLTEXT 再改」——删 FULLTEXT 本身也要 rebuild（实测 91 分钟），
  两头都亏

**当前状态**：`documents_book_chunk.content_tokenized`（memoria 库） 的注释仍是旧文案
（`应用层 jieba 分词结果`），**有意不修**，等下次重建时合并处理。
（`draftpad` 的同名列注释已是新文案——那张表小，之前顺手改过。）

### 已知边界（写清不修）

| 问题 | 现状 |
|---|---|
| 向量路是 HNSW 近似 | top-1 实测 92%、top-10 100%；**不可用于精确查找/判重** |
| 俄希拉丁在 `content_tokenized` 里为空 | **不影响查询**——非 CJK 走 `content` 列，不碰 tokenized |
| 希腊文/拉丁文屈折变化（`Πλάτων` vs `Πλάτωνος`） | 需词形还原，属独立工程，**以后再说** |
| `content_tokenized` 列注释仍写「jieba」 | 改列注释要 `MODIFY COLUMN`，不急 |
