/**
 * 文件名: plugins/dsh-session-query-mariadb/lib/index.js
 * 摘要: DSH sessionQuery 服务的 MariaDB provider（继承 SessionQueryEngine，只覆写 searchSessions/searchEvents）。
 * 依赖: @deepseek-ai/dsh-session-query, @deepseek-ai/schemastery, node 内建模块
 *
 * 架构：
 *  · 会话头、真实语料范围、sessionFilters(id/cwd/created-at/parent/availability) 全部走基类
 *    filterSessions（真实 header + live/persisted + 当前 home 语料）；
 *  · 全文检索经本机 HTTP 桥（melquiades omnibus_http 的 /session-query/*）查询 MariaDB；
 *  · 启动期不连数据库/桥；错误快速上抛 SessionQueryError（不静默返回假空）。
 */

import { randomUUID } from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import z from '@deepseek-ai/schemastery'
import SessionQueryEngine, {
  SessionQueryError,
  SessionSearchCursor,
  materializeSessionResultFilters,
  materializeSessionEventResultFilters,
} from '@deepseek-ai/dsh-session-query'

export const DEFAULT_LIMIT = 20
export const MAX_LIMIT = 1000
export const DEFAULT_MAX_LIMIT = 100
export const SNIPPET_CHARS = 240
export const READ_WINDOW_MAX = 50
export const PERSISTED_READ_CONCURRENCY = 4
export const PREPARED_SESSION_CACHE_SIZE = 5
export const DEFAULT_ENDPOINT = 'http://127.0.0.1:9010'
export const DEFAULT_REQUEST_TIMEOUT_MS = 8000

const KNOWN_BRIDGE_CODES = new Set([
  'SESSION_QUERY_ABORTED',
  'SESSION_QUERY_INDEX_FAILED',
  'SESSION_QUERY_INVALID_CURSOR',
  'SESSION_QUERY_INVALID_FILTER',
  'SESSION_QUERY_INVALID_LIMIT',
  'SESSION_QUERY_INVALID_QUERY',
  'SESSION_QUERY_SESSION_NOT_FOUND',
  'SESSION_QUERY_STALE_CURSOR',
])

function invalidConfig(detail) {
  return new SessionQueryError(`session-search MariaDB config: ${detail}`, 'SESSION_QUERY_INVALID_CONFIG')
}

function resolveConfig(config = {}) {
  const resolved = {
    defaultLimit: config.defaultLimit ?? DEFAULT_LIMIT,
    maxLimit: config.maxLimit ?? DEFAULT_MAX_LIMIT,
    snippetChars: config.snippetChars ?? SNIPPET_CHARS,
    endpoint: config.endpoint ?? DEFAULT_ENDPOINT,
    requestTimeoutMs: config.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS,
    readWindowMax: config.readWindowMax ?? READ_WINDOW_MAX,
    persistedReadConcurrency: config.persistedReadConcurrency ?? PERSISTED_READ_CONCURRENCY,
    preparedSessionCacheSize: config.preparedSessionCacheSize ?? PREPARED_SESSION_CACHE_SIZE,
  }
  if (!Number.isSafeInteger(resolved.defaultLimit) || resolved.defaultLimit < 1 || resolved.defaultLimit > MAX_LIMIT) {
    throw invalidConfig(`defaultLimit must be an integer between 1 and ${MAX_LIMIT}`)
  }
  if (!Number.isSafeInteger(resolved.maxLimit) || resolved.maxLimit < 1 || resolved.maxLimit > MAX_LIMIT) {
    throw invalidConfig(`maxLimit must be an integer between 1 and ${MAX_LIMIT}`)
  }
  if (resolved.defaultLimit > resolved.maxLimit) throw invalidConfig('defaultLimit must be less than or equal to maxLimit')
  if (!Number.isSafeInteger(resolved.snippetChars) || resolved.snippetChars < 1) throw invalidConfig('snippetChars must be a positive integer')
  if (!Number.isSafeInteger(resolved.readWindowMax) || resolved.readWindowMax < 0) throw invalidConfig('readWindowMax must be a non-negative integer')
  if (!Number.isSafeInteger(resolved.persistedReadConcurrency) || resolved.persistedReadConcurrency < 1) throw invalidConfig('persistedReadConcurrency must be a positive integer')
  if (!Number.isSafeInteger(resolved.preparedSessionCacheSize) || resolved.preparedSessionCacheSize < 1) throw invalidConfig('preparedSessionCacheSize must be a positive integer')
  if (typeof resolved.endpoint !== 'string' || resolved.endpoint.trim().length === 0) throw invalidConfig('endpoint must not be blank')
  if (!Number.isSafeInteger(resolved.requestTimeoutMs) || resolved.requestTimeoutMs < 1 || resolved.requestTimeoutMs > 60000) {
    throw invalidConfig('requestTimeoutMs must be an integer between 1 and 60000')
  }
  return resolved
}

