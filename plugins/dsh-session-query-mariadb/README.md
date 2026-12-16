# dsh-session-query-mariadb

DSH host 插件：以 melquiades 的 MariaDB 索引接管 `sessionQuery` 服务（替代不可用的
`@deepseek-ai/dsh-session-query-sqlite` 首次整库重建路径）。

- 继承 `@deepseek-ai/dsh-session-query` 的 `SessionQueryEngine`，只实现 `searchSessions` / `searchEvents`。
- 其他能力（`listSessions` / `filterSessions` / `readSession` / `readSurface` / `traceSession` 等）全部直接继承基类。
- 启动不连数据库、不扫日志；MariaDB/桥故障推迟到搜索调用时明确报错。

实现、查询语义、新鲜度、限制、验证记录与文献调研见仓库 `CHANGELOG.md` 的 T19 条目。

## 安装 / 挂载（由 DSH 侧执行）

1. 在 profile 的 `node_modules` 下创建指向本插件目录的符号链接（**用符号链接，不要复制**）。
   因为 Node ESM 按 realpath 解析 peer 依赖，链接后还需让插件目录能解析 `@deepseek-ai/*`：
   在插件目录旁创建 `node_modules` 符号链接，指向 profile home 的 `profiles/node_modules`。
   实际路径按本机布局替换：

```sh
# profile node_modules 链到插件目录
ln -s <melquiades>/plugins/dsh-session-query-mariadb \
  <DSH_HOME>/profiles/web/node_modules/dsh-session-query-mariadb
# 插件目录内 peer 解析桥（仅本机部署用，不要进发布包/git）
ln -s <DSH_HOME>/profiles/node_modules \
  <melquiades>/plugins/dsh-session-query-mariadb/node_modules
```

> ⚠️ **切勿在 DSH Web 运行时编辑 profile `cordis.patch.yml`**：Web 默认启用 `dsh-hmr`，
> 编辑会立即热重载；若切换时 `sessionQuery` 出现空档，`SessionController` 会因依赖不足停用，
> 网关报 `session/cancel: active Service "sessionController" is unavailable`，当前会话交互冻结。
> 请**先停 DSH，再改 profile**（或先把配置存成 `.old` / `.new`，停机 `mv` 改名后启动）。

2. 在 profile 的 cordis 配置中（停机状态）：停用 `session-query-sqlite` 行（`disabled: true`），
   启用本 provider 行（无 `disabled`），并重新启用 `tool-session-query` 行。参考行：

```yaml
- id: session-query-mariadb
  name: 'dsh-session-query-mariadb'
  config:
    defaultLimit: 20
    maxLimit: 100
    snippetChars: 240
    endpoint: 'http://127.0.0.1:9010'
    requestTimeoutMs: 8000
    readWindowMax: 50
    persistedReadConcurrency: 4
    preparedSessionCacheSize: 5
```

3. **重启 DSH / MCP 进程**（桥随 MCP 进程内线程启动，旧进程没有 `/session-query/*` 端点）。
   重启后 `/health` 的 `endpoints` 应包含 `POST /session-query/sessions`、
   `POST /session-query/events`、`POST /session-query/generation`。

## 配置项

| 键 | 默认值 | 说明 |
|---|---|---|
| `defaultLimit` | `20` | 请求省略 `limit` 时的页大小，1..1000，且 ≤ `maxLimit` |
| `maxLimit` | `100` | 允许的最大 `limit`（硬上限 1000，与桥一致） |
| `snippetChars` | `240` | snippet 长度上限（Unicode 码点） |
| `endpoint` | `http://127.0.0.1:9010` | 没有 `~/.melquiades/bridge.json` 时的回退桥地址 |
| `requestTimeoutMs` | `8000` | 单次桥请求超时（毫秒） |
| `readWindowMax` | `50` | 透传基类配置 |
| `persistedReadConcurrency` | `4` | 透传基类配置 |
| `preparedSessionCacheSize` | `5` | 透传基类配置 |

row id：`session-query-mariadb`；包名/name：`dsh-session-query-mariadb`。
`cordis.patch.yml` 提供了同名 insert patch（装包时也会带上）。

## 桥发现与错误

- 每次请求前读 `~/.melquiades/bridge.json`：`ok:true` → 用其 `base`（忽略 `endpoint`）；
  `ok:false` → 直接以 `SESSION_QUERY_INDEX_FAILED` 报出其 `error` 原文；文件不存在/坏 JSON → 回退 `endpoint`。
- 桥不可达、HTTP 非 2xx、非 JSON、超时、后端 `ok:false` → 统一抛 `SessionQueryError`（不返回假空页）。
- 调用方 `exec.signal` 已中止或请求中中止 → `SESSION_QUERY_ABORTED`。
