import { describe, it, expect, afterEach, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import app from '../index';
import { applyMigrations, splitSqlStatements } from '../db/migrations';
import { parseUtcMs } from '../coordination';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const MIGRATION_0001 = readFileSync(resolve(__dirname, '../../migrations/0001_initial_schema.sql'), 'utf8');
const MIGRATION_0002 = readFileSync(resolve(__dirname, '../../migrations/0002_coordination_cutover.sql'), 'utf8');

describe('D1 Versioned Migrations & Shared Coordination Cutover (M3-02)', () => {
  const TEST_SECRET = 'super-secret-hmac-key-for-m302-test-32';
  const ACCESS_ID = 'test-cf-client-id';
  const ACCESS_SECRET = 'test-cf-client-secret';

  const openHandles: SqliteD1Handle[] = [];
  const makeMigratedDb = async () => {
    const h = createSqliteD1({ skipSchema: true });
    openHandles.push(h);
    await applyMigrations(h.db, [
      { version: '0001_initial_schema', sql: MIGRATION_0001 },
      { version: '0002_coordination_cutover', sql: MIGRATION_0002 },
    ]);
    return h;
  };

  afterEach(() => {
    vi.useRealTimers();
    while (openHandles.length > 0) {
      openHandles.pop()?.close();
    }
  });

  async function callCoord(
    env: Record<string, unknown>,
    path: string,
    payload: Record<string, unknown>,
    opts?: {
      nonce?: string;
      timestamp?: number;
      skipAccess?: boolean;
      badSignature?: boolean;
      query?: string;
    }
  ) {
    const timestamp = opts?.timestamp ?? Math.floor(Date.now() / 1000);
    const nonce = opts?.nonce ?? `nonce-${crypto.randomUUID().replace(/-/g, '')}`;
    const bodyObj = { ...payload, timestamp, nonce };
    const body = JSON.stringify(bodyObj);
    const { signature, bodySha256 } = await signIngestRequest({
      secret: TEST_SECRET,
      method: 'POST',
      path,
      timestamp,
      nonce,
      body,
    });
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      'X-Ingest-Signature': opts?.badSignature ? '0'.repeat(64) : signature,
      'X-Ingest-Timestamp': String(timestamp),
      'X-Ingest-Nonce': nonce,
      'X-Ingest-Body-SHA256': bodySha256,
    };
    if (!opts?.skipAccess) {
      headers['CF-Access-Client-Id'] = ACCESS_ID;
      headers['CF-Access-Client-Secret'] = ACCESS_SECRET;
    }
    const url = opts?.query ? `${path}${opts.query}` : path;
    return app.request(url, { method: 'POST', headers, body }, env);
  }

  function makeEnv(db?: D1Database) {
    return {
      CLOUDFLARE_CLIENT_ID: ACCESS_ID,
      CLOUDFLARE_CLIENT_SECRET: ACCESS_SECRET,
      INGEST_HMAC_SECRET: TEST_SECRET,
      ...(db ? { DB: db, KV: createMockKV() } : {}),
    };
  }

  it('applies versioned migrations idempotently and rejects checksum tampering', async () => {
    const h = createSqliteD1({ skipSchema: true });
    openHandles.push(h);

    const first = await applyMigrations(h.db, [
      { version: '0002_coordination_cutover', sql: MIGRATION_0002 },
      { version: '0001_initial_schema', sql: MIGRATION_0001 },
    ]);
    expect(first.applied).toEqual(['0001_initial_schema', '0002_coordination_cutover']);
    expect(first.skipped).toEqual([]);

    const second = await applyMigrations(h.db, [
      { version: '0001_initial_schema', sql: MIGRATION_0001 },
      { version: '0002_coordination_cutover', sql: MIGRATION_0002 },
    ]);
    expect(second.applied).toEqual([]);
    expect(second.skipped).toEqual(['0001_initial_schema', '0002_coordination_cutover']);

    await expect(
      applyMigrations(h.db, [
        { version: '0001_initial_schema', sql: `${MIGRATION_0001}\n-- tampered` },
      ])
    ).rejects.toThrow(/checksum mismatch/i);
  });

  it('enforces Access, HMAC v2, query-string block, D1 requirement, and nonce replay on /v1/admin/coord/*', async () => {
    const { db } = await makeMigratedDb();
    const env = makeEnv(db);

    const noAccess = await callCoord(env, '/v1/admin/coord/state', {}, { skipAccess: true });
    expect(noAccess.status).toBe(403);

    const badSig = await callCoord(env, '/v1/admin/coord/state', {}, { badSignature: true });
    expect(badSig.status).toBe(401);

    const withQuery = await callCoord(env, '/v1/admin/coord/state', {}, { query: '?foo=bar' });
    expect(withQuery.status).toBe(400);

    const noDb = await callCoord(makeEnv(undefined), '/v1/admin/coord/state', {});
    expect(noDb.status).toBe(500);

    const replayNonce = 'fixed-coord-replay-nonce-001';
    const first = await callCoord(env, '/v1/admin/coord/state', {}, { nonce: replayNonce });
    expect(first.status).toBe(200);
    const replay = await callCoord(env, '/v1/admin/coord/state', {}, { nonce: replayNonce });
    expect(replay.status).toBe(401);
    const replayBody = (await replay.json()) as any;
    expect(replayBody.reason).toContain('replay');
  });

  it('refuses split-authority mutations before cutover activation and after rollback', async () => {
    const { db } = await makeMigratedDb();
    const env = makeEnv(db);

    // Default state is LEGACY_GITHUB
    const stateRes = await callCoord(env, '/v1/admin/coord/state', {});
    expect(stateRes.status).toBe(200);
    const init = (await stateRes.json()) as any;
    expect(init.authorityMode).toBe('LEGACY_GITHUB');

    // Lease acquire, reserve, and hash update MUST fail closed (409 AUTHORITY_NOT_ACTIVE)
    const acq = await callCoord(env, '/v1/admin/coord/lease/acquire', { runnerId: 'r1', ttlSeconds: 60 });
    expect(acq.status).toBe(409);
    expect(((await acq.json()) as any).error).toBe('AUTHORITY_NOT_ACTIVE');

    const resv = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'r1',
      expectedEpoch: 1,
      endpoint: '/market-watch',
    });
    expect(resv.status).toBe(409);
    expect(((await resv.json()) as any).error).toBe('AUTHORITY_NOT_ACTIVE');

    const hashes = await callCoord(env, '/v1/admin/coord/hashes', { snapshotHashes: { 'psx-dps:2026-12-30': 'abc' } });
    expect(hashes.status).toBe(409);
    expect(((await hashes.json()) as any).error).toBe('AUTHORITY_NOT_ACTIVE');

    // Cannot activate without freeze/import
    const prematureActivate = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'activate',
      cutoverId: 'cut-1',
    });
    expect(prematureActivate.status).toBe(409);

    // Cannot import without freeze
    const prematureImport = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cut-1',
      sourceSha: 'deadbeef',
      state: { history: [], lease_epoch: 1 },
    });
    expect(prematureImport.status).toBe(409);
  });

  it('executes controlled cutover preserving 24h history, epoch, cooldown, hashes and enforces 250 cap', async () => {
    const { db } = await makeMigratedDb();
    const env = makeEnv(db);
    const now = Date.now();

    // Seed 248 active requests + 2 expired (>24h) requests
    const seededHistory = [
      ...Array.from({ length: 248 }, (_, i) => ({
        request_id: `legacy-${i}`,
        timestamp: new Date(now - (i + 1) * 60_000).toISOString(),
        endpoint: '/market-watch',
        runner_id: 'legacy-runner',
        status: 'RESERVED',
      })),
      {
        request_id: 'expired-1',
        timestamp: new Date(now - 25 * 3600_000).toISOString(),
        endpoint: '/old',
        runner_id: 'legacy-runner',
        status: 'RESERVED',
      },
      {
        request_id: 'expired-2',
        timestamp: new Date(now - 30 * 3600_000).toISOString(),
        endpoint: '/old',
        runner_id: 'legacy-runner',
        status: 'RESERVED',
      },
    ];

    const freezeRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'freeze',
      cutoverId: 'cutover-m302-01',
      note: 'Stopping collectors for controlled D1 cutover',
    });
    expect(freezeRes.status).toBe(200);
    expect(((await freezeRes.json()) as any).authorityMode).toBe('FROZEN_FOR_CUTOVER');

    // Cannot activate before import
    const activateNoImport = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'activate',
      cutoverId: 'cutover-m302-01',
    });
    expect(activateNoImport.status).toBe(409);
    expect(((await activateNoImport.json()) as any).error).toBe('IMPORT_REQUIRED');

    const activeCooldownIso = new Date(now + 2_000).toISOString();
    const importRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-m302-01',
      sourceSha: 'abc123def456',
      state: {
        history: seededHistory,
        lease: {
          owner: 'legacy-runner',
          epoch: 7,
          acquired_at: new Date(now - 60_000).toISOString(),
          expires_at: new Date(now - 5_000).toISOString(), // expired: must NOT transfer active lease, MUST floor epoch=7
        },
        lease_epoch: 7,
        cooldown_until: activeCooldownIso,
        snapshot_hashes: { 'psx-dps:2026-12-30': '1111' },
        semantic_hashes: { 'psx-dps:snapshot:2026-12-30:REGULAR': '2222' },
        pending_cycles: { 'cycle-9': { status: 'INGEST_PENDING' } },
      },
    });
    expect(importRes.status).toBe(200);
    const impBody = (await importRes.json()) as any;
    expect(impBody.activeHistoryCount).toBe(248);
    expect(impBody.remainingRequests24h).toBe(2);
    expect(impBody.leaseEpoch).toBe(7);
    expect(impBody.activeLeaseTransferred).toBe(false);

    // Refuse history downgrade import omitting existing active entries
    const downgradeRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-m302-01',
      sourceSha: 'reset-attempt',
      state: { history: [], lease_epoch: 0 },
    });
    expect(downgradeRes.status).toBe(409);
    expect(((await downgradeRes.json()) as any).error).toBe('HISTORY_DOWNGRADE_REFUSED');

    // Refuse over-limit import (>250)
    const overLimitHistory = [
      ...seededHistory.slice(0, 248),
      ...Array.from({ length: 5 }, (_, i) => ({
        request_id: `extra-${i}`,
        timestamp: new Date(now - 10_000 - i * 1000).toISOString(),
        endpoint: '/extra',
        runner_id: 'legacy-runner',
      })),
    ];
    const overRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-m302-01',
      sourceSha: 'over-limit',
      state: { history: overLimitHistory, lease_epoch: 7 },
    });
    expect(overRes.status).toBe(409);
    expect(((await overRes.json()) as any).error).toBe('BUDGET_EXCEEDED');

    // Activate D1 single authority
    const actRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'activate',
      cutoverId: 'cutover-m302-01',
    });
    expect(actRes.status).toBe(200);
    const actBody = (await actRes.json()) as any;
    expect(actBody.authorityMode).toBe('D1_ACTIVE');
    expect(actBody.activeHistoryCount).toBe(248);

    // Acquire lease -> monotonic epoch MUST be 8 (7 + 1)!
    const acqRes = await callCoord(env, '/v1/admin/coord/lease/acquire', {
      runnerId: 'd1-runner-1',
      ttlSeconds: 300,
    });
    expect(acqRes.status).toBe(200);
    const acqBody = (await acqRes.json()) as any;
    expect(acqBody.leaseEpoch).toBe(8);
    expect(acqBody.lease.owner).toBe('d1-runner-1');
    expect(acqBody.requestsUsed24h).toBe(248);
    expect(acqBody.snapshotHashes['psx-dps:2026-12-30']).toBe('1111');
    expect(acqBody.semanticHashes['psx-dps:snapshot:2026-12-30:REGULAR']).toBe('2222');
    expect(acqBody.pendingCycles['cycle-9']).toEqual({ status: 'INGEST_PENDING' });

    // Competing runner cannot acquire while d1-runner-1 holds lease
    const competeRes = await callCoord(env, '/v1/admin/coord/lease/acquire', {
      runnerId: 'd1-runner-2',
      ttlSeconds: 300,
    });
    expect(competeRes.status).toBe(409);
    expect(((await competeRes.json()) as any).error).toBe('LEASE_CONFLICT');

    // Cooldown from legacy import MUST block reservation (429 COOLDOWN_ACTIVE)
    const blockedByCooldown = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/market-watch',
      requestId: 'req-cooldown',
    });
    expect(blockedByCooldown.status).toBe(429);
    expect(((await blockedByCooldown.json()) as any).error).toBe('COOLDOWN_ACTIVE');

    // Clear cooldown in test DB via SQL to test exact 249/250 reservation boundary cleanly
    await db
      .prepare('UPDATE coordination_state SET cooldown_until_utc = NULL, cooldown_until_ms = NULL WHERE id = 1')
      .run();

    // Reserve 249th request (pin clock to deterministically test 1000ms spacing)
    vi.useFakeTimers();
    vi.setSystemTime(now);
    const r249 = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/market-watch',
      requestId: 'req-249',
    });
    expect(r249.status).toBe(200);
    expect(((await r249.json()) as any).requestsUsed24h).toBe(249);

    // Distinct reservation within 1ms MUST be rate-limited (429 RATE_LIMITED)
    const tooFast = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/indices',
      requestId: 'req-too-fast',
    });
    expect(tooFast.status).toBe(429);
    const tooFastBody = (await tooFast.json()) as any;
    expect(tooFastBody.error).toBe('RATE_LIMITED');
    expect(tooFastBody.retryAfterMs).toBe(1000);

    // Idempotent retry of req-249 within 1ms MUST still succeed without double-counting
    const r249Dup = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/market-watch',
      requestId: 'req-249',
    });
    expect(r249Dup.status).toBe(200);
    const dupBody = (await r249Dup.json()) as any;
    expect(dupBody.idempotent).toBe(true);
    expect(dupBody.requestsUsed24h).toBe(249);

    // Conflicting reuse of req-249 by another endpoint MUST fail (409 REQUEST_ID_CONFLICT)
    const r249Conflict = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/indices',
      requestId: 'req-249',
    });
    expect(r249Conflict.status).toBe(409);

    // 999ms later is still inside spacing window
    vi.setSystemTime(now + 999);
    const stillTooFast = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/indices',
      requestId: 'req-too-fast-999',
    });
    expect(stillTooFast.status).toBe(429);
    expect(((await stillTooFast.json()) as any).retryAfterMs).toBe(1);

    // Stale epoch reservation MUST fail (409 LEASE_CONFLICT)
    vi.setSystemTime(now + 1000);
    const staleResv = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 7,
      endpoint: '/indices',
      requestId: 'req-stale',
    });
    expect(staleResv.status).toBe(409);
    expect(((await staleResv.json()) as any).error).toBe('LEASE_CONFLICT');

    // Reserve 250th request after 1000ms spacing window
    const r250 = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/indices',
      requestId: 'req-250',
    });
    expect(r250.status).toBe(200);
    const r250Body = (await r250.json()) as any;
    expect(r250Body.requestsUsed24h).toBe(250);
    expect(r250Body.remainingRequests24h).toBe(0);

    // 251st request MUST be rejected with 429 BUDGET_EXCEEDED
    const r251 = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/indices',
      requestId: 'req-251',
    });
    expect(r251.status).toBe(429);
    expect(((await r251.json()) as any).error).toBe('BUDGET_EXCEEDED');
    vi.useRealTimers();

    // Monotonic cooldown update: long cooldown followed by short cooldown MUST NOT shorten it
    const longCd = await callCoord(env, '/v1/admin/coord/cooldown', {
      cooldownSeconds: 600,
      reason: 'HTTP 429',
    });
    expect(longCd.status).toBe(200);
    const longUntil = ((await longCd.json()) as any).cooldownUntilUtc;

    const shortCd = await callCoord(env, '/v1/admin/coord/cooldown', {
      cooldownSeconds: 10,
      reason: 'shorter error',
    });
    expect(shortCd.status).toBe(200);
    expect(((await shortCd.json()) as any).cooldownUntilUtc).toBe(longUntil);

    // Fenced release with wrong epoch MUST NOT clear d1-runner-1's lease
    const wrongRelease = await callCoord(env, '/v1/admin/coord/lease/release', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 7,
    });
    expect(wrongRelease.status).toBe(200);
    expect(((await wrongRelease.json()) as any).released).toBe(false);

    // Controlled rollback preserves ALL 250 history entries, epoch=8, cooldown, hashes, pending cycles
    const rbRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'rollback',
      cutoverId: 'cutover-m302-01',
      note: 'Simulated rollback drill',
    });
    expect(rbRes.status).toBe(200);
    const rbBody = (await rbRes.json()) as any;
    expect(rbBody.authorityMode).toBe('ROLLED_BACK');
    expect(rbBody.exportState.requestsUsed24h).toBe(250);
    expect(rbBody.exportState.leaseEpoch).toBe(8);
    expect(rbBody.exportState.cooldownUntilUtc).toBe(longUntil);
    expect(rbBody.exportState.snapshotHashes['psx-dps:2026-12-30']).toBe('1111');
    expect(rbBody.exportState.pendingCycles['cycle-9']).toEqual({ status: 'INGEST_PENDING' });

    // After rollback, D1 refuses new lease acquisitions (no split authority!)
    const afterRbAcq = await callCoord(env, '/v1/admin/coord/lease/acquire', {
      runnerId: 'd1-runner-2',
      ttlSeconds: 60,
    });
    expect(afterRbAcq.status).toBe(409);
    expect(((await afterRbAcq.json()) as any).error).toBe('AUTHORITY_NOT_ACTIVE');
  });

  it('strictly validates ISO-8601 timestamps and blocks adversarial cutover/idempotency/rollback edge cases', async () => {
    // parseUtcMs adversarial inputs
    expect(parseUtcMs('12345')).toBeNull();
    expect(parseUtcMs('0')).toBeNull();
    expect(parseUtcMs('-1')).toBeNull();
    expect(parseUtcMs('2026-02-31T00:00:00Z')).toBeNull();
    expect(parseUtcMs('2026-12-30T10:00:00')).toBeNull(); // missing offset
    expect(parseUtcMs('2026-12-30t10:00:00Z')).toBeNull();
    expect(parseUtcMs('2026-12-30T10:00:00z')).not.toBeNull();
    expect(parseUtcMs('2026-12-30T15:00:00+0500')).toBe(parseUtcMs('2026-12-30T10:00:00Z'));

    // splitSqlStatements handles comments, escaped quotes, and quoted semicolons
    const split = splitSqlStatements(
      "-- leading comment;\nINSERT INTO t VALUES ('a;b''c'); -- trailing\nSELECT 1;"
    );
    expect(split).toEqual(["INSERT INTO t VALUES ('a;b''c')", 'SELECT 1']);

    const { db } = await makeMigratedDb();
    const env = makeEnv(db);
    const now = Date.now();

    // Freeze with cutover-A, reject hijack by cutover-B with 409 CUTOVER_CONFLICT and NO extra audit row
    const f1 = await callCoord(env, '/v1/admin/coord/cutover', { action: 'freeze', cutoverId: 'cutover-A' });
    expect(f1.status).toBe(200);
    const fHijack = await callCoord(env, '/v1/admin/coord/cutover', { action: 'freeze', cutoverId: 'cutover-B' });
    expect(fHijack.status).toBe(409);
    expect(((await fHijack.json()) as any).error).toBe('CUTOVER_CONFLICT');
    const logRows = await db.prepare('SELECT cutover_id, action FROM coordination_cutover_log').all();
    expect(logRows.results?.length).toBe(1);

    // Reject malformed cooldown_until on import ("12345")
    const badCd = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-A',
      sourceSha: 'sha1',
      state: { history: [], lease_epoch: 0, cooldown_until: '12345' },
    });
    expect(badCd.status).toBe(400);

    // Import valid state with circuit_breaker_tripped=true and an expired >24h DB row for idempotency check
    const imp = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-A',
      sourceSha: 'sha1',
      state: {
        history: [
          {
            request_id: 'active-1',
            timestamp: new Date(now - 60_000).toISOString(),
            endpoint: '/market-watch',
            runner_id: 'r1',
          },
        ],
        lease_epoch: 2,
        cooldown_reason: '403 upstream',
        circuit_breaker_tripped: true,
      },
    });
    expect(imp.status).toBe(200);
    expect(((await imp.json()) as any).circuitBreakerTripped).toBe(true);

    // Activate
    const act = await callCoord(env, '/v1/admin/coord/cutover', { action: 'activate', cutoverId: 'cutover-A' });
    expect(act.status).toBe(200);

    // Acquire lease with whitespace-padded runnerId normalized cleanly
    const acq = await callCoord(env, '/v1/admin/coord/lease/acquire', { runnerId: '  r1  ', ttlSeconds: 300 });
    expect(acq.status).toBe(200);
    const acqBody = (await acq.json()) as any;
    expect(acqBody.lease.owner).toBe('r1');
    expect(acqBody.leaseEpoch).toBe(3);

    // Idempotent retry of active-1 MUST fail closed with 429 COOLDOWN_ACTIVE when circuit breaker is tripped
    const blockedDup = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'r1',
      expectedEpoch: 3,
      endpoint: '/market-watch',
      requestId: 'active-1',
    });
    expect(blockedDup.status).toBe(429);
    expect(((await blockedDup.json()) as any).error).toBe('COOLDOWN_ACTIVE');

    // Clear breaker to verify expired requestId cannot succeed idempotently
    await db.prepare('UPDATE coordination_state SET circuit_breaker_tripped = 0 WHERE id = 1').run();
    const expiredMs = now - 26 * 3600_000;
    await db
      .prepare(
        `INSERT INTO upstream_request_history (request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc)
         VALUES ('id:old-req', 'old-req', ?, ?, '/market-watch', 'r1', 'RESERVED', ?)`
      )
      .bind(new Date(expiredMs).toISOString(), expiredMs, new Date(now).toISOString())
      .run();
    const expiredDup = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'r1',
      expectedEpoch: 3,
      endpoint: '/market-watch',
      requestId: 'old-req',
    });
    expect(expiredDup.status).toBe(409);
    expect(((await expiredDup.json()) as any).error).toBe('REQUEST_ID_CONFLICT');

    // releaseLeaseD1 requires expectedEpoch
    const relNoEpoch = await callCoord(env, '/v1/admin/coord/lease/release', { runnerId: 'r1' });
    expect(relNoEpoch.status).toBe(400);

    // Re-trip breaker, rollback, and verify breaker + reason preserved and idempotent retry + hashes + cooldown fail closed
    const trip = await callCoord(env, '/v1/admin/coord/cooldown', {
      cooldownSeconds: 60,
      reason: '401 auth pause',
      tripCircuitBreaker: true,
    });
    expect(trip.status).toBe(200);
    const rb = await callCoord(env, '/v1/admin/coord/cutover', { action: 'rollback', cutoverId: 'cutover-A' });
    expect(rb.status).toBe(200);
    const rbBody = (await rb.json()) as any;
    expect(rbBody.exportState.circuitBreakerTripped).toBe(true);
    expect(rbBody.exportState.cooldownReason).toBe('401 auth pause');

    const dupAfterRb = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'r1',
      expectedEpoch: 3,
      endpoint: '/market-watch',
      requestId: 'active-1',
    });
    expect(dupAfterRb.status).toBe(409);
    expect(((await dupAfterRb.json()) as any).error).toBe('AUTHORITY_NOT_ACTIVE');

    const hashAfterRb = await callCoord(env, '/v1/admin/coord/hashes', { snapshotHashes: { 'x:1': 'y' } });
    expect(hashAfterRb.status).toBe(409);
    const cdAfterRb = await callCoord(env, '/v1/admin/coord/cooldown', { cooldownSeconds: 10 });
    expect(cdAfterRb.status).toBe(409);
  });

  it('rejects reordered and conflicting lease imports without moving the existing fence', async () => {
    const { db } = await makeMigratedDb();
    const env = makeEnv(db);
    const now = Date.now();
    const path = '/v1/admin/coord/cutover';
    const cutoverId = 'lease-fence';
    const lease = {
      owner: 'current-runner',
      epoch: 8,
      acquired_at: new Date(now - 1_000).toISOString(),
      expires_at: new Date(now + 120_000).toISOString(),
    };
    const importLease = (leaseState: typeof lease | null, epoch: number, sourceSha: string) =>
      callCoord(env, path, {
        action: 'import',
        cutoverId,
        sourceSha,
        state: { history: [], lease_epoch: epoch, lease: leaseState, snapshot_hashes: { fence: sourceSha } },
      });

    expect((await callCoord(env, path, { action: 'freeze', cutoverId })).status).toBe(200);
    expect((await importLease(lease, 8, 'current')).status).toBe(200);
    expect((await importLease(lease, 8, 'current')).status).toBe(200);
    expect((await importLease({ ...lease, owner: 'stale-runner', epoch: 7 }, 7, 'stale')).status).toBe(409);
    expect((await importLease({ ...lease, owner: 'another-runner' }, 8, 'collision')).status).toBe(409);
    expect((await importLease(lease, 9, 'mismatched')).status).toBe(400);
    expect((await importLease(null, 9, 'fence-without-lease')).status).toBe(409);

    const response = await callCoord(env, '/v1/admin/coord/state', {});
    expect(await response.json()).toMatchObject({
      lease: { owner: 'current-runner', epoch: 8 },
      leaseEpoch: 8,
      cutoverSourceSha: 'current',
      snapshotHashes: { fence: 'current' },
    });
  });

  it('blocks reused cutover IDs, stale rollbacks, and incomplete/conflicting imports without partial writes', async () => {
    const { db } = await makeMigratedDb();
    const env = makeEnv(db);
    const now = Date.now();

    // Freeze cutover-1 -> rollback cutover-1 -> idempotent rollback OK (no duplicate audit row)
    expect((await callCoord(env, '/v1/admin/coord/cutover', { action: 'freeze', cutoverId: 'cutover-1' })).status).toBe(200);
    const rb1 = await callCoord(env, '/v1/admin/coord/cutover', { action: 'rollback', cutoverId: 'cutover-1' });
    expect(rb1.status).toBe(200);
    const rb1Again = await callCoord(env, '/v1/admin/coord/cutover', { action: 'rollback', cutoverId: 'cutover-1' });
    expect(rb1Again.status).toBe(200);
    expect(((await rb1Again.json()) as any).idempotent).toBe(true);
    const rbLogs = await db
      .prepare("SELECT action FROM coordination_cutover_log WHERE cutover_id = 'cutover-1'")
      .all();
    expect(rbLogs.results?.length).toBe(2); // FREEZE + single ROLLBACK

    // Reusing cutover-1 MUST fail closed
    const reuseFreeze = await callCoord(env, '/v1/admin/coord/cutover', { action: 'freeze', cutoverId: 'cutover-1' });
    expect(reuseFreeze.status).toBe(409);
    expect(((await reuseFreeze.json()) as any).error).toBe('CUTOVER_CONFLICT');

    // Start cutover-2; stale fields cleared and stale rollback naming cutover-1 MUST NOT affect cutover-2
    expect((await callCoord(env, '/v1/admin/coord/cutover', { action: 'freeze', cutoverId: 'cutover-2' })).status).toBe(200);
    const staleRb = await callCoord(env, '/v1/admin/coord/cutover', { action: 'rollback', cutoverId: 'cutover-1' });
    expect(staleRb.status).toBe(409);
    expect(((await staleRb.json()) as any).error).toBe('CUTOVER_CONFLICT');
    const stateMid = await db
      .prepare(
        'SELECT authority_mode, cutover_id, cutover_source_sha, cutover_completed_at_utc, rollback_reason FROM coordination_state WHERE id = 1'
      )
      .first<any>();
    expect(stateMid.authority_mode).toBe('FROZEN_FOR_CUTOVER');
    expect(stateMid.cutover_id).toBe('cutover-2');
    expect(stateMid.cutover_source_sha).toBeNull();
    expect(stateMid.cutover_completed_at_utc).toBeNull();
    expect(stateMid.rollback_reason).toBeNull();

    // Conflicting duplicate entry within import payload fails closed (400)
    const dupTs = new Date(now - 60_000).toISOString();
    const dupRes = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-2',
      sourceSha: 'sha-dup',
      state: {
        history: [
          { request_id: 'dup-1', timestamp: dupTs, endpoint: '/a', runner_id: 'r1' },
          { request_id: 'dup-1', timestamp: dupTs, endpoint: '/b', runner_id: 'r1' },
        ],
        lease_epoch: 0,
      },
    });
    expect(dupRes.status).toBe(400);
    expect(((await dupRes.json()) as any).error).toBe('DUPLICATE_REQUEST_KEY_CONFLICT');

    // Pre-existing >24h row with conflicting endpoint also fails closed before batch
    const expiredMs = now - 25 * 3600_000;
    await db
      .prepare(
        `INSERT INTO upstream_request_history (request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc)
         VALUES ('id:old-conflict', 'old-conflict', ?, ?, '/old-25h', 'r1', 'RESERVED', ?)`
      )
      .bind(new Date(expiredMs).toISOString(), expiredMs, new Date(now).toISOString())
      .run();
    const expiredConflict = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-2',
      sourceSha: 'sha-old-conflict',
      state: {
        history: [
          { request_id: 'old-conflict', timestamp: new Date(now - 60_000).toISOString(), endpoint: '/new-endpoint', runner_id: 'r1' },
        ],
        lease_epoch: 0,
      },
    });
    expect(expiredConflict.status).toBe(409);
    expect(((await expiredConflict.json()) as any).error).toBe('CUTOVER_CONFLICT');

    // Pre-existing row with conflicting endpoint MUST fail closed with 409 and write NO partial hashes/pending cycles
    const existingMs = now - 120_000;
    await db
      .prepare(
        `INSERT INTO upstream_request_history (request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc)
         VALUES ('id:conflict-1', 'conflict-1', ?, ?, '/old-endpoint', 'r1', 'RESERVED', ?)`
      )
      .bind(new Date(existingMs).toISOString(), existingMs, new Date(now).toISOString())
      .run();
    const conflictImp = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-2',
      sourceSha: 'sha-conflict',
      state: {
        history: [
          { request_id: 'conflict-1', timestamp: new Date(existingMs).toISOString(), endpoint: '/new-endpoint', runner_id: 'r1' },
        ],
        lease_epoch: 0,
        snapshot_hashes: { 'should-not-write': 'deadbeef' },
        pending_cycles: { 'cycle-should-not-write': { step: 'NONE' } },
      },
    });
    expect(conflictImp.status).toBe(409);
    expect(((await conflictImp.json()) as any).error).toBe('CUTOVER_CONFLICT');
    const partialHashes = await db.prepare('SELECT COUNT(*) AS cnt FROM coordination_hashes').first<{ cnt: number }>();
    const partialCycles = await db.prepare('SELECT COUNT(*) AS cnt FROM coordination_pending_cycles').first<{ cnt: number }>();
    expect(partialHashes?.cnt).toBe(0);
    expect(partialCycles?.cnt).toBe(0);

    // True TOCTOU race right before db.batch() MUST roll back ALL partial history/hash/cycle/state/audit writes
    const realBatch = db.batch.bind(db);
    let injected = false;
    const racingDb = Object.create(db) as D1Database;
    racingDb.batch = (async <T = unknown>(stmts: D1PreparedStatement[]) => {
      if (!injected && stmts.length > 4) {
        injected = true;
        await db
          .prepare(
            `INSERT INTO upstream_request_history (request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status, created_at_utc)
             VALUES ('id:race-conflict', 'race-conflict', ?, ?, '/winner-endpoint', 'r-race', 'RESERVED', ?)`
          )
          .bind(new Date(existingMs).toISOString(), existingMs, new Date(now).toISOString())
          .run();
      }
      return realBatch<T>(stmts);
    }) as D1Database['batch'];
    const raceImp = await callCoord(makeEnv(racingDb), '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-2',
      sourceSha: 'sha-race',
      state: {
        history: [
          { request_id: 'conflict-1', timestamp: new Date(existingMs).toISOString(), endpoint: '/old-endpoint', runner_id: 'r1' },
          { request_id: 'valid-before-race', timestamp: new Date(existingMs).toISOString(), endpoint: '/ok', runner_id: 'r1' },
          { request_id: 'race-conflict', timestamp: new Date(existingMs).toISOString(), endpoint: '/loser-endpoint', runner_id: 'r1' },
        ],
        lease_epoch: 9,
        snapshot_hashes: { 'race-hash': 'should-rollback' },
        pending_cycles: { 'race-cycle': { step: 'ROLLBACK' } },
      },
    });
    expect(injected).toBe(true);
    expect(raceImp.status).toBe(409);
    expect(((await raceImp.json()) as any).error).toBe('CUTOVER_CONFLICT');
    expect(
      await db.prepare("SELECT COUNT(*) AS cnt FROM upstream_request_history WHERE request_key = 'id:valid-before-race'").first<{ cnt: number }>()
    ).toEqual({ cnt: 0 });
    expect(await db.prepare('SELECT COUNT(*) AS cnt FROM coordination_hashes').first<{ cnt: number }>()).toEqual({ cnt: 0 });
    expect(await db.prepare('SELECT COUNT(*) AS cnt FROM coordination_pending_cycles').first<{ cnt: number }>()).toEqual({ cnt: 0 });
    expect(
      await db.prepare("SELECT COUNT(*) AS cnt FROM coordination_cutover_log WHERE cutover_id = 'cutover-2' AND action = 'IMPORT'").first<{ cnt: number }>()
    ).toEqual({ cnt: 0 });
    const afterRaceState = await db.prepare('SELECT cutover_source_sha, lease_epoch FROM coordination_state WHERE id = 1').first<any>();
    expect(afterRaceState.cutover_source_sha).toBeNull();
    expect(afterRaceState.lease_epoch).toBe(0);

    // Activate MUST fail closed without a matching IMPORT audit log row
    await db.prepare("UPDATE coordination_state SET cutover_source_sha = 'forged-sha' WHERE id = 1").run();
    const actIncomplete = await callCoord(env, '/v1/admin/coord/cutover', { action: 'activate', cutoverId: 'cutover-2' });
    expect(actIncomplete.status).toBe(409);
    expect(((await actIncomplete.json()) as any).error).toBe('IMPORT_REQUIRED');

    // Valid import matching existing row succeeds, then activate succeeds, then stale rollback still fails
    const validImp = await callCoord(env, '/v1/admin/coord/cutover', {
      action: 'import',
      cutoverId: 'cutover-2',
      sourceSha: 'sha-valid-2',
      state: {
        history: [
          { request_id: 'conflict-1', timestamp: new Date(existingMs).toISOString(), endpoint: '/old-endpoint', runner_id: 'r1' },
          { request_id: 'race-conflict', timestamp: new Date(existingMs).toISOString(), endpoint: '/winner-endpoint', runner_id: 'r-race' },
        ],
        lease_epoch: 4,
      },
    });
    expect(validImp.status).toBe(200);
    const actOk = await callCoord(env, '/v1/admin/coord/cutover', { action: 'activate', cutoverId: 'cutover-2' });
    expect(actOk.status).toBe(200);
    const staleRbActive = await callCoord(env, '/v1/admin/coord/cutover', { action: 'rollback', cutoverId: 'cutover-1' });
    expect(staleRbActive.status).toBe(409);
    const stateAfter = await db.prepare('SELECT authority_mode, cutover_id FROM coordination_state WHERE id = 1').first<any>();
    expect(stateAfter.authority_mode).toBe('D1_ACTIVE');
    expect(stateAfter.cutover_id).toBe('cutover-2');
  });
});