// ── request normalization（镜像上游 session-query-sqlite/query.ts 的公共约束） ──

function normalizeQuery(value) {
  if (typeof value !== 'string') {
    throw new SessionQueryError('session-search query must be text', 'SESSION_QUERY_INVALID_QUERY')
  }
  const query = value.trim().replace(/\s+/gu, ' ')
  if (query.length === 0) {
    throw new SessionQueryError('session-search query must contain non-whitespace text', 'SESSION_QUERY_INVALID_QUERY')
  }
  if (query.includes('\0')) {
    throw new SessionQueryError('session-search query must not contain NUL', 'SESSION_QUERY_INVALID_QUERY')
  }
  return query.replaceAll('\uFDD0', '\uFFFD').replaceAll('\uFDD1', '\uFFFD')
}

function materializeCursor(cursor) {
  if (cursor === undefined) return undefined
  if (typeof cursor !== 'string') {
    throw new SessionQueryError('session-search cursor must be text', 'SESSION_QUERY_INVALID_CURSOR')
  }
  return cursor
}

function materializeMetadataFilters(filters) {
  const materialized = materializeSessionEventResultFilters(filters)
  for (const filter of materialized) {
    if (filter.kind === 'text') {
      throw new SessionQueryError('session-search metadata filters do not accept text clauses', 'SESSION_QUERY_INVALID_FILTER')
    }
  }
  return materialized
}

function normalizeLimit(value, config) {
  const limit = value ?? config.defaultLimit
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > config.maxLimit) {
    throw new SessionQueryError(`session-search limit must be an integer between 1 and ${config.maxLimit}`, 'SESSION_QUERY_INVALID_LIMIT')
  }
  return limit
}

function normalizeSessionRequest(request, config) {
  if (request === null || typeof request !== 'object') {
    throw new SessionQueryError('session-search request must be an object', 'SESSION_QUERY_INVALID_FILTER')
  }
  const sessionFilters = materializeSessionResultFilters(request.sessionFilters ?? [])
  const eventFilters = materializeMetadataFilters(request.eventFilters ?? [])
  const cursor = materializeCursor(request.cursor)
  return {
    query: normalizeQuery(request.query),
    sessionFilters,
    eventFilters,
    limit: normalizeLimit(request.limit, config),
    ...(cursor === undefined ? {} : { cursor }),
  }
}

function normalizeEventRequest(request, config) {
  if (request === null || typeof request !== 'object') {
    throw new SessionQueryError('session-search request must be an object', 'SESSION_QUERY_INVALID_FILTER')
  }
  if (typeof request.sessionId !== 'string') {
    throw new SessionQueryError('session-search session id must be text', 'SESSION_QUERY_INVALID_FILTER')
  }
  const filters = materializeMetadataFilters(request.filters ?? [])
  const cursor = materializeCursor(request.cursor)
  return {
    sessionId: request.sessionId,
    query: normalizeQuery(request.query),
    filters,
    limit: normalizeLimit(request.limit, config),
    ...(cursor === undefined ? {} : { cursor }),
  }
}

function compareNullable(a, b) {
  if (a === b) return 0
  if (a === null) return -1
  if (b === null) return 1
  return a.localeCompare(b)
}

function canonicalFilters(filters) {
  return filters.map((filter) => {
    if ('values' in filter) {
      return { ...filter, values: [...filter.values].sort(compareNullable) }
    }
    return {
      kind: filter.kind,
      from: filter.from ?? null,
      to: filter.to ?? null,
    }
  }).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)))
}

