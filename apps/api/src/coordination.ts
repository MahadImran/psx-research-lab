/**
 * Transactional D1 Shared Coordination Authority (M3-02).
 * Single authoritative source for rolling 24h request reservations, fenced collector leases,
 * monotonic cooldowns, dedup hashes, pending recovery cycles, and controlled cutover/rollback.
 *
 * Security & Consistency Invariants:
 * - Strict ISO-8601 UTC parsing with calendar round-trip validation; integer UTC ms comparisons.
 * - Every mutation statement inside db.batch() is guarded directly in SQL on authority_mode
 *   (and cutover_id where applicable) so concurrent freeze/rollback cannot leak stale writes
 *   or false audit entries (zero TOCTOU).
 * - Reservations validate authority_mode='D1_ACTIVE', owner, epoch, expiry, cooldown,
 *   circuit breaker, and 24h count inside a single SQL statement/batch — including idempotent retries.
 * - Cutover preserves exact active 24h request history, monotonic lease_epoch, monotonic
 *   cooldown_until, circuit_breaker_tripped, and cooldown_reason; refuses budget resets and
 *   split-authority activation.
 * - Rollback preserves all history/epoch/cooldown/circuit-breaker/hash state intact.
 */

import { MAX_UPSTREAM_REQUESTS_PER_24H } from '@psx/shared';

export const ROLLING_WINDOW_MS = 24 * 60 * 60 * 1000;
const MIN_REQUEST_SPACING_MS = 1000;
export const DEFAULT_LEASE_TTL_SECONDS = 300;
export const MAX_LEASE_TTL_SECONDS = 3600;
export const MIN_LEASE_TTL_SECONDS = 10;
export const MAX_COOLDOWN_SECONDS = 7 * 24 * 60 * 60;
export const MAX_COORD_BODY_BYTES = 1024 * 1024; // 1 MiB
export const LEGACY_LEASE_ID = 'PSX_COLLECTOR';

const STRICT_ISO_REGEX =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?([zZ]|([+-])(\d{2}):?(\d{2}))$/;

export type AuthorityMode = 'LEGACY_GITHUB' | 'FROZEN_FOR_CUTOVER' | 'D1_ACTIVE' | 'ROLLED_BACK';

export interface HistoryEntry {
  request_id?: string | null;
  timestamp: string;
  endpoint: string;
  runner_id: string;
  status?: string;
}

export interface CoordinationStateRow {
  id: number;
  authority_mode: AuthorityMode;
  daily_limit: number;
  lease_owner: string | null;
  lease_epoch: number;
  lease_acquired_at_utc: string | null;
  lease_expires_at_utc: string | null;
  lease_expires_at_ms: number | null;
  cooldown_until_utc: string | null;
  cooldown_until_ms: number | null;
  cooldown_reason: string | null;
  circuit_breaker_tripped: number;
  cutover_id: string | null;
  cutover_source_sha: string | null;
  cutover_completed_at_utc: string | null;
  rollback_reason: string | null;
  updated_at_utc: string;
}

export interface HistoryRow {
  request_key: string;
  request_id: string | null;
  requested_at_utc: string;
  requested_at_ms: number;
  endpoint: string;
  runner_id: string;
  status: string;
}

export interface CoordSnapshot {
  authorityMode: AuthorityMode;
  dailyLimit: number;
  requestsUsed24h: number;
  remainingRequests24h: number;
  lease: {
    owner: string;
    epoch: number;
    fencing_token: number;
    acquired_at: string;
    expires_at: string;
  } | null;
  leaseEpoch: number;
  cooldownUntilUtc: string | null;
  cooldownReason: string | null;
  circuitBreakerTripped: boolean;
  cutoverId: string | null;
  cutoverSourceSha: string | null;
  cutoverCompletedAtUtc: string | null;
  rollbackReason: string | null;
  history: Array<{
    request_id: string | null;
    timestamp: string;
    endpoint: string;
    runner_id: string;
    status: string;
  }>;
  snapshotHashes: Record<string, string>;
  semanticHashes: Record<string, string>;
  pendingCycles: Record<string, Record<string, unknown>>;
  serverTimeUtc: string;
}

export interface CoordOpResult<T = Record<string, unknown>> {
  ok: boolean;
  status: number;
  body: T;
}

/**
 * Strictly parse an ISO-8601 UTC/offset timestamp into integer epoch milliseconds.
 * Rejects bare integers, malformed dates (e.g. Feb 31), and missing timezone offsets.
 * Accepts uppercase/lowercase Z and ±HH:MM or ±HHMM offsets.
 */
export function parseUtcMs(value: string | null | undefined): number | null {
  if (!value || typeof value !== 'string') return null;
  const trimmed = value.trim();
  const match = STRICT_ISO_REGEX.exec(trimmed);
  if (!match) return null;

  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6]);
  const fracRaw = match[7] || '';
  const tzSign = match[9];
  const tzHour = match[10] ? Number(match[10]) : 0;
  const tzMinute = match[11] ? Number(match[11]) : 0;

  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  if (hour > 23 || minute > 59 || second > 59) return null;
  if (tzHour > 23 || tzMinute > 59) return null;

  // Verify calendar round-trip (rejects 2026-02-31, 2025-02-29, 2026-04-31, etc.)
  const checkDate = new Date(Date.UTC(year, month - 1, day, hour, minute, second));
  if (
    checkDate.getUTCFullYear() !== year ||
    checkDate.getUTCMonth() !== month - 1 ||
    checkDate.getUTCDate() !== day
  ) {
    return null;
  }

  const msFrac = fracRaw ? Number(fracRaw.slice(0, 3).padEnd(3, '0')) : 0;
  let epochMs = checkDate.getTime() + msFrac;
  if (tzSign) {
    const offsetMs = (tzHour * 60 + tzMinute) * 60_000;
    epochMs += tzSign === '+' ? -offsetMs : offsetMs;
  }
  return Number.isSafeInteger(epochMs) ? epochMs : null;
}

export function buildRequestKey(entry: HistoryEntry): string {
  if (entry.request_id && typeof entry.request_id === 'string' && entry.request_id.trim()) {
    return `id:${entry.request_id.trim()}`;
  }
  const normalizedMs = parseUtcMs(entry.timestamp);
  const tsPart = normalizedMs !== null ? new Date(normalizedMs).toISOString() : entry.timestamp;
  return `tuple:${tsPart}:${entry.endpoint.trim()}:${entry.runner_id.trim()}`;
}

function utcDateStr(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function isNonEmptyString(val: unknown, maxLen = 256): val is string {
  return typeof val === 'string' && val.trim().length > 0 && val.trim().length <= maxLen;
}

function isSafePositiveInt(val: unknown): val is number {
  return typeof val === 'number' && Number.isSafeInteger(val) && val > 0;
}

function isSafeNonNegativeInt(val: unknown): val is number {
  return typeof val === 'number' && Number.isSafeInteger(val) && val >= 0;
}

function isStringMap(val: unknown): val is Record<string, string> {
  if (val === null || typeof val !== 'object' || Array.isArray(val)) return false;
  for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
    if (!k.trim() || typeof v !== 'string' || !v.trim()) return false;
  }
  return true;
}

function isDictMap(val: unknown): val is Record<string, Record<string, unknown>> {
  if (val === null || typeof val !== 'object' || Array.isArray(val)) return false;
  for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
    if (!k.trim() || v === null || typeof v !== 'object' || Array.isArray(v)) return false;
  }
  return true;
}

async function getCoordRow(db: D1Database): Promise<CoordinationStateRow | null> {
  return db
    .prepare(
      `SELECT id, authority_mode, daily_limit, lease_owner, lease_epoch,
              lease_acquired_at_utc, lease_expires_at_utc, lease_expires_at_ms,
              cooldown_until_utc, cooldown_until_ms, cooldown_reason,
              circuit_breaker_tripped, cutover_id, cutover_source_sha,
              cutover_completed_at_utc, rollback_reason, updated_at_utc
       FROM coordination_state
       WHERE id = 1`
    )
    .first<CoordinationStateRow>();
}

