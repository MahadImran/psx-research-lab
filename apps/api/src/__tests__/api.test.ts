import { describe, it, expect, afterEach } from 'vitest';
import app from '../index';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

describe('API Routes & Security (Real SQLite D1 Emulator)', () => {
  const TEST_SECRET = 'super-secret-hmac-key-for-test-32chars';
  const VALID_ACCESS_CLIENT_ID = 'test-cf-client-id';
  const VALID_ACCESS_CLIENT_SECRET = 'test-cf-client-secret';

  const defaultAccessHeaders = {
    'CF-Access-Client-Id': VALID_ACCESS_CLIENT_ID,
    'CF-Access-Client-Secret': VALID_ACCESS_CLIENT_SECRET,
    'Content-Type': 'application/json',
  };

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

  async function buildSignedHeaders(body: string, timestamp: number, nonce: string) {
    const { signature, bodySha256 } = await signIngestRequest({
      secret: TEST_SECRET,
      method: 'POST',
      path: '/v1/admin/ingest',
      timestamp,
      nonce,
      body,
    });
    return {
      ...defaultAccessHeaders,
      'X-Ingest-Signature': signature,
      'X-Ingest-Timestamp': timestamp.toString(),
      'X-Ingest-Nonce': nonce,
      'X-Ingest-Body-SHA256': bodySha256,
    };
  }

  it('GET /v1/health returns NOT_CONFIGURED when DB is not bound', async () => {
    const res = await app.request('/v1/health');
    expect(res.status).toBe(200);
    const body = (await res.json()) as any;
    expect(body.status).toBe('NOT_CONFIGURED');
    expect(body.lastSuccessfulIngestUtc).toBeNull();
  });

  it('GET /v1/health returns NO_VERIFIED_DATA when DB is empty', async () => {
    const { db } = makeDb();
    const res = await app.request('/v1/health', {}, { DB: db });
    expect(res.status).toBe(200);
    const body = (await res.json()) as any;
    expect(body.status).toBe('NO_VERIFIED_DATA');
    expect(body.lastSuccessfulIngestUtc).toBeNull();
    expect(body.staleBadge).toBe(true);
  });

  it('GET /v1/ai/budget shows application spend limit without exposing Google internals', async () => {
    const res = await app.request('/v1/ai/budget');
    expect(res.status).toBe(200);
    const body = (await res.json()) as any;
    expect(body.applicationDailyQuota).toBe(50);
    expect(body.model).toBe('gemini-3.5-flash-lite');
    expect(body.notice).toContain('local application budget');
  });

  it('POST /v1/admin/ingest fails closed (403) when Cloudflare Access credentials are not configured on server', async () => {
    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: defaultAccessHeaders,
        body: JSON.stringify({ test: 123 }),
      },
      {
        INGEST_HMAC_SECRET: TEST_SECRET,
      }
    );
    expect(res.status).toBe(403);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('fail closed');
  });

  it('POST /v1/admin/ingest fails closed (403) when Cloudflare Access request headers are missing', async () => {
    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ test: 123 }),
      },
      baseMockEnv
    );
    expect(res.status).toBe(403);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('Missing Cloudflare Access service token');
  });

  it('POST /v1/admin/ingest fails closed (403) when Cloudflare Access credentials are invalid', async () => {
    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: {
          'CF-Access-Client-Id': 'wrong-id',
          'CF-Access-Client-Secret': 'wrong-secret',
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ test: 123 }),
      },
      baseMockEnv
    );
    expect(res.status).toBe(403);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('Invalid Cloudflare Access service token');
  });

  it('POST /v1/admin/ingest fails closed (500) when INGEST_HMAC_SECRET is missing on server', async () => {
    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: defaultAccessHeaders,
        body: JSON.stringify({ test: 123 }),
      },
      {
        CLOUDFLARE_CLIENT_ID: VALID_ACCESS_CLIENT_ID,
        CLOUDFLARE_CLIENT_SECRET: VALID_ACCESS_CLIENT_SECRET,
      }
    );
    expect(res.status).toBe(500);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('INGEST_HMAC_SECRET is not configured');
  });

  it('POST /v1/admin/ingest rejects requests missing HMAC headers', async () => {
    const { db } = makeDb();
    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: defaultAccessHeaders,
        body: JSON.stringify({ test: 123 }),
      },
      { ...baseMockEnv, DB: db }
    );
    expect(res.status).toBe(401);
  });

  it('POST /v1/admin/ingest rejects requests with expired timestamp (replay window)', async () => {
    const { db } = makeDb();
    const staleTimestamp = Math.floor(Date.now() / 1000) - 400; // > 300s
    const nonce = 'random-nonce-12345';
    const body = JSON.stringify({ test: 123 });
    const headers = await buildSignedHeaders(body, staleTimestamp, nonce);

    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers,
        body,
      },
      { ...baseMockEnv, DB: db }
    );
    expect(res.status).toBe(401);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('300-second window');
  });

  it('POST /v1/admin/ingest fails closed (500) if D1 database binding is missing', async () => {
    const timestamp = Math.floor(Date.now() / 1000);
    const nonce = 'nonce-no-db-12345';
    const payload = {
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-30',
        source: 'psx-dps',
        totalBars: 0,
        totalSnapshots: 0,
        totalIndices: 0,
        payloadSha256: 'a'.repeat(64),
      },
      bars: [],
      indices: [],
      collectorRunId: 'test-run-no-db',
      timestamp,
      nonce,
    };
    const body = JSON.stringify(payload);
    const headers = await buildSignedHeaders(body, timestamp, nonce);

    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers,
        body,
      },
      {
        ...baseMockEnv,
        KV: createMockKV(),
      }
    );
    expect(res.status).toBe(500);
    const data = (await res.json()) as any;
    expect(data.reason).toContain('D1 Database binding required');
  });

  it('POST /v1/admin/ingest detects and blocks nonce replay attacks atomically via SQLite D1', async () => {
    const { db } = makeDb();
    const mockKv = createMockKV();
    const timestamp = Math.floor(Date.now() / 1000);
    const duplicateNonce = 'replay-nonce-attack-999';
    const payload = {
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-30',
        source: 'psx-dps',
        totalBars: 0,
        totalSnapshots: 0,
        totalIndices: 0,
        payloadSha256: 'b'.repeat(64),
      },
      bars: [],
      indices: [],
      collectorRunId: 'test-run-replay',
      timestamp,
      nonce: duplicateNonce,
    };
    const body = JSON.stringify(payload);
    const headers = await buildSignedHeaders(body, timestamp, duplicateNonce);
    const mockEnv = { ...baseMockEnv, DB: db, KV: mockKv };

    // First request: valid
    const res1 = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, mockEnv);
    expect(res1.status).toBe(200);

    // Second request with SAME nonce: must be rejected as replay attack!
    const res2 = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, mockEnv);
    expect(res2.status).toBe(401);
    const data = (await res2.json()) as any;
    expect(data.reason).toContain('replay attack detected');
  });

  it('POST /v1/admin/ingest stages records then atomically publishes them (two-phase commit)', async () => {
    const { db } = makeDb();
    const timestamp = Math.floor(Date.now() / 1000);
    const nonce = 'two-phase-nonce-123';
    const payload = {
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-30',
        source: 'psx-dps',
        totalBars: 1,
        totalSnapshots: 0,
        totalIndices: 0,
        payloadSha256: 'c'.repeat(64),
      },
      bars: [
        {
          source: 'psx-dps',
          symbol: 'SYS',
          tradingDate: '2026-10-30',
          revision: 0,
          open: 450.0,
          high: 460.0,
          low: 445.0,
          close: 455.0,
          volume: 50000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: 'c'.repeat(64),
          fetchedAtUtc: new Date().toISOString(),
        },
      ],
      indices: [],
      collectorRunId: 'test-run-staging-publish',
      timestamp,
      nonce,
    };
    const body = JSON.stringify(payload);
    const headers = await buildSignedHeaders(body, timestamp, nonce);
    const mockEnv = { ...baseMockEnv, DB: db, KV: createMockKV() };

    const res = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, mockEnv);
    expect(res.status).toBe(200);

    // Verify idempotent re-ingest with fresh nonce and matching envelope nonce
    const nonce2 = 'two-phase-nonce-456';
    const body2 = JSON.stringify({ ...payload, nonce: nonce2 });
    const headers2 = await buildSignedHeaders(body2, timestamp, nonce2);
    const resIdempotent = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: headers2, body: body2 },
      mockEnv
    );
    expect(resIdempotent.status).toBe(200);
    const idempotentData = (await resIdempotent.json()) as any;
    expect(idempotentData.idempotent).toBe(true);
    expect(idempotentData.message).toContain('idempotent');
  });

  it('GET /v1/stocks/:ticker/history activates bars via manifest.payloadSha256 and supports from/to filtering', async () => {
    const { db } = makeDb();
    const mockEnv = { ...baseMockEnv, DB: db, KV: createMockKV() };

    const timestamp = Math.floor(Date.now() / 1000);
    const nonce = 'history-test-nonce-1';
    const payloadSha256 = 'd'.repeat(64);

    const payload = {
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-31',
        source: 'psx-dps',
        totalBars: 2,
        totalSnapshots: 0,
        totalIndices: 0,
        payloadSha256,
      },
      bars: [
        {
          source: 'psx-dps',
          symbol: 'OGDC',
          tradingDate: '2026-10-30',
          revision: 0,
          open: 150.0,
          high: 155.0,
          low: 149.0,
          close: 153.0,
          volume: 1000000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: 'e'.repeat(64),
          fetchedAtUtc: new Date().toISOString(),
        },
        {
          source: 'psx-dps',
          symbol: 'OGDC',
          tradingDate: '2026-10-31',
          revision: 0,
          open: 153.0,
          high: 157.0,
          low: 152.0,
          close: 156.0,
          volume: 1200000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: 'f'.repeat(64),
          fetchedAtUtc: new Date().toISOString(),
        },
      ],
      indices: [],
      collectorRunId: 'run-history-ogdc',
      timestamp,
      nonce,
    };

    const body = JSON.stringify(payload);
    const headers = await buildSignedHeaders(body, timestamp, nonce);

    const ingestRes = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, mockEnv);
    expect(ingestRes.status).toBe(200);

    const allRes = await app.request('/v1/stocks/OGDC/history', {}, mockEnv);
    expect(allRes.status).toBe(200);
    const allData = (await allRes.json()) as any;
    expect(allData.symbol).toBe('OGDC');
    expect(allData.barsCount).toBe(2);

    const fromRes = await app.request('/v1/stocks/OGDC/history?from=2026-10-31', {}, mockEnv);
    expect(fromRes.status).toBe(200);
    const fromData = (await fromRes.json()) as any;
    expect(fromData.barsCount).toBe(1);
    expect(fromData.bars[0].trading_date).toBe('2026-10-31');

    const toRes = await app.request('/v1/stocks/OGDC/history?to=2026-10-30', {}, mockEnv);
    expect(toRes.status).toBe(200);
    const toData = (await toRes.json()) as any;
    expect(toData.barsCount).toBe(1);
    expect(toData.bars[0].trading_date).toBe('2026-10-30');

    const emptyRes = await app.request('/v1/stocks/OGDC/history?from=2026-11-05', {}, mockEnv);
    expect(emptyRes.status).toBe(200);
    const emptyData = (await emptyRes.json()) as any;
    expect(emptyData.barsCount).toBe(0);
  });

  it('GET /v1/market/latest returns snapshot and observations with ?observations=true', async () => {
    const { db } = makeDb();
    const mockEnv = { ...baseMockEnv, DB: db, KV: createMockKV() };

    const timestamp = Math.floor(Date.now() / 1000);
    const nonce = 'snapshot-obs-nonce-1';
    const payloadSha256 = 'a'.repeat(64);
    const batchId = '123e4567-e89b-12d3-a456-426614174000';

    const payload = {
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-31',
        source: 'psx-dps',
        totalBars: 0,
        totalSnapshots: 2,
        totalIndices: 0,
        payloadSha256,
      },
      bars: [],
      snapshot: {
        batchId,
        tradingDate: '2026-10-31',
        source: 'psx-dps',
        rawSha256: payloadSha256,
        totalSymbols: 2,
        fetchedAtUtc: new Date().toISOString(),
        observations: [
          {
            symbol: 'OGDC',
            current: 155.0,
            change: 2.5,
            changePercent: 1.64,
            volume: 850000,
            high: 156.0,
            low: 152.0,
          },
          {
            symbol: 'ENGRO',
            current: 320.0,
            change: -1.2,
            changePercent: -0.37,
            volume: 420000,
            high: 323.0,
            low: 318.0,
          },
        ],
      },
      indices: [],
      collectorRunId: 'run-snapshot-test',
      timestamp,
      nonce,
    };

    const body = JSON.stringify(payload);
    const headers = await buildSignedHeaders(body, timestamp, nonce);

    const ingestRes = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, mockEnv);
    expect(ingestRes.status).toBe(200);

    const latestRes = await app.request('/v1/market/latest', {}, mockEnv);
    expect(latestRes.status).toBe(200);
    const latestData = (await latestRes.json()) as any;
    expect(latestData.batchId).toBe(batchId);
    expect(latestData.symbolsCount).toBe(2);
    expect(latestData.observations).toBeUndefined();

    const latestWithObsRes = await app.request('/v1/market/latest?observations=true', {}, mockEnv);
    expect(latestWithObsRes.status).toBe(200);
    const latestWithObsData = (await latestWithObsRes.json()) as any;
    expect(latestWithObsData.batchId).toBe(batchId);
    expect(latestWithObsData.observations).toBeDefined();
    expect(latestWithObsData.observations.length).toBe(2);
    expect(latestWithObsData.observations.map((o: any) => o.symbol).sort()).toEqual(['ENGRO', 'OGDC']);
  });
});