function requestFingerprint(normalized) {
  if ('sessionId' in normalized) {
    return JSON.stringify({
      scope: 'events',
      sessionId: normalized.sessionId,
      query: normalized.query,
      filters: canonicalFilters(normalized.filters),
      limit: normalized.limit,
    })
  }
  return JSON.stringify({
    scope: 'sessions',
    query: normalized.query,
    sessionFilters: canonicalFilters(normalized.sessionFilters),
    eventFilters: canonicalFilters(normalized.eventFilters),
    limit: normalized.limit,
  })
}

// ── opaque cursor ──

function encodeCursor(payload) {
  return SessionSearchCursor(Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url'))
}

function invalidCursor(detail) {
  return new SessionQueryError(`session-search cursor is invalid: ${detail}`, 'SESSION_QUERY_INVALID_CURSOR')
}

function decodeCursor(raw) {
  let parsed
  try {
    const text = Buffer.from(raw, 'base64url').toString('utf8')
    parsed = JSON.parse(text)
  } catch (error) {
    throw invalidCursor('cannot decode')
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) throw invalidCursor('not an object')
  if (parsed.version !== 1) throw invalidCursor('unsupported version')
  if (typeof parsed.instance !== 'string') throw invalidCursor('missing instance')
  if (parsed.scope !== 'sessions' && parsed.scope !== 'events') throw invalidCursor('bad scope')
  if (typeof parsed.fingerprint !== 'string') throw invalidCursor('missing fingerprint')
  if (typeof parsed.generation !== 'string') throw invalidCursor('missing generation')
  if (!Number.isSafeInteger(parsed.offset) || parsed.offset < 0) throw invalidCursor('bad offset')
  return parsed
}

function assertNotAborted(signal) {
  if (signal?.aborted) throw new SessionQueryError('session-search aborted', 'SESSION_QUERY_ABORTED')
}

async function withAbortMapping(signal, fn) {
  assertNotAborted(signal)
  try {
    return await fn()
  } catch (error) {
    if (signal?.aborted) {
      throw new SessionQueryError('session-search aborted', 'SESSION_QUERY_ABORTED', { cause: error })
    }
    throw error
  }
}

// ── bridge client ──

function discoveryFile() {
  return path.join(os.homedir(), '.melquiades', 'bridge.json')
}

function resolveBridgeBase(fallbackEndpoint) {
  const file = discoveryFile()
  let text
  try {
    text = fs.readFileSync(file, 'utf8')
  } catch (error) {
    if (error && error.code === 'ENOENT') return fallbackEndpoint.replace(/\/+$/, '')
    return fallbackEndpoint.replace(/\/+$/, '')
  }
  try {
    const data = JSON.parse(text)
    if (data && data.ok === false) {
      throw new SessionQueryError(
        `session-search bridge unavailable: ${data.error || 'bridge failed to start'}`,
        'SESSION_QUERY_INDEX_FAILED',
      )
    }
    if (data && data.ok === true && typeof data.base === 'string' && data.base.length > 0) {
      return data.base.replace(/\/+$/, '')
    }
  } catch (error) {
    if (error instanceof SessionQueryError) throw error
    // 发现文件坏了：不吞错也不乱连——回落到显式 endpoint，连接失败会报真实网络错误
  }
  return fallbackEndpoint.replace(/\/+$/, '')
}

async function callBridge(suffix, payload, signal, config) {
  assertNotAborted(signal)
  const base = resolveBridgeBase(config.endpoint)
  const url = base + suffix
  const timeout = new AbortController()
  const timer = setTimeout(() => timeout.abort(), config.requestTimeoutMs)
  const combined = signal ? AbortSignal.any([signal, timeout.signal]) : timeout.signal
  try {
    let response
    try {
      response = await fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(payload),
        signal: combined,
      })
    } catch (error) {
      if (signal?.aborted) {
        throw new SessionQueryError('session-search aborted', 'SESSION_QUERY_ABORTED', { cause: error })
      }
      if (timeout.signal.aborted) {
        throw new SessionQueryError(
          `session-search bridge request timed out after ${config.requestTimeoutMs}ms`,
          'SESSION_QUERY_INDEX_FAILED',
          { cause: error },
        )
      }
      throw new SessionQueryError(
        `session-search bridge request failed: ${error?.message || String(error)}`,
        'SESSION_QUERY_INDEX_FAILED',
        { cause: error },
      )
    }
    let body
    try {
      body = await response.json()
    } catch (error) {
      if (timeout.signal.aborted) {
        throw new SessionQueryError(
          `session-search bridge response timed out after ${config.requestTimeoutMs}ms`,
          'SESSION_QUERY_INDEX_FAILED',
          { cause: error },
        )
      }
      throw new SessionQueryError(
        `session-search bridge returned non-JSON response (HTTP ${response.status})`,
        'SESSION_QUERY_INDEX_FAILED',
        { cause: error },
      )
    }
    if (!response.ok) {
      const code = typeof body?.code === 'string' && KNOWN_BRIDGE_CODES.has(body.code) ? body.code : 'SESSION_QUERY_INDEX_FAILED'
      throw new SessionQueryError(body?.error || `session-search bridge HTTP ${response.status}`, code)
    }
    if (!body || typeof body !== 'object' || body.ok !== true) {
      const code = typeof body?.code === 'string' && KNOWN_BRIDGE_CODES.has(body.code) ? body.code : 'SESSION_QUERY_INDEX_FAILED'
      throw new SessionQueryError(body?.error || 'session-search bridge failed', code)
    }
    return body
  } finally {
    clearTimeout(timer)
  }
}