function rowToLease(row: CoordinationStateRow): CoordSnapshot['lease'] {
  if (!row.lease_owner || !row.lease_expires_at_utc) return null;
  return {
    owner: row.lease_owner,
    epoch: row.lease_epoch,
    fencing_token: row.lease_epoch,
    acquired_at: row.lease_acquired_at_utc || '',
    expires_at: row.lease_expires_at_utc,
  };
}

export async function readCoordSnapshot(db: D1Database, nowMs = Date.now()): Promise<CoordOpResult> {
  const row = await getCoordRow(db);
  if (!row) {
    return {
      ok: false,
      status: 500,
      body: { error: 'Coordination state not initialized (run migration 0002)' },
    };
  }

  const cutoffMs = nowMs - ROLLING_WINDOW_MS;
  const [historyRes, hashRes, pendingRes] = await Promise.all([
    db
      .prepare(
        `SELECT request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status
         FROM upstream_request_history
         WHERE requested_at_ms >= ?
         ORDER BY requested_at_ms ASC, request_key ASC`
      )
      .bind(cutoffMs)
      .all<HistoryRow>(),
    db
      .prepare('SELECT hash_kind, dedup_key, sha256_value FROM coordination_hashes')
      .all<{ hash_kind: string; dedup_key: string; sha256_value: string }>(),
    db
      .prepare('SELECT cycle_id, entry_json FROM coordination_pending_cycles')
      .all<{ cycle_id: string; entry_json: string }>(),
  ]);

  const history = (historyRes.results || []).map((h) => ({
    request_id: h.request_id,
    timestamp: h.requested_at_utc,
    endpoint: h.endpoint,
    runner_id: h.runner_id,
    status: h.status,
  }));

  const snapshotHashes: Record<string, string> = {};
  const semanticHashes: Record<string, string> = {};
  for (const h of hashRes.results || []) {
    if (h.hash_kind === 'SNAPSHOT') snapshotHashes[h.dedup_key] = h.sha256_value;
    else if (h.hash_kind === 'SEMANTIC') semanticHashes[h.dedup_key] = h.sha256_value;
  }

  const pendingCycles: Record<string, Record<string, unknown>> = {};
  for (const p of pendingRes.results || []) {
    try {
      const parsed = JSON.parse(p.entry_json);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        pendingCycles[p.cycle_id] = parsed as Record<string, unknown>;
      }
    } catch {
      pendingCycles[p.cycle_id] = { raw_unparseable: true };
    }
  }

  const snapshot: CoordSnapshot = {
    authorityMode: row.authority_mode,
    dailyLimit: row.daily_limit,
    requestsUsed24h: history.length,
    remainingRequests24h: Math.max(0, row.daily_limit - history.length),
    lease: rowToLease(row),
    leaseEpoch: row.lease_epoch,
    cooldownUntilUtc: row.cooldown_until_utc,
    cooldownReason: row.cooldown_reason,
    circuitBreakerTripped: row.circuit_breaker_tripped === 1,
    cutoverId: row.cutover_id,
    cutoverSourceSha: row.cutover_source_sha,
    cutoverCompletedAtUtc: row.cutover_completed_at_utc,
    rollbackReason: row.rollback_reason,
    history,
    snapshotHashes,
    semanticHashes,
    pendingCycles,
    serverTimeUtc: new Date(nowMs).toISOString(),
  };

  return { ok: true, status: 200, body: snapshot as unknown as Record<string, unknown> };
}

export async function acquireLeaseD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const runnerIdRaw = payload.runnerId;
  const ttlRaw = payload.ttlSeconds ?? DEFAULT_LEASE_TTL_SECONDS;
  if (!isNonEmptyString(runnerIdRaw, 128)) {
    return { ok: false, status: 400, body: { error: 'Invalid runnerId' } };
  }
  const runnerId = runnerIdRaw.trim();
  if (
    typeof ttlRaw !== 'number' ||
    !Number.isSafeInteger(ttlRaw) ||
    ttlRaw < MIN_LEASE_TTL_SECONDS ||
    ttlRaw > MAX_LEASE_TTL_SECONDS
  ) {
    return {
      ok: false,
      status: 400,
      body: { error: `ttlSeconds must be an integer between ${MIN_LEASE_TTL_SECONDS} and ${MAX_LEASE_TTL_SECONDS}` },
    };
  }

  const nowIso = new Date(nowMs).toISOString();
  const expiresMs = nowMs + ttlRaw * 1000;
  const expiresIso = new Date(expiresMs).toISOString();
  const cutoffMs = nowMs - ROLLING_WINDOW_MS;

  const [updateRes] = await db.batch([
    db
      .prepare(
        `UPDATE coordination_state
         SET lease_owner = ?,
             lease_epoch = lease_epoch + 1,
             lease_acquired_at_utc = ?,
             lease_expires_at_utc = ?,
             lease_expires_at_ms = ?,
             updated_at_utc = ?
         WHERE id = 1
           AND authority_mode = 'D1_ACTIVE'
           AND (lease_owner IS NULL OR lease_owner = ? OR lease_expires_at_ms IS NULL OR lease_expires_at_ms <= ?)`
      )
      .bind(runnerId, nowIso, expiresIso, expiresMs, nowIso, runnerId, nowMs),
    db
      .prepare(
        `DELETE FROM upstream_request_history
         WHERE requested_at_ms < ?
           AND EXISTS (
             SELECT 1 FROM coordination_state
             WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND lease_owner = ? AND lease_expires_at_ms = ?
           )`
      )
      .bind(cutoffMs, runnerId, expiresMs),
    db
      .prepare(
        `INSERT OR REPLACE INTO collector_leases (lease_id, owner_runner_id, acquired_at_utc, expires_at_utc, version)
         SELECT ?, lease_owner, lease_acquired_at_utc, lease_expires_at_utc, lease_epoch
         FROM coordination_state
         WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND lease_owner = ? AND lease_expires_at_ms = ?`
      )
      .bind(LEGACY_LEASE_ID, runnerId, expiresMs),
  ]);

  if ((updateRes.meta?.changes ?? 0) !== 1) {
    const current = await getCoordRow(db);
    if (!current) {
      return { ok: false, status: 500, body: { error: 'Coordination state not initialized' } };
    }
    if (current.authority_mode !== 'D1_ACTIVE') {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'AUTHORITY_NOT_ACTIVE',
          authorityMode: current.authority_mode,
          reason: `D1 coordination authority is ${current.authority_mode}; refusing lease acquisition`,
        },
      };
    }
    return {
      ok: false,
      status: 409,
      body: {
        error: 'LEASE_CONFLICT',
        lease: rowToLease(current),
        leaseEpoch: current.lease_epoch,
        reason: `Collector lease held by ${current.lease_owner} until ${current.lease_expires_at_utc}`,
      },
    };
  }

  return readCoordSnapshot(db, nowMs);
}

