import { describe, it, expect, afterEach } from 'vitest';
import app from '../index';
import { HealthStatusSchema } from '@psx/shared';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

describe('M3-04 Versioned Publications, KV Cache & Bounded Reader APIs', () => {
  const TEST_SECRET = 'super-secret-hmac-key-for-test-32chars';
  const VALID_ACCESS_CLIENT_ID = 'test-cf-client-id';
  const VALID_ACCESS_CLIENT_SECRET = 'test-cf-client-secret';

  const baseMockEnv = {
    CLOUDFLARE_CLIENT_ID: VALID_ACCESS_CLIENT_ID,
    CLOUDFLARE_CLIENT_SECRET: VALID_ACCESS_CLIENT_SECRET,
    INGEST_HMAC_SECRET: TEST_SECRET,
  };

  const openHandles: SqliteD1Handle[] = [];
  const makeDb = () => {
    const h = createSqliteD1();
    openHandles.push(h);
    return h;
  };

  afterEach(() => {
    while (openHandles.length > 0) {
      openHandles.pop()?.close();
    }
  });

  async function postIngest(env: Record<string, any>, payload: Record<string, any>) {
    const body = JSON.stringify(payload);
    const { signature, bodySha256 } = await signIngestRequest({
      secret: TEST_SECRET,
      method: 'POST',
      path: '/v1/admin/ingest',
      timestamp: payload.timestamp,
      nonce: payload.nonce,
      body,
    });
    return app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: {
          'CF-Access-Client-Id': VALID_ACCESS_CLIENT_ID,
          'CF-Access-Client-Secret': VALID_ACCESS_CLIENT_SECRET,
          'Content-Type': 'application/json',
          'X-Ingest-Signature': signature,
          'X-Ingest-Timestamp': String(payload.timestamp),
          'X-Ingest-Nonce': payload.nonce,
          'X-Ingest-Body-SHA256': bodySha256,
        },
        body,
      },
      env
    );
  }

  function makeSamplePayload(overrides: Partial<Record<string, any>> = {}) {
    const nowIso = new Date().toISOString();
    const nowSec = Math.floor(Date.now() / 1000);
    const tradingDate = nowIso.slice(0, 10);
    const sha = 'a'.repeat(64);
    const hash2 = 'b'.repeat(64);
    const base = {
      manifest: {
        cycleId: 'run-m304-1',
        manifestVersion: '1.0.0',
        generatedAtUtc: nowIso,
        tradingDate,
        source: 'psx-dps',
        totalBars: 2,
        totalSnapshots: 2,
        totalIndices: 2,
        payloadSha256: sha,
        archivePath: 'raw/2026/12/30/psx-dps_snapshot_test.raw.gz',
        verifiedArchiveFiles: ['raw/2026/12/30/psx-dps_snapshot_test.raw.gz'],
        fileHashes: { 'raw/2026/12/30/psx-dps_snapshot_test.raw.gz': hash2 },
        fileMetadata: {
          'raw/2026/12/30/psx-dps_snapshot_test.raw.gz': {
            raw_sha256: sha,
            semantic_sha256: sha,
            compressed_sha256: hash2,
          },
        },
      },
      bars: [
        {
          source: 'psx-dps',
          symbol: 'OGDC',
          tradingDate,
          revision: 0,
          open: 150,
          high: 155,
          low: 149,
          close: 153,
          volume: 100000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: sha,
          fetchedAtUtc: nowIso,
        },
        {
          source: 'psx-dps',
          symbol: 'ENGROH',
          tradingDate,
          revision: 0,
          open: 200,
          high: 205,
          low: 198,
          close: 203,
          volume: 50000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: hash2,
          fetchedAtUtc: nowIso,
        },
      ],
      snapshot: {
        batchId: '123e4567-e89b-12d3-a456-426614174011',
        tradingDate,
        source: 'psx-dps',
        rawSha256: sha,
        totalSymbols: 2,
        fetchedAtUtc: nowIso,
        observations: [
          { symbol: 'OGDC', current: 153, change: 3, changePercent: 2.0, volume: 100000, high: 155, low: 149 },
          { symbol: 'ENGROH', current: 203, change: 3, changePercent: 1.5, volume: 50000, high: 205, low: 198 },
        ],
      },
      indices: [
        { code: 'KSE100', current: 115000, change: 250, changePercent: 0.22, volume: 5000000, revision: 0, tradingDate, fetchedAtUtc: nowIso },
        { code: 'KMI30', current: 175000, change: 400, changePercent: 0.23, volume: 2500000, revision: 0, tradingDate, fetchedAtUtc: nowIso },
      ],
      collectorRunId: 'run-m304-1',
      timestamp: nowSec,
      nonce: `nonce-m304-${Math.random().toString(36).slice(2, 12)}`,
    };
    return { ...base, ...overrides };
  }

  it('GET /v1/health and /v1/data/status read real D1 coordination metrics (no hardcoded values)', async () => {
    const { db, raw: sqlite } = makeDb();
    const kv = createMockKV();
    const env = { ...baseMockEnv, DB: db, KV: kv };

    // Seed real rolling 24h request history in D1
    const nowMs = Date.now();
    const insertReq = sqlite.prepare(
      `INSERT INTO upstream_request_history (request_key, request_id, requested_at_utc, requested_at_ms, endpoint, runner_id, status)
       VALUES (?, ?, ?, ?, ?, ?, 'RESERVED')`
    );
    for (let i = 0; i < 17; i++) {
      insertReq.run(`req-${i}`, `id-${i}`, new Date(nowMs - i * 1000).toISOString(), nowMs - i * 1000, '/market-watch', 'runner-1');
    }
    // Expired row (> 24h ago) must NOT count
    insertReq.run('req-old', 'id-old', new Date(nowMs - 25 * 3600 * 1000).toISOString(), nowMs - 25 * 3600 * 1000, '/market-watch', 'runner-1');
    sqlite
      .prepare(`UPDATE coordination_state SET authority_mode = 'D1_ACTIVE', lease_epoch = 4 WHERE id = 1`)
      .run();

    const ingestRes = await postIngest(env, makeSamplePayload());
    expect(ingestRes.status).toBe(200);

    const healthRes = await app.request('/v1/health', {}, env);
    expect(healthRes.status).toBe(200);
    const health = (await healthRes.json()) as any;
    expect(HealthStatusSchema.safeParse(health).success).toBe(true);
    expect(health.upstreamRequests24h).toBe(17);
    expect(health.remainingUpstreamRequests24h).toBe(233);
    expect(health.status).toBe('HEALTHY');
    expect(health.activeDataVersion).toMatch(/-v1$/);

    const statusRes = await app.request('/v1/data/status', {}, env);
    expect(statusRes.status).toBe(200);
    const status = (await statusRes.json()) as any;
    expect(status.authorityMode).toBe('D1_ACTIVE');
    expect(status.upstreamRequests24h).toBe(17);
    expect(status.remainingUpstreamRequests24h).toBe(233);
    expect(status.sharedPersistentLease).toBe('IDLE');
    expect(status.leaseEpoch).toBe(4);
    expect(status.circuitBreaker).toBe('ARMED');
    expect(status.publishVersion).toBe(1);
  });

  it('GET /v1/health marks DEGRADED when circuit breaker is tripped or cooldown active', async () => {
    const { db, raw: sqlite } = makeDb();
    const env = { ...baseMockEnv, DB: db, KV: createMockKV() };
    await postIngest(env, makeSamplePayload());

    const futureMs = Date.now() + 300_000;
    const futureIso = new Date(futureMs).toISOString();
    sqlite
      .prepare(`UPDATE coordination_state SET circuit_breaker_tripped = 1, cooldown_until_utc = ?, cooldown_until_ms = ? WHERE id = 1`)
      .run(futureIso, futureMs);

    const res = await app.request('/v1/health', {}, env);
    expect(res.status).toBe(200);
    const health = (await res.json()) as any;
    expect(health.status).toBe('DEGRADED');
    expect(health.isCircuitBreakerTripped).toBe(true);
    expect(health.cooldownUntilUtc).toBe(futureIso);

    const statusRes = await app.request('/v1/data/status', {}, env);
    const status = (await statusRes.json()) as any;
    expect(status.circuitBreaker).toBe('TRIPPED');
  });

  it('GET /v1/data/manifest is D1-authoritative, supports ?version=, and writes versioned KV cache', async () => {
    const { db } = makeDb();
    const kv = createMockKV();
    const env = { ...baseMockEnv, DB: db, KV: kv };

    // Seed stale KV cache that must NEVER override D1
    await kv.put('latest_manifest', JSON.stringify({ publishVersion: 999, source: 'stale-kv' }));

    const ingestRes = await postIngest(env, makeSamplePayload());
    expect(ingestRes.status).toBe(200);

    // KV cache updated with both latest_manifest and manifest:v1
    const kvLatest = JSON.parse((await kv.get('latest_manifest')) || '{}');
    const kvV1 = JSON.parse((await kv.get('manifest:v1')) || '{}');
    expect(kvLatest.publishVersion).toBe(1);
    expect(kvV1.publishVersion).toBe(1);

    // Overwrite KV again to confirm D1 always wins
    await kv.put('latest_manifest', JSON.stringify({ publishVersion: 999, source: 'tampered-kv' }));

    const manifestRes = await app.request('/v1/data/manifest', {}, env);
    expect(manifestRes.status).toBe(200);
    const manifest = (await manifestRes.json()) as any;
    expect(manifest.authority).toBe('d1');
    expect(manifest.publishVersion).toBe(1);
    expect(manifest.source).toBe('psx-dps');
    expect(manifest.verifiedArchiveFiles).toEqual(['raw/2026/12/30/psx-dps_snapshot_test.raw.gz']);
    expect(manifest.fileHashes['raw/2026/12/30/psx-dps_snapshot_test.raw.gz']).toBe('b'.repeat(64));
    expect(manifest.fileMetadata['raw/2026/12/30/psx-dps_snapshot_test.raw.gz'].compressed_sha256).toBe('b'.repeat(64));

    const v1Res = await app.request('/v1/data/manifest?version=1', {}, env);
    expect(v1Res.status).toBe(200);
    expect(((await v1Res.json()) as any).publishVersion).toBe(1);

    expect((await app.request('/v1/data/manifest?version=99', {}, env)).status).toBe(404);
    expect((await app.request('/v1/data/manifest?version=abc', {}, env)).status).toBe(400);
    expect((await app.request('/v1/data/manifest?version=0', {}, env)).status).toBe(400);
  });

  it('POST /v1/admin/ingest succeeds even if KV cache writes fail (KV is cache only)', async () => {
    const { db } = makeDb();
    const brokenKv = {
      get: async () => {
        throw new Error('KV outage');
      },
      put: async () => {
        throw new Error('KV quota exceeded');
      },
      delete: async () => {
        throw new Error('KV outage');
      },
    };
    const env = { ...baseMockEnv, DB: db, KV: brokenKv };

    const res = await postIngest(env, makeSamplePayload());
    expect(res.status).toBe(200);
    const body = (await res.json()) as any;
    expect(body.status).toBe('ACCEPTED');
    expect(body.publishVersion).toBe(1);

    const manifestRes = await app.request('/v1/data/manifest', {}, env);
    expect(manifestRes.status).toBe(200);
    expect(((await manifestRes.json()) as any).publishVersion).toBe(1);
  });

  it('Reader APIs enforce bounded limits and strict input validation', async () => {
    const { db } = makeDb();
    const env = { ...baseMockEnv, DB: db, KV: createMockKV() };
    const ingestRes = await postIngest(env, makeSamplePayload());
    expect(ingestRes.status).toBe(200);

    // /v1/symbols
    const symLimited = await app.request('/v1/symbols?limit=1&isIndex=false', {}, env);
    expect(symLimited.status).toBe(200);
    const syms = (await symLimited.json()) as any[];
    expect(syms.length).toBe(1);
    expect(syms[0].symbol).toBe('ENGROH');
    expect((await app.request('/v1/symbols?limit=0', {}, env)).status).toBe(400);
    expect((await app.request('/v1/symbols?isIndex=maybe', {}, env)).status).toBe(400);

    // /v1/market/latest
    const latestRes = await app.request('/v1/market/latest?observations=true&limit=1', {}, env);
    expect(latestRes.status).toBe(200);
    const latest = (await latestRes.json()) as any;
    expect(latest.rawSha256).toBe('a'.repeat(64));
    expect(latest.ingestionId).toBe('run-m304-1');
    expect(latest.observations.length).toBe(1);
    expect(latest.observations[0].symbol).toBe('ENGROH');

    // /v1/stocks/:ticker/history
    expect((await app.request('/v1/stocks/BAD$TICKER/history', {}, env)).status).toBe(400);
    expect((await app.request('/v1/stocks/OGDC/history?from=2026-13-45', {}, env)).status).toBe(400);
    expect((await app.request('/v1/stocks/OGDC/history?from=2026-12-31&to=2026-12-01', {}, env)).status).toBe(400);
    expect((await app.request('/v1/stocks/OGDC/history?limit=abc', {}, env)).status).toBe(400);
    const histRes = await app.request('/v1/stocks/OGDC/history?limit=1', {}, env);
    expect(histRes.status).toBe(200);
    const hist = (await histRes.json()) as any;
    expect(hist.barsCount).toBe(1);
    expect(hist.bars[0].row_hash).toBe('a'.repeat(64));

    // /v1/indices and /v1/indices/:code
    const idxListRes = await app.request('/v1/indices?limit=1', {}, env);
    expect(idxListRes.status).toBe(200);
    const idxList = (await idxListRes.json()) as any;
    expect(idxList.indicesCount).toBe(1);
    expect(idxList.indices[0].code).toBe('KMI30');

    const idxOneRes = await app.request('/v1/indices/KSE100', {}, env);
    expect(idxOneRes.status).toBe(200);
    const idxOne = (await idxOneRes.json()) as any;
    expect(idxOne.payload_sha256).toBe('a'.repeat(64));
    expect(idxOne.ingestion_id).toBe('run-m304-1');
    expect((await app.request('/v1/indices/BAD!CODE', {}, env)).status).toBe(400);
  });
});