const ALLOWED_SURFACES = new Set(['current', 'shadowed', 'log-only'])

function mapHit(value) {
  if (value === null || typeof value !== 'object') {
    throw new SessionQueryError('session-search backend returned a malformed hit', 'SESSION_QUERY_INDEX_FAILED')
  }
  if (typeof value.sessionId !== 'string'
      || !Number.isSafeInteger(value.seq)
      || typeof value.type !== 'string'
      || !Number.isSafeInteger(value.time)
      || !ALLOWED_SURFACES.has(value.surface)
      || typeof value.snippet !== 'string') {
    throw new SessionQueryError('session-search backend returned a malformed hit', 'SESSION_QUERY_INDEX_FAILED')
  }
  return {
    sessionId: value.sessionId,
    seq: value.seq,
    type: value.type,
    time: value.time,
    surface: value.surface,
    snippet: value.snippet,
  }
}

function makeNextCursor(instance, scope, fingerprint, generation, offset) {
  return encodeCursor({ version: 1, instance, scope, fingerprint, generation, offset })
}

export class MariadbSessionQueryEngine extends SessionQueryEngine {
  static inject = ['sessions', 'sessionProjections']

  static Config = z.object({
    defaultLimit: z.number().step(1).min(1).max(MAX_LIMIT).default(DEFAULT_LIMIT),
    maxLimit: z.number().step(1).min(1).max(MAX_LIMIT).default(DEFAULT_MAX_LIMIT),
    snippetChars: z.number().step(1).min(1).default(SNIPPET_CHARS),
    endpoint: z.string().default(DEFAULT_ENDPOINT),
    requestTimeoutMs: z.number().step(1).min(1).max(60000).default(DEFAULT_REQUEST_TIMEOUT_MS),
    readWindowMax: z.number().step(1).min(0).default(READ_WINDOW_MAX),
    persistedReadConcurrency: z.number().step(1).min(1).default(PERSISTED_READ_CONCURRENCY),
    preparedSessionCacheSize: z.number().step(1).min(1).default(PREPARED_SESSION_CACHE_SIZE),
  })

  constructor(ctx, config = {}) {
    const resolved = resolveConfig(config)
    super(ctx, resolved)
    this.config = resolved
    this._instance = randomUUID()
  }