export async function renewLeaseD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const runnerIdRaw = payload.runnerId;
  const expectedEpoch = payload.expectedEpoch;
  const extensionRaw = payload.extensionSeconds ?? DEFAULT_LEASE_TTL_SECONDS;
  if (!isNonEmptyString(runnerIdRaw, 128) || !isSafePositiveInt(expectedEpoch)) {
    return { ok: false, status: 400, body: { error: 'runnerId and positive integer expectedEpoch are required' } };
  }
  const runnerId = runnerIdRaw.trim();
  if (
    typeof extensionRaw !== 'number' ||
    !Number.isSafeInteger(extensionRaw) ||
    extensionRaw < MIN_LEASE_TTL_SECONDS ||
    extensionRaw > MAX_LEASE_TTL_SECONDS
  ) {
    return { ok: false, status: 400, body: { error: 'Invalid extensionSeconds' } };
  }

  const nowIso = new Date(nowMs).toISOString();
  const expiresMs = nowMs + extensionRaw * 1000;
  const expiresIso = new Date(expiresMs).toISOString();

  const [updateRes] = await db.batch([
    db
      .prepare(
        `UPDATE coordination_state
         SET lease_expires_at_utc = ?,
             lease_expires_at_ms = ?,
             updated_at_utc = ?
         WHERE id = 1
           AND authority_mode = 'D1_ACTIVE'
           AND lease_owner = ?
           AND lease_epoch = ?
           AND lease_expires_at_ms IS NOT NULL
           AND lease_expires_at_ms > ?`
      )
      .bind(expiresIso, expiresMs, nowIso, runnerId, expectedEpoch, nowMs),
    db
      .prepare(
        `UPDATE collector_leases
         SET expires_at_utc = ?
         WHERE lease_id = ?
           AND owner_runner_id = ?
           AND version = ?
           AND EXISTS (
             SELECT 1 FROM coordination_state
             WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND lease_owner = ? AND lease_epoch = ? AND lease_expires_at_ms = ?
           )`
      )
      .bind(expiresIso, LEGACY_LEASE_ID, runnerId, expectedEpoch, runnerId, expectedEpoch, expiresMs),
  ]);

  if ((updateRes.meta?.changes ?? 0) !== 1) {
    const current = await getCoordRow(db);
    return {
      ok: false,
      status: 409,
      body: {
        error: current?.authority_mode !== 'D1_ACTIVE' ? 'AUTHORITY_NOT_ACTIVE' : 'LEASE_CONFLICT',
        authorityMode: current?.authority_mode ?? 'UNKNOWN',
        lease: current ? rowToLease(current) : null,
        leaseEpoch: current?.lease_epoch ?? 0,
        reason: 'Lease renewal rejected: authority inactive, owner mismatch, stale epoch, or expired lease',
      },
    };
  }

  const updated = await getCoordRow(db);
  return {
    ok: true,
    status: 200,
    body: {
      renewed: true,
      lease: updated ? rowToLease(updated) : null,
      leaseEpoch: updated?.lease_epoch ?? expectedEpoch,
    },
  };
}

export async function releaseLeaseD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const runnerIdRaw = payload.runnerId;
  const expectedEpoch = payload.expectedEpoch;
  if (!isNonEmptyString(runnerIdRaw, 128) || !isSafePositiveInt(expectedEpoch)) {
    return { ok: false, status: 400, body: { error: 'runnerId and positive integer expectedEpoch are required' } };
  }
  const runnerId = runnerIdRaw.trim();
  const nowIso = new Date(nowMs).toISOString();

  const [updateRes] = await db.batch([
    db
      .prepare(
        `UPDATE coordination_state
         SET lease_owner = NULL,
             lease_acquired_at_utc = NULL,
             lease_expires_at_utc = NULL,
             lease_expires_at_ms = NULL,
             updated_at_utc = ?
         WHERE id = 1
           AND authority_mode = 'D1_ACTIVE'
           AND lease_owner = ?
           AND lease_epoch = ?`
      )
      .bind(nowIso, runnerId, expectedEpoch),
    db
      .prepare(
        `DELETE FROM collector_leases
         WHERE lease_id = ?
           AND owner_runner_id = ?
           AND version = ?
           AND EXISTS (
             SELECT 1 FROM coordination_state
             WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND lease_owner IS NULL AND lease_epoch = ?
           )`
      )
      .bind(LEGACY_LEASE_ID, runnerId, expectedEpoch, expectedEpoch),
  ]);

  const released = (updateRes.meta?.changes ?? 0) === 1;
  const current = await getCoordRow(db);
  if (!released && current && current.authority_mode !== 'D1_ACTIVE') {
    return {
      ok: false,
      status: 409,
      body: {
        error: 'AUTHORITY_NOT_ACTIVE',
        authorityMode: current.authority_mode,
        reason: `D1 coordination authority is ${current.authority_mode}; lease release refused`,
      },
    };
  }

  return {
    ok: true,
    status: 200,
    body: {
      released,
      lease: current ? rowToLease(current) : null,
      leaseEpoch: current?.lease_epoch ?? 0,
    },
  };
}

export async function reserveRequestD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const runnerIdRaw = payload.runnerId;
  const expectedEpoch = payload.expectedEpoch;
  const endpointRaw = payload.endpoint;
  const requestIdRaw = payload.requestId;

  if (!isNonEmptyString(runnerIdRaw, 128) || !isSafePositiveInt(expectedEpoch) || !isNonEmptyString(endpointRaw, 256)) {
    return { ok: false, status: 400, body: { error: 'runnerId, positive integer expectedEpoch, and endpoint are required' } };
  }
  const runnerId = runnerIdRaw.trim();
  const endpoint = endpointRaw.trim();
  const requestId =
    isNonEmptyString(requestIdRaw, 64) ? requestIdRaw.trim() : crypto.randomUUID().replace(/-/g, '').slice(0, 12);
  const requestKey = `id:${requestId}`;
  const nowIso = new Date(nowMs).toISOString();
  const cutoffMs = nowMs - ROLLING_WINDOW_MS;
  const budgetDate = utcDateStr(nowMs);

  // Single atomic guarded INSERT: rejects inside the SQLite write lock if ANY invariant fails.
  const [insertRes] = await db.batch([
    db
      .prepare(
        `INSERT OR IGNORE INTO upstream_request_history (
           request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc
         )
         SELECT ?, ?, ?, ?, ?, ?, 'RESERVED', ?
         FROM coordination_state c
         WHERE c.id = 1
           AND c.authority_mode = 'D1_ACTIVE'
           AND c.circuit_breaker_tripped = 0
           AND (c.cooldown_until_ms IS NULL OR c.cooldown_until_ms <= ?)
           AND c.lease_owner = ?
           AND c.lease_epoch = ?
           AND c.lease_expires_at_ms IS NOT NULL
           AND c.lease_expires_at_ms > ?
           AND (SELECT COUNT(*) FROM upstream_request_history h WHERE h.requested_at_ms >= ?) < c.daily_limit
           AND NOT EXISTS (SELECT 1 FROM upstream_request_history WHERE requested_at_ms > ?)`
      )
      .bind(requestKey, requestId, nowIso, nowMs, endpoint, runnerId, nowIso, nowMs, runnerId,
        expectedEpoch, nowMs, cutoffMs, nowMs - MIN_REQUEST_SPACING_MS),
    db
      .prepare(
        `INSERT INTO upstream_budget (budget_date, requests_used, requests_limit, circuit_breaker_tripped, updated_at_utc)
         SELECT ?,
                (SELECT COUNT(*) FROM upstream_request_history h WHERE h.requested_at_ms >= ?),
                c.daily_limit,
                c.circuit_breaker_tripped,
                ?
         FROM coordination_state c
         WHERE c.id = 1
           AND c.authority_mode = 'D1_ACTIVE'
           AND EXISTS (
             SELECT 1 FROM upstream_request_history
             WHERE request_key = ? AND requested_at_ms = ?
           )
         ON CONFLICT(budget_date) DO UPDATE SET
           requests_used = excluded.requests_used,
           requests_limit = excluded.requests_limit,
           circuit_breaker_tripped = excluded.circuit_breaker_tripped,
           updated_at_utc = excluded.updated_at_utc`
      )
      .bind(budgetDate, cutoffMs, nowIso, requestKey, nowMs),
  ]);

  if ((insertRes.meta?.changes ?? 0) !== 1) {
    const current = await getCoordRow(db);
    if (!current) {
      return { ok: false, status: 500, body: { error: 'Coordination state not initialized' } };
    }
    if (current.authority_mode !== 'D1_ACTIVE') {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'AUTHORITY_NOT_ACTIVE',
          authorityMode: current.authority_mode,
          reason: `D1 coordination authority is ${current.authority_mode}; reservation refused`,
        },
      };
    }
    if (
      current.circuit_breaker_tripped === 1 ||
      (current.cooldown_until_ms !== null && current.cooldown_until_ms > nowMs)
    ) {
      return {
        ok: false,
        status: 429,
        body: {
          error: 'COOLDOWN_ACTIVE',
          cooldownUntilUtc: current.cooldown_until_utc,
          circuitBreakerTripped: current.circuit_breaker_tripped === 1,
          reason: `Source circuit breaker/cooldown active until ${current.cooldown_until_utc || 'manual reset'}`,
        },
      };
    }
    if (
      current.lease_owner !== runnerId ||
      current.lease_epoch !== expectedEpoch ||
      current.lease_expires_at_ms === null ||
      current.lease_expires_at_ms <= nowMs
    ) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'LEASE_CONFLICT',
          lease: rowToLease(current),
          leaseEpoch: current.lease_epoch,
          reason: 'Lease ownership, epoch, or expiration check failed for reservation',
        },
      };
    }

    // Only allow idempotent success when authority, cooldown, breaker, lease, AND 24h window all pass!
    const dup = await db
      .prepare(
        `SELECT request_key, requested_at_utc, requested_at_ms, endpoint, runner_id, status
         FROM upstream_request_history WHERE request_key = ?`
      )
      .bind(requestKey)
      .first<{
        request_key: string;
        requested_at_utc: string;
        requested_at_ms: number;
        endpoint: string;
        runner_id: string;
        status: string;
      }>();

    if (dup) {
      if (dup.runner_id === runnerId && dup.endpoint === endpoint && dup.requested_at_ms >= cutoffMs) {
        const countRow = await db
          .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
          .bind(cutoffMs)
          .first<{ cnt: number }>();
        const used = countRow?.cnt ?? 0;
        return {
          ok: true,
          status: 200,
          body: {
            reserved: true,
            idempotent: true,
            requestId,
            requestsUsed24h: used,
            remainingRequests24h: Math.max(0, current.daily_limit - used),
            entry: {
              request_id: requestId,
              timestamp: dup.requested_at_utc,
              endpoint: dup.endpoint,
              runner_id: dup.runner_id,
              status: dup.status,
            },
          },
        };
      }
      return {
        ok: false,
        status: 409,
        body: {
          error: 'REQUEST_ID_CONFLICT',
          reason:
            dup.requested_at_ms < cutoffMs
              ? 'requestId already exists outside the active 24h window; supply a fresh requestId'
              : 'requestId already exists for a different runner or endpoint',
        },
      };
    }

    const countRow = await db
      .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
      .bind(cutoffMs)
      .first<{ cnt: number }>();
    const used = countRow?.cnt ?? 0;
    if (used < current.daily_limit) {
      const latest = await db
        .prepare('SELECT MAX(requested_at_ms) AS last_ms FROM upstream_request_history')
        .first<{ last_ms: number | null }>();
      const retryAfterMs = latest?.last_ms == null ? 0 : latest.last_ms + MIN_REQUEST_SPACING_MS - nowMs;
      if (retryAfterMs > 0) {
        return { ok: false, status: 429, body: { error: 'RATE_LIMITED', retryAfterMs } };
      }
      return { ok: false, status: 409, body: { error: 'RESERVATION_CONFLICT', reason: 'Reservation guard no longer matches current state' } };
    }
    return {
      ok: false,
      status: 429,
      body: {
        error: 'BUDGET_EXCEEDED',
        requestsUsed24h: used,
        dailyLimit: current.daily_limit,
        reason: `Rolling 24h upstream budget limit (${current.daily_limit}) reached (${used} used)`,
      },
    };
  }

  const countRow = await db
    .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
    .bind(cutoffMs)
    .first<{ cnt: number }>();
  const state = await getCoordRow(db);
  const used = countRow?.cnt ?? 0;
  const limit = state?.daily_limit ?? MAX_UPSTREAM_REQUESTS_PER_24H;

  return {
    ok: true,
    status: 200,
    body: {
      reserved: true,
      requestId,
      requestsUsed24h: used,
      remainingRequests24h: Math.max(0, limit - used),
      entry: {
        request_id: requestId,
        timestamp: nowIso,
        endpoint,
        runner_id: runnerId,
        status: 'RESERVED',
      },
    },
  };
}

