import { describe, it, expect, afterEach } from 'vitest';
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

    // Reserve 249th request
    const r249 = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 8,
      endpoint: '/market-watch',
      requestId: 'req-249',
    });
    expect(r249.status).toBe(200);
    expect(((await r249.json()) as any).requestsUsed24h).toBe(249);

    // Idempotent retry of req-249 MUST succeed without double-counting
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

    // Stale epoch reservation MUST fail (409 LEASE_CONFLICT)
    const staleResv = await callCoord(env, '/v1/admin/coord/budget/reserve', {
      runnerId: 'd1-runner-1',
      expectedEpoch: 7,
      endpoint: '/indices',
      requestId: 'req-stale',
    });
    expect(staleResv.status).toBe(409);
    expect(((await staleResv.json()) as any).error).toBe('LEASE_CONFLICT');

    // Reserve 250th request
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
});