  async searchSessions(request, exec) {
    const signal = exec?.signal
    assertNotAborted(signal)
    const normalized = normalizeSessionRequest(request, this.config)
    const fingerprint = requestFingerprint(normalized)
    let cursor
    if (normalized.cursor !== undefined) {
      cursor = decodeCursor(normalized.cursor)
      if (cursor.scope !== 'sessions' || cursor.instance !== this._instance || cursor.fingerprint !== fingerprint) {
        throw invalidCursor('does not belong to this request or provider instance')
      }
    }
    const records = await withAbortMapping(signal, () =>
      this.filterSessions(normalized.sessionFilters, signal),
    )
    const recordById = new Map(records.map(record => [record.header.id, record]))
    // 显式 session_ids 过滤：把点名的会话告诉桥，归档/子智能体口径对它放行（仍贴警告）
    const explicitSessionIds = normalized.sessionFilters
      .filter(filter => filter && filter.kind === 'id' && Array.isArray(filter.values))
      .flatMap(filter => filter.values)
    assertNotAborted(signal)
    const payload = {
      query: normalized.query,
      allowedSessionIds: [...recordById.keys()],
      eventFilters: normalized.eventFilters,
      limit: normalized.limit,
      offset: cursor === undefined ? 0 : cursor.offset,
      snippetChars: this.config.snippetChars,
      ...(explicitSessionIds.length > 0 ? { explicitSessionIds } : {}),
      ...(cursor === undefined ? {} : { expectedGeneration: cursor.generation }),
    }
    const response = await callBridge('/session-query/sessions', payload, signal, this.config)
    const rawItems = Array.isArray(response.items) ? response.items : []
    const items = rawItems.map((item) => {
      if (item === null || typeof item !== 'object' || typeof item.sessionId !== 'string') {
        throw new SessionQueryError('session-search backend returned a malformed session hit', 'SESSION_QUERY_INDEX_FAILED')
      }
      const record = recordById.get(item.sessionId)
      if (record === undefined) {
        throw new SessionQueryError(
          `session-search backend returned unauthorized session "${item.sessionId}"`,
          'SESSION_QUERY_INDEX_FAILED',
        )
      }
      return { ...record, bestMatch: mapHit(item.bestMatch) }
    })
    const page = { items }
    if (response.hasMore === true) {
      if (typeof response.generation !== 'string') {
        throw new SessionQueryError('session-search backend omitted generation', 'SESSION_QUERY_INDEX_FAILED')
      }
      const nextOffset = (cursor === undefined ? 0 : cursor.offset) + items.length
      page.nextCursor = makeNextCursor(this._instance, 'sessions', fingerprint, response.generation, nextOffset)
    }
    return page
  }

  async searchEvents(request, exec) {
    const signal = exec?.signal
    assertNotAborted(signal)
    const normalized = normalizeEventRequest(request, this.config)
    const fingerprint = requestFingerprint(normalized)
    let cursor
    if (normalized.cursor !== undefined) {
      cursor = decodeCursor(normalized.cursor)
      if (cursor.scope !== 'events' || cursor.instance !== this._instance || cursor.fingerprint !== fingerprint) {
        throw invalidCursor('does not belong to this request or provider instance')
      }
    }
    const records = await withAbortMapping(signal, () =>
      this.filterSessions([{ kind: 'id', values: [normalized.sessionId] }], signal),
    )
    if (records.length === 0) {
      throw new SessionQueryError(`session "${normalized.sessionId}" not found`, 'SESSION_QUERY_SESSION_NOT_FOUND')
    }
    const target = records[0]
    assertNotAborted(signal)
    const payload = {
      sessionId: normalized.sessionId,
      query: normalized.query,
      filters: normalized.filters,
      limit: normalized.limit,
      offset: cursor === undefined ? 0 : cursor.offset,
      snippetChars: this.config.snippetChars,
      ...(cursor === undefined ? {} : { expectedGeneration: cursor.generation }),
    }
    const response = await callBridge('/session-query/events', payload, signal, this.config)
    const rawItems = Array.isArray(response.items) ? response.items : []
    const items = rawItems.map(mapHit)
    const page = { session: target.header, items }
    if (response.hasMore === true) {
      if (typeof response.generation !== 'string') {
        throw new SessionQueryError('session-search backend omitted generation', 'SESSION_QUERY_INDEX_FAILED')
      }
      const nextOffset = (cursor === undefined ? 0 : cursor.offset) + items.length
      page.nextCursor = makeNextCursor(this._instance, 'events', fingerprint, response.generation, nextOffset)
    }
    return page
  }
}

export default MariadbSessionQueryEngine