export async function recordCooldownD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const durationRaw = payload.cooldownSeconds;
  const reason = typeof payload.reason === 'string' ? payload.reason.slice(0, 512) : null;
  const tripBreaker = payload.tripCircuitBreaker === true ? 1 : 0;

  if (
    typeof durationRaw !== 'number' ||
    !Number.isSafeInteger(durationRaw) ||
    durationRaw < 1 ||
    durationRaw > MAX_COOLDOWN_SECONDS
  ) {
    return {
      ok: false,
      status: 400,
      body: { error: `cooldownSeconds must be an integer between 1 and ${MAX_COOLDOWN_SECONDS}` },
    };
  }

  const nowIso = new Date(nowMs).toISOString();
  const nextMs = nowMs + durationRaw * 1000;
  const nextIso = new Date(nextMs).toISOString();

  const [updRes] = await db.batch([
    db
      .prepare(
        `UPDATE coordination_state
         SET cooldown_until_utc = CASE
               WHEN cooldown_until_ms IS NULL OR cooldown_until_ms < ? THEN ?
               ELSE cooldown_until_utc
             END,
             cooldown_until_ms = CASE
               WHEN cooldown_until_ms IS NULL OR cooldown_until_ms < ? THEN ?
               ELSE cooldown_until_ms
             END,
             cooldown_reason = CASE
               WHEN cooldown_until_ms IS NULL OR cooldown_until_ms < ? THEN COALESCE(?, cooldown_reason)
               ELSE cooldown_reason
             END,
             circuit_breaker_tripped = CASE WHEN ? = 1 THEN 1 ELSE circuit_breaker_tripped END,
             updated_at_utc = ?
         WHERE id = 1 AND authority_mode = 'D1_ACTIVE'`
      )
      .bind(nextMs, nextIso, nextMs, nextMs, nextMs, reason, tripBreaker, nowIso),
    db
      .prepare(
        `INSERT INTO source_cooldowns (source, cooldown_until_utc, consecutive_failures, last_error_msg, updated_at_utc)
         SELECT 'psx-dps', cooldown_until_utc, 1, cooldown_reason, ?
         FROM coordination_state
         WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND updated_at_utc = ?
         ON CONFLICT(source) DO UPDATE SET
           cooldown_until_utc = excluded.cooldown_until_utc,
           consecutive_failures = source_cooldowns.consecutive_failures + 1,
           last_error_msg = excluded.last_error_msg,
           updated_at_utc = excluded.updated_at_utc`
      )
      .bind(nowIso, nowIso),
  ]);

  if ((updRes.meta?.changes ?? 0) !== 1) {
    const current = await getCoordRow(db);
    return {
      ok: false,
      status: 409,
      body: {
        error: 'AUTHORITY_NOT_ACTIVE',
        authorityMode: current?.authority_mode ?? 'UNKNOWN',
        reason: `D1 coordination authority is ${current?.authority_mode ?? 'UNKNOWN'}; cooldown update refused`,
      },
    };
  }

  const current = await getCoordRow(db);
  return {
    ok: true,
    status: 200,
    body: {
      cooldownUntilUtc: current?.cooldown_until_utc ?? nextIso,
      cooldownReason: current?.cooldown_reason ?? reason,
      circuitBreakerTripped: current?.circuit_breaker_tripped === 1,
    },
  };
}

export async function updateHashesAndCyclesD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const snapshotHashes = payload.snapshotHashes;
  const semanticHashes = payload.semanticHashes;
  const upsertPendingCycles = payload.upsertPendingCycles;
  const clearPendingCycles = payload.clearPendingCycles;

  if (snapshotHashes !== undefined && !isStringMap(snapshotHashes)) {
    return { ok: false, status: 400, body: { error: 'snapshotHashes must be a string->string map' } };
  }
  if (semanticHashes !== undefined && !isStringMap(semanticHashes)) {
    return { ok: false, status: 400, body: { error: 'semanticHashes must be a string->string map' } };
  }
  if (upsertPendingCycles !== undefined && !isDictMap(upsertPendingCycles)) {
    return { ok: false, status: 400, body: { error: 'upsertPendingCycles must be a string->object map' } };
  }
  if (
    clearPendingCycles !== undefined &&
    (!Array.isArray(clearPendingCycles) || clearPendingCycles.some((c) => !isNonEmptyString(c, 256)))
  ) {
    return { ok: false, status: 400, body: { error: 'clearPendingCycles must be an array of non-empty strings' } };
  }

  const nowIso = new Date(nowMs).toISOString();
  const stmts: D1PreparedStatement[] = [
    // Guarded sentinel update proves authority_mode === 'D1_ACTIVE' atomically inside db.batch
    db
      .prepare(
        `UPDATE coordination_state SET updated_at_utc = ?
         WHERE id = 1 AND authority_mode = 'D1_ACTIVE'`
      )
      .bind(nowIso),
  ];

  // Every individual write statement is also guarded directly in SQL (zero TOCTOU)
  for (const [k, v] of Object.entries((snapshotHashes as Record<string, string>) || {})) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO coordination_hashes (hash_kind, dedup_key, sha256_value, updated_at_utc)
           SELECT 'SNAPSHOT', ?, ?, ?
           WHERE EXISTS (SELECT 1 FROM coordination_state WHERE id = 1 AND authority_mode = 'D1_ACTIVE')
           ON CONFLICT(hash_kind, dedup_key) DO UPDATE SET
             sha256_value = excluded.sha256_value,
             updated_at_utc = excluded.updated_at_utc`
        )
        .bind(k, v, nowIso)
    );
  }
  for (const [k, v] of Object.entries((semanticHashes as Record<string, string>) || {})) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO coordination_hashes (hash_kind, dedup_key, sha256_value, updated_at_utc)
           SELECT 'SEMANTIC', ?, ?, ?
           WHERE EXISTS (SELECT 1 FROM coordination_state WHERE id = 1 AND authority_mode = 'D1_ACTIVE')
           ON CONFLICT(hash_kind, dedup_key) DO UPDATE SET
             sha256_value = excluded.sha256_value,
             updated_at_utc = excluded.updated_at_utc`
        )
        .bind(k, v, nowIso)
    );
  }
  for (const [cycleId, entry] of Object.entries((upsertPendingCycles as Record<string, Record<string, unknown>>) || {})) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO coordination_pending_cycles (cycle_id, entry_json, updated_at_utc)
           SELECT ?, ?, ?
           WHERE EXISTS (SELECT 1 FROM coordination_state WHERE id = 1 AND authority_mode = 'D1_ACTIVE')
           ON CONFLICT(cycle_id) DO UPDATE SET
             entry_json = excluded.entry_json,
             updated_at_utc = excluded.updated_at_utc`
        )
        .bind(cycleId, JSON.stringify(entry), nowIso)
    );
  }
  for (const cycleId of (clearPendingCycles as string[]) || []) {
    stmts.push(
      db
        .prepare(
          `DELETE FROM coordination_pending_cycles
           WHERE cycle_id = ?
             AND EXISTS (SELECT 1 FROM coordination_state WHERE id = 1 AND authority_mode = 'D1_ACTIVE')`
        )
        .bind(cycleId)
    );
  }

  const results = await db.batch(stmts);
  if ((results[0].meta?.changes ?? 0) !== 1) {
    const current = await getCoordRow(db);
    return {
      ok: false,
      status: 409,
      body: {
        error: 'AUTHORITY_NOT_ACTIVE',
        authorityMode: current?.authority_mode ?? 'UNKNOWN',
        reason: `D1 coordination authority is ${current?.authority_mode ?? 'UNKNOWN'}; hash/cycle update refused`,
      },
    };
  }

  return { ok: true, status: 200, body: { updated: stmts.length - 1 } };
}

export async function executeCutoverActionD1(
  db: D1Database,
  payload: Record<string, unknown>,
  nowMs = Date.now()
): Promise<CoordOpResult> {
  const action = payload.action;
  const cutoverIdRaw = payload.cutoverId;
  const note = typeof payload.note === 'string' ? payload.note.slice(0, 512) : null;

  if (!isNonEmptyString(cutoverIdRaw, 128)) {
    return { ok: false, status: 400, body: { error: 'cutoverId is required' } };
  }
  const cutoverId = cutoverIdRaw.trim();
  if (action !== 'freeze' && action !== 'import' && action !== 'activate' && action !== 'rollback') {
    return { ok: false, status: 400, body: { error: "action must be one of 'freeze', 'import', 'activate', 'rollback'" } };
  }

  const current = await getCoordRow(db);
  if (!current) {
    return { ok: false, status: 500, body: { error: 'Coordination state not initialized' } };
  }

  const nowIso = new Date(nowMs).toISOString();
  const cutoffMs = nowMs - ROLLING_WINDOW_MS;

  if (action === 'freeze') {
    if (current.authority_mode === 'D1_ACTIVE') {
      return {
        ok: false,
        status: 409,
        body: { error: 'ALREADY_ACTIVE', reason: 'Cannot freeze an already active D1 authority; use rollback first' },
      };
    }
    if (current.authority_mode === 'FROZEN_FOR_CUTOVER') {
      if (current.cutover_id === cutoverId) {
        return { ok: true, status: 200, body: { authorityMode: current.authority_mode, cutoverId, idempotent: true } };
      }
      return {
        ok: false,
        status: 409,
        body: {
          error: 'CUTOVER_CONFLICT',
          reason: `Another cutover (${current.cutover_id}) is already frozen; roll back before starting ${cutoverId}`,
        },
      };
    }

    const [upd] = await db.batch([
      db
        .prepare(
          `UPDATE coordination_state
           SET authority_mode = 'FROZEN_FOR_CUTOVER',
               cutover_id = ?,
               cutover_source_sha = NULL,
               cutover_completed_at_utc = NULL,
               rollback_reason = NULL,
               updated_at_utc = ?
           WHERE id = 1 AND authority_mode = ?
             AND NOT EXISTS (SELECT 1 FROM coordination_cutover_log WHERE cutover_id = ? AND action = 'FREEZE')`
        )
        .bind(cutoverId, nowIso, current.authority_mode, cutoverId),
      db
        .prepare(
          `INSERT INTO coordination_cutover_log (
             cutover_id, action, previous_mode, next_mode, lease_epoch, cooldown_until_utc, note, recorded_at_utc
           )
           SELECT ?, 'FREEZE', ?, 'FROZEN_FOR_CUTOVER', lease_epoch, cooldown_until_utc, ?, ?
           FROM coordination_state
           WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ? AND changes() = 1`
        )
        .bind(cutoverId, current.authority_mode, note, nowIso, cutoverId),
    ]);
    if ((upd.meta?.changes ?? 0) !== 1) {
      return { ok: false, status: 409, body: { error: 'CUTOVER_CONFLICT', reason: 'Cutover ID was already used or authority changed concurrently' } };
    }
    return { ok: true, status: 200, body: { authorityMode: 'FROZEN_FOR_CUTOVER', cutoverId } };
  }

  if (action === 'import') {
    if (current.authority_mode !== 'FROZEN_FOR_CUTOVER' || current.cutover_id !== cutoverId) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'CUTOVER_NOT_FROZEN',
          authorityMode: current.authority_mode,
          reason: 'Cutover import requires FROZEN_FOR_CUTOVER matching the active cutoverId',
        },
      };
    }

    const sourceShaRaw = payload.sourceSha;
    if (!isNonEmptyString(sourceShaRaw, 128)) {
      return { ok: false, status: 400, body: { error: 'sourceSha is required for cutover import' } };
    }
    const sourceSha = sourceShaRaw.trim();

    const stateObj = payload.state;
    if (stateObj === null || typeof stateObj !== 'object' || Array.isArray(stateObj)) {
      return { ok: false, status: 400, body: { error: 'state object is required for cutover import' } };
    }
    const rawState = stateObj as Record<string, unknown>;

    const rawHistory = rawState.history;
    if (!Array.isArray(rawHistory)) {
      return { ok: false, status: 400, body: { error: 'state.history must be an array' } };
    }
    const rawEpoch = rawState.lease_epoch ?? 0;
    if (!isSafeNonNegativeInt(rawEpoch)) {
      return { ok: false, status: 400, body: { error: 'state.lease_epoch must be a non-negative integer' } };
    }
    const snapshotHashes = rawState.snapshot_hashes ?? {};
    const semanticHashes = rawState.semantic_hashes ?? {};
    const pendingCycles = rawState.pending_cycles ?? {};
    if (!isStringMap(snapshotHashes) || !isStringMap(semanticHashes) || !isDictMap(pendingCycles)) {
      return { ok: false, status: 400, body: { error: 'Invalid hashes or pending_cycles in import state' } };
    }

    const activeImported: Array<{
      requestKey: string;
      requestId: string | null;
      timestampIso: string;
      timestampMs: number;
      endpoint: string;
      runnerId: string;
      status: string;
    }> = [];
    const seenEntries = new Map<string, {
      requestKey: string;
      requestId: string | null;
      timestampIso: string;
      timestampMs: number;
      endpoint: string;
      runnerId: string;
      status: string;
    }>();

    for (const item of rawHistory) {
      if (!item || typeof item !== 'object' || Array.isArray(item)) {
        return { ok: false, status: 400, body: { error: 'Invalid history entry in import state' } };
      }
      const entry = item as Record<string, unknown>;
      const tsRaw = entry.timestamp;
      const endpointRaw = entry.endpoint;
      const runnerIdRaw = entry.runner_id;
      const reqId = typeof entry.request_id === 'string' && entry.request_id.trim() ? entry.request_id.trim() : null;
      const status = typeof entry.status === 'string' && entry.status.trim() ? entry.status.trim() : 'RESERVED';
      const tsMs = typeof tsRaw === 'string' ? parseUtcMs(tsRaw) : null;
      if (tsMs === null || !isNonEmptyString(endpointRaw, 256) || !isNonEmptyString(runnerIdRaw, 128)) {
        return { ok: false, status: 400, body: { error: 'Malformed history entry (timestamp/endpoint/runner_id)' } };
      }
      if (tsMs < cutoffMs) continue;
      const endpoint = endpointRaw.trim();
      const runnerId = runnerIdRaw.trim();
      const timestampIso = new Date(tsMs).toISOString();
      const requestKey = buildRequestKey({ request_id: reqId, timestamp: timestampIso, endpoint, runner_id: runnerId });
      const prev = seenEntries.get(requestKey);
      if (prev) {
        if (
          prev.timestampMs !== tsMs || prev.endpoint !== endpoint || prev.runnerId !== runnerId || prev.status !== status
        ) {
          return {
            ok: false,
            status: 400,
            body: {
              error: 'DUPLICATE_REQUEST_KEY_CONFLICT',
              reason: `Import history contains conflicting entries for request key ${requestKey}`,
            },
          };
        }
        continue;
      }
      const parsedEntry = { requestKey, requestId: reqId, timestampIso, timestampMs: tsMs, endpoint, runnerId, status };
      seenEntries.set(requestKey, parsedEntry);
      activeImported.push(parsedEntry);
    }

    const seenKeys = new Set(seenEntries.keys());

    // Pre-check downgrade, conflicting existing entries, & limit before constructing batch
    const importKeysJson = JSON.stringify([...seenKeys]);
    const existingRowsRes =
      activeImported.length > 0
        ? await db
            .prepare(
              `SELECT request_key, requested_at_ms, endpoint, runner_id, status
               FROM upstream_request_history
               WHERE requested_at_ms >= ? OR request_key IN (SELECT value FROM json_each(?))`
            )
            .bind(cutoffMs, importKeysJson)
            .all<{
              request_key: string;
              requested_at_ms: number;
              endpoint: string;
              runner_id: string;
              status: string;
            }>()
        : await db
            .prepare(
              `SELECT request_key, requested_at_ms, endpoint, runner_id, status
               FROM upstream_request_history
               WHERE requested_at_ms >= ?`
            )
            .bind(cutoffMs)
            .all<{
              request_key: string;
              requested_at_ms: number;
              endpoint: string;
              runner_id: string;
              status: string;
            }>();
    const existingRows = existingRowsRes.results || [];
    const existingByKey = new Map(existingRows.map((r) => [r.request_key, r]));
    for (const entry of activeImported) {
      const existing = existingByKey.get(entry.requestKey);
      if (
        existing &&
        (existing.requested_at_ms !== entry.timestampMs ||
          existing.endpoint !== entry.endpoint ||
          existing.runner_id !== entry.runnerId ||
          existing.status !== entry.status)
      ) {
        return {
          ok: false,
          status: 409,
          body: {
            error: 'CUTOVER_CONFLICT',
            reason: `Import entry conflicts with existing upstream_request_history row for ${entry.requestKey}`,
          },
        };
      }
    }
    const existingKeys = new Set(
      existingRows.filter((r) => r.requested_at_ms >= cutoffMs).map((r) => r.request_key)
    );
    const mergedCount = new Set([...existingKeys, ...seenKeys]).size;

    if (mergedCount > current.daily_limit) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'BUDGET_EXCEEDED',
          mergedCount,
          dailyLimit: current.daily_limit,
          reason: `Merged 24h history (${mergedCount}) exceeds daily limit (${current.daily_limit})`,
        },
      };
    }

    if (existingKeys.size > 0) {
      const missingFromImport = [...existingKeys].filter((k) => !seenKeys.has(k));
      if (missingFromImport.length > 0 && payload.allowMerge !== true) {
        return {
          ok: false,
          status: 409,
          body: {
            error: 'HISTORY_DOWNGRADE_REFUSED',
            missingCount: missingFromImport.length,
            reason: 'Import omits active 24h request entries already present in D1; pass allowMerge=true only for intentional union merge',
          },
        };
      }
    }

    // Cooldown monotonic merge (strict ISO-8601 validation via parseUtcMs)
    const importedCooldownRaw = rawState.cooldown_until;
    let importedCooldownMs: number | null = null;
    let importedCooldownIso: string | null = null;
    if (importedCooldownRaw !== undefined && importedCooldownRaw !== null) {
      if (typeof importedCooldownRaw !== 'string') {
        return { ok: false, status: 400, body: { error: 'state.cooldown_until must be an ISO string or null' } };
      }
      const impMs = parseUtcMs(importedCooldownRaw);
      if (impMs === null) {
        return { ok: false, status: 400, body: { error: 'Invalid state.cooldown_until timestamp' } };
      }
      importedCooldownMs = impMs;
      importedCooldownIso = new Date(impMs).toISOString();
    }
    const importedCooldownReason =
      typeof rawState.cooldown_reason === 'string' && rawState.cooldown_reason.trim()
        ? rawState.cooldown_reason.slice(0, 512)
        : null;
    const importedBreaker = rawState.circuit_breaker_tripped === true || rawState.circuit_breaker_tripped === 1 ? 1 : 0;

    // Lease validation (only unexpired active lease transferred; epoch floor always preserved)
    let transferLease = false;
    let nextLeaseOwner: string | null = null;
    let nextLeaseAcq: string | null = null;
    let nextLeaseExpIso: string | null = null;
    let nextLeaseExpMs: number | null = null;
    let maxImportedEpoch = rawEpoch;

    const rawLease = rawState.lease;
    if (rawLease !== undefined && rawLease !== null) {
      if (typeof rawLease !== 'object' || Array.isArray(rawLease)) {
        return { ok: false, status: 400, body: { error: 'state.lease must be an object or null' } };
      }
      const leaseObj = rawLease as Record<string, unknown>;
      const ownerRaw = leaseObj.owner;
      const expRaw = leaseObj.expires_at;
      const acqRaw = typeof leaseObj.acquired_at === 'string' ? leaseObj.acquired_at : nowIso;
      const leaseEpoch = leaseObj.epoch ?? leaseObj.fencing_token ?? 0;
      const expMs = typeof expRaw === 'string' ? parseUtcMs(expRaw) : null;
      if (!isNonEmptyString(ownerRaw, 128) || expMs === null || !isSafeNonNegativeInt(leaseEpoch)) {
        return { ok: false, status: 400, body: { error: 'Invalid state.lease object' } };
      }
      maxImportedEpoch = Math.max(maxImportedEpoch, leaseEpoch);
      if (expMs > nowMs) {
        const acquiredMs = parseUtcMs(acqRaw);
        if (leaseEpoch === 0 || leaseEpoch < rawEpoch || acquiredMs === null || acquiredMs >= expMs) {
          return { ok: false, status: 400, body: { error: 'Invalid active lease epoch or acquisition time' } };
        }
        transferLease = true;
        nextLeaseOwner = ownerRaw.trim();
        nextLeaseAcq = new Date(acquiredMs).toISOString();
        nextLeaseExpIso = new Date(expMs).toISOString();
        nextLeaseExpMs = expMs;
      }
    }

    // Build fully SQL-guarded atomic batch: EVERY write checks FROZEN_FOR_CUTOVER + cutover_id
    // AND history inserts enforce rolling 24h count < daily_limit inside SQLite write lock.
    const stmts: D1PreparedStatement[] = [];

    for (const h of activeImported) {
      stmts.push(
        db
          .prepare(
            `INSERT OR IGNORE INTO upstream_request_history (
               request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc
             )
             SELECT ?, ?, ?, ?, ?, ?, ?, ?
             FROM coordination_state c
             WHERE c.id = 1
               AND c.authority_mode = 'FROZEN_FOR_CUTOVER'
               AND c.cutover_id = ?
               AND (SELECT COUNT(*) FROM upstream_request_history hr WHERE hr.requested_at_ms >= ?) < c.daily_limit`
          )
          .bind(h.requestKey, h.requestId, h.timestampIso, h.timestampMs, h.endpoint, h.runnerId, h.status, nowIso, cutoverId, cutoffMs)
      );
    }

    for (const [k, v] of Object.entries(snapshotHashes as Record<string, string>)) {
      stmts.push(
        db
          .prepare(
            `INSERT INTO coordination_hashes (hash_kind, dedup_key, sha256_value, updated_at_utc)
             SELECT 'SNAPSHOT', ?, ?, ?
             WHERE EXISTS (
               SELECT 1 FROM coordination_state
               WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ?
             )
             ON CONFLICT(hash_kind, dedup_key) DO UPDATE SET
               sha256_value = excluded.sha256_value,
               updated_at_utc = excluded.updated_at_utc`
          )
          .bind(k, v, nowIso, cutoverId)
      );
    }

    for (const [k, v] of Object.entries(semanticHashes as Record<string, string>)) {
      stmts.push(
        db
          .prepare(
            `INSERT INTO coordination_hashes (hash_kind, dedup_key, sha256_value, updated_at_utc)
             SELECT 'SEMANTIC', ?, ?, ?
             WHERE EXISTS (
               SELECT 1 FROM coordination_state
               WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ?
             )
             ON CONFLICT(hash_kind, dedup_key) DO UPDATE SET
               sha256_value = excluded.sha256_value,
               updated_at_utc = excluded.updated_at_utc`
          )
          .bind(k, v, nowIso, cutoverId)
      );
    }

    for (const [cycleId, entry] of Object.entries(pendingCycles as Record<string, Record<string, unknown>>)) {
      stmts.push(
        db
          .prepare(
            `INSERT INTO coordination_pending_cycles (cycle_id, entry_json, updated_at_utc)
             SELECT ?, ?, ?
             WHERE EXISTS (
               SELECT 1 FROM coordination_state
               WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ?
             )
             ON CONFLICT(cycle_id) DO UPDATE SET
               entry_json = excluded.entry_json,
               updated_at_utc = excluded.updated_at_utc`
          )
          .bind(cycleId, JSON.stringify(entry), nowIso, cutoverId)
      );
    }

    // Record import provenance only if every active reservation matches inside the batch.
    const expectedHistory = JSON.stringify(activeImported.map((entry) => [
      entry.requestKey, entry.timestampMs, entry.endpoint, entry.runnerId, entry.status,
    ]));
    const updateStateIdx = stmts.length;
    stmts.push(
      db
        .prepare(
          `UPDATE coordination_state
           SET lease_owner = CASE
                 WHEN ? = 1 THEN ?
                 WHEN lease_expires_at_ms IS NOT NULL AND lease_expires_at_ms <= ? THEN NULL
                 ELSE lease_owner
               END,
               lease_acquired_at_utc = CASE
                 WHEN ? = 1 THEN ?
                 WHEN lease_expires_at_ms IS NOT NULL AND lease_expires_at_ms <= ? THEN NULL
                 ELSE lease_acquired_at_utc
               END,
               lease_expires_at_utc = CASE
                 WHEN ? = 1 THEN ?
                 WHEN lease_expires_at_ms IS NOT NULL AND lease_expires_at_ms <= ? THEN NULL
                 ELSE lease_expires_at_utc
               END,
               lease_expires_at_ms = CASE
                 WHEN ? = 1 THEN ?
                 WHEN lease_expires_at_ms IS NOT NULL AND lease_expires_at_ms <= ? THEN NULL
                 ELSE lease_expires_at_ms
               END,
               lease_epoch = MAX(lease_epoch, ?),
               cooldown_until_utc = CASE
                 WHEN ? IS NOT NULL AND (cooldown_until_ms IS NULL OR cooldown_until_ms < ?) THEN ?
                 ELSE cooldown_until_utc
               END,
               cooldown_until_ms = CASE
                 WHEN ? IS NOT NULL AND (cooldown_until_ms IS NULL OR cooldown_until_ms < ?) THEN ?
                 ELSE cooldown_until_ms
               END,
               cooldown_reason = CASE
                 WHEN ? IS NOT NULL AND (cooldown_until_ms IS NULL OR cooldown_until_ms < ?) THEN COALESCE(?, cooldown_reason)
                 ELSE cooldown_reason
               END,
               circuit_breaker_tripped = MAX(circuit_breaker_tripped, ?),
               cutover_source_sha = ?,
               updated_at_utc = ?
           WHERE id = 1
             AND authority_mode = 'FROZEN_FOR_CUTOVER'
             AND cutover_id = ?
             AND (
               (? = 0 AND (lease_owner IS NULL OR lease_expires_at_ms <= ? OR ? <= lease_epoch))
               OR
               (? = 1 AND (
                 ? > lease_epoch
                 OR (? = lease_epoch AND lease_owner = ? AND lease_acquired_at_utc = ?
                     AND lease_expires_at_ms = ?)
               ))
             )
             AND NOT EXISTS (
               SELECT 1 FROM json_each(?) expected
               WHERE NOT EXISTS (
                 SELECT 1 FROM upstream_request_history actual
                 WHERE actual.request_key = json_extract(expected.value, '$[0]')
                   AND actual.requested_at_ms = json_extract(expected.value, '$[1]')
                   AND actual.endpoint = json_extract(expected.value, '$[2]')
                   AND actual.runner_id = json_extract(expected.value, '$[3]')
                   AND actual.status = json_extract(expected.value, '$[4]')
               )
             )`
        )
        .bind(
          transferLease ? 1 : 0, nextLeaseOwner, nowMs,
          transferLease ? 1 : 0, nextLeaseAcq, nowMs,
          transferLease ? 1 : 0, nextLeaseExpIso, nowMs,
          transferLease ? 1 : 0, nextLeaseExpMs, nowMs,
          maxImportedEpoch,
          importedCooldownMs, importedCooldownMs, importedCooldownIso,
          importedCooldownMs, importedCooldownMs, importedCooldownMs,
          importedCooldownMs, importedCooldownMs, importedCooldownReason,
          importedBreaker,
          sourceSha,
          nowIso,
          cutoverId,
          transferLease ? 1 : 0, nowMs, maxImportedEpoch,
          transferLease ? 1 : 0, maxImportedEpoch, maxImportedEpoch, nextLeaseOwner, nextLeaseAcq, nextLeaseExpMs,
          expectedHistory
        )
    );

    stmts.push(
      db
        .prepare(
          `INSERT INTO coordination_cutover_log (
             cutover_id, action, previous_mode, next_mode, source_sha,
             history_count, lease_epoch, cooldown_until_utc, note, recorded_at_utc
           )
           SELECT ?, 'IMPORT', 'FROZEN_FOR_CUTOVER', 'FROZEN_FOR_CUTOVER', cutover_source_sha,
                  (SELECT COUNT(*) FROM upstream_request_history h WHERE h.requested_at_ms >= ?),
                  lease_epoch, cooldown_until_utc, ?, ?
           FROM coordination_state
           WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ? AND changes() = 1`
        )
        .bind(cutoverId, cutoffMs, note, nowIso, cutoverId)
    );

    // Abort and roll back the ENTIRE db.batch() transaction (including earlier history/hash/cycle
    // inserts) if the guarded state update or IMPORT audit insert did not affect exactly 1 row.
    // Zero-row UPDATE/INSERT statements alone do NOT trigger rollback in SQLite or Cloudflare D1.
    stmts.push(
      db.prepare(
        `INSERT INTO coordination_state (
           id, authority_mode, daily_limit, lease_epoch, circuit_breaker_tripped, updated_at_utc
         )
         SELECT 2, 'INVALID', 0, -1, 0, '' WHERE changes() != 1`
      )
    );

    let results: D1Result<unknown>[];
    try {
      results = await db.batch(stmts);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/CHECK constraint|SQLITE_CONSTRAINT_CHECK/i.test(msg)) {
        return {
          ok: false,
          status: 409,
          body: {
            error: 'CUTOVER_CONFLICT',
            reason: 'Cutover state, lease fence or active reservation conflicted during import; entire batch rolled back',
          },
        };
      }
      throw err;
    }
    if ((results[updateStateIdx].meta?.changes ?? 0) !== 1) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'CUTOVER_CONFLICT',
          reason: 'Cutover changed or an active reservation did not match; import completion was not recorded',
        },
      };
    }

    const updated = await getCoordRow(db);
    const countRow = await db
      .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
      .bind(cutoffMs)
      .first<{ cnt: number }>();
    const actualCount = countRow?.cnt ?? 0;
    const limit = updated?.daily_limit ?? current.daily_limit;

    // Verify all intended imported keys were actually stored (catches concurrent limit saturation)
    const afterKeysRes = await db
      .prepare('SELECT request_key FROM upstream_request_history WHERE requested_at_ms >= ?')
      .bind(cutoffMs)
      .all<{ request_key: string }>();
    const afterKeys = new Set((afterKeysRes.results || []).map((r) => r.request_key));
    const droppedKeys = [...seenKeys].filter((k) => !afterKeys.has(k));
    if (droppedKeys.length > 0) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'BUDGET_EXCEEDED',
          dailyLimit: limit,
          droppedCount: droppedKeys.length,
          reason: `Concurrent import saturated rolling 24h budget (${limit}); ${droppedKeys.length} entries could not be imported`,
        },
      };
    }

    return {
      ok: true,
      status: 200,
      body: {
        imported: true,
        cutoverId,
        sourceSha,
        activeHistoryCount: actualCount,
        remainingRequests24h: Math.max(0, limit - actualCount),
        leaseEpoch: updated?.lease_epoch ?? maxImportedEpoch,
        cooldownUntilUtc: updated?.cooldown_until_utc ?? null,
        circuitBreakerTripped: updated?.circuit_breaker_tripped === 1,
        activeLeaseTransferred: Boolean(updated?.lease_owner),
      },
    };
  }

  if (action === 'activate') {
    if (current.authority_mode === 'D1_ACTIVE' && current.cutover_id === cutoverId) {
      return { ok: true, status: 200, body: { authorityMode: 'D1_ACTIVE', cutoverId, idempotent: true } };
    }
    if (current.authority_mode !== 'FROZEN_FOR_CUTOVER' || current.cutover_id !== cutoverId) {
      return {
        ok: false,
        status: 409,
        body: { error: 'CUTOVER_NOT_FROZEN', reason: 'Activation requires FROZEN_FOR_CUTOVER matching cutoverId' },
      };
    }

    const importLog = await db
      .prepare("SELECT id FROM coordination_cutover_log WHERE cutover_id = ? AND action = 'IMPORT' AND source_sha = ? LIMIT 1")
      .bind(cutoverId, current.cutover_source_sha)
      .first<{ id: number }>();
    if (!importLog) {
      return {
        ok: false,
        status: 409,
        body: {
          error: 'IMPORT_REQUIRED',
          reason: 'Cannot activate D1 authority without a prior cutover IMPORT preserving state',
        },
      };
    }

    const [upd] = await db.batch([
      db
        .prepare(
          `UPDATE coordination_state
           SET authority_mode = 'D1_ACTIVE',
               cutover_completed_at_utc = ?,
               rollback_reason = NULL,
               updated_at_utc = ?
           WHERE id = 1 AND authority_mode = 'FROZEN_FOR_CUTOVER' AND cutover_id = ?
             AND EXISTS (SELECT 1 FROM coordination_cutover_log
                         WHERE cutover_id = ? AND action = 'IMPORT' AND source_sha = cutover_source_sha)`
        )
        .bind(nowIso, nowIso, cutoverId, cutoverId),
      db
        .prepare(
          `INSERT INTO coordination_cutover_log (
             cutover_id, action, previous_mode, next_mode, source_sha,
             history_count, lease_epoch, cooldown_until_utc, note, recorded_at_utc
           )
           SELECT ?, 'ACTIVATE', 'FROZEN_FOR_CUTOVER', 'D1_ACTIVE', cutover_source_sha,
                  (SELECT COUNT(*) FROM upstream_request_history h WHERE h.requested_at_ms >= ?),
                  lease_epoch, cooldown_until_utc, ?, ?
           FROM coordination_state
           WHERE id = 1 AND authority_mode = 'D1_ACTIVE' AND cutover_id = ? AND changes() = 1`
        )
        .bind(cutoverId, cutoffMs, note, nowIso, cutoverId),
    ]);

    if ((upd.meta?.changes ?? 0) !== 1) {
      return { ok: false, status: 409, body: { error: 'CUTOVER_CONFLICT', reason: 'Concurrent activation conflict' } };
    }

    const updated = await getCoordRow(db);
    const countRow = await db
      .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
      .bind(cutoffMs)
      .first<{ cnt: number }>();
    const used = countRow?.cnt ?? 0;

    return {
      ok: true,
      status: 200,
      body: {
        authorityMode: 'D1_ACTIVE',
        cutoverId,
        activeHistoryCount: used,
        remainingRequests24h: Math.max(0, (updated?.daily_limit ?? current.daily_limit) - used),
        leaseEpoch: updated?.lease_epoch ?? current.lease_epoch,
        cooldownUntilUtc: updated?.cooldown_until_utc ?? null,
      },
    };
  }

  // Roll back only the named cutover. A delayed request cannot change a newer authority.
  if (current.cutover_id !== cutoverId || current.authority_mode === 'LEGACY_GITHUB') {
    return {
      ok: false,
      status: 409,
      body: { error: 'CUTOVER_CONFLICT', reason: 'Rollback requires the current cutover ID' },
    };
  }

  const idempotent = current.authority_mode === 'ROLLED_BACK';
  if (!idempotent) {
    const [upd] = await db.batch([
      db
        .prepare(
          `UPDATE coordination_state
           SET authority_mode = 'ROLLED_BACK',
               rollback_reason = ?,
               updated_at_utc = ?
           WHERE id = 1 AND cutover_id = ? AND authority_mode = ?`
        )
        .bind(note || 'Controlled rollback requested', nowIso, cutoverId, current.authority_mode),
      db
        .prepare(
          `INSERT INTO coordination_cutover_log (
             cutover_id, action, previous_mode, next_mode, source_sha,
             history_count, lease_epoch, cooldown_until_utc, note, recorded_at_utc
           )
           SELECT ?, 'ROLLBACK', ?, 'ROLLED_BACK', cutover_source_sha,
                  (SELECT COUNT(*) FROM upstream_request_history h WHERE h.requested_at_ms >= ?),
                  lease_epoch, cooldown_until_utc, ?, ?
           FROM coordination_state
           WHERE id = 1 AND authority_mode = 'ROLLED_BACK' AND cutover_id = ? AND changes() = 1`
        )
        .bind(cutoverId, current.authority_mode, cutoffMs, note, nowIso, cutoverId),
    ]);

    if ((upd.meta?.changes ?? 0) !== 1) {
      return { ok: false, status: 409, body: { error: 'CUTOVER_CONFLICT', reason: 'Concurrent rollback conflict' } };
    }
  }

  const snapshot = await readCoordSnapshot(db, nowMs);
  if (!snapshot.ok || snapshot.body.authorityMode !== 'ROLLED_BACK' || snapshot.body.cutoverId !== cutoverId) {
    return { ok: false, status: 409, body: { error: 'CUTOVER_CONFLICT', reason: 'Rollback export no longer matches the current cutover' } };
  }
  return {
    ok: true,
    status: 200,
    body: {
      rolledBack: true,
      cutoverId,
      authorityMode: 'ROLLED_BACK',
      exportState: snapshot.body,
      ...(idempotent ? { idempotent: true } : {}),
    },
  };
}
