import { describe, it, expect, afterEach } from 'vitest';
import { execFileSync } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import app from '../index';
import { MAX_INGEST_BODY_BYTES } from '@psx/shared';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const COLLECTOR_SRC = resolve(__dirname, '../../../../services/collector/src');

describe('M2-08 Ingestion Protocol, HMAC v2, Schema, Idempotency & SQLite D1 Enforcement', () => {
  const TEST_SECRET = 'super-secret-hmac-key-for-test-32chars';
  const ACCESS_ID = 'cf-access-id-test';
  const ACCESS_SECRET = 'cf-access-secret-test';

  const openHandles: SqliteD1Handle[] = [];
  const makeDb = (opts?: { skipSchema?: boolean }) => {
    const h = createSqliteD1(opts);
    openHandles.push(h);
    return h;
  };

  afterEach(() => {
    while (openHandles.length > 0) {
      openHandles.pop()?.close();
    }
  });

  function makeEnv(db?: D1Database) {
    return {
      CLOUDFLARE_CLIENT_ID: ACCESS_ID,
      CLOUDFLARE_CLIENT_SECRET: ACCESS_SECRET,
      INGEST_HMAC_SECRET: TEST_SECRET,
      DB: db,
      KV: createMockKV(),
    };
  }

  function makePayload(overrides: Record<string, unknown> = {}) {
    const nowSec = Math.floor(Date.now() / 1000);
    const base = {
      manifest: {
        cycleId: 'cycle-2026-10-30-01',
        manifestVersion: '1.0.0',
        generatedAtUtc: '2026-10-30T10:30:00.654321+00:00',
        tradingDate: '2026-10-30',
        source: 'psx-dps',
        totalBars: 1,
        totalSnapshots: 0,
        totalIndices: 1,
        payloadSha256: '1'.repeat(64),
        archivePath: 'raw/2026/10/30/eod.json.gz',
        verifiedArchiveFiles: ['raw/2026/10/30/eod.json.gz'],
        fileHashes: {
          'raw/2026/10/30/eod.json.gz': '2'.repeat(64),
        },
        fileMetadata: {
          'raw/2026/10/30/eod.json.gz': {
            raw_sha256: '3'.repeat(64),
            semantic_sha256: '5'.repeat(64),
            compressed_sha256: '2'.repeat(64),
          },
        },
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
          close: 153.5,
          volume: 100000,
          isQuarantined: false,
          dataGrade: 'GRADE_A',
          hash: '4'.repeat(64),
          fetchedAtUtc: '2026-10-30T10:29:00.123456+00:00',
        },
      ],
      snapshot: null,
      indices: [
        {
          code: 'KSE100',
          current: 90123.45,
          change: 450.25,
          changePercent: 0.5,
          volume: 250000000,
          tradingDate: '2026-10-30',
          fetchedAtUtc: '2026-10-30T10:29:00.123456+00:00',
        },
      ],
      collectorRunId: 'cycle-2026-10-30-01',
      timestamp: nowSec,
      nonce: 'nonce_valid_0001',
    };
    return { ...base, ...overrides };
  }

  async function signedHeaders(
    body: string | Uint8Array,
    timestamp: number,
    nonce: string,
    opts?: { method?: string; path?: string; secret?: string; contentType?: string }
  ): Promise<Record<string, string>> {
    const { signature, bodySha256 } = await signIngestRequest({
      secret: opts?.secret || TEST_SECRET,
      method: opts?.method || 'POST',
      path: opts?.path || '/v1/admin/ingest',
      timestamp,
      nonce,
      body,
    });
    return {
      'CF-Access-Client-Id': ACCESS_ID,
      'CF-Access-Client-Secret': ACCESS_SECRET,
      'Content-Type': opts?.contentType || 'application/json; charset=utf-8',
      'X-Ingest-Signature': signature,
      'X-Ingest-Timestamp': String(timestamp),
      'X-Ingest-Nonce': nonce,
      'X-Ingest-Body-SHA256': bodySha256,
    };
  }

  it('rejects wildcard CORS on /v1/admin/ingest and rejects conflicting Access alias headers', async () => {
    const { db } = makeDb();
    const payload = makePayload();
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce);

    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: {
          ...headers,
          Origin: 'https://evil.example',
          'X-Cloudflare-Client-Id': 'different-id',
        },
        body,
      },
      makeEnv(db)
    );
    expect(res.status).toBe(403);
    expect(res.headers.get('Access-Control-Allow-Origin')).toBeNull();
    const data = (await res.json()) as any;
    expect(data.reason).toContain('Conflicting Cloudflare Access');
  });

  it('fails closed (500) on short INGEST_HMAC_SECRET (< 32 chars) and (503) on uninitialized DB schema', async () => {
    const { db } = makeDb();
    const payload = makePayload();
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce, {
      secret: 'too-short-secret-16',
    });

    const shortSecretRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers, body },
      { ...makeEnv(db), INGEST_HMAC_SECRET: 'too-short-secret-16' }
    );
    expect(shortSecretRes.status).toBe(500);

    const emptySchema = makeDb({ skipSchema: true });
    const validHeaders = await signedHeaders(body, payload.timestamp, payload.nonce);
    const brokenDbRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: validHeaders, body },
      makeEnv(emptySchema.db)
    );
    expect(brokenDbRes.status).toBe(503);
    const brokenData = (await brokenDbRes.json()) as any;
    expect(brokenData.reason).toContain('fail closed');
  });

  it('rejects wrong Content-Type (415), empty body (400), and unexpected query string (400)', async () => {
    const { db } = makeDb();
    const payload = makePayload();
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce);

    const queryRes = await app.request(
      '/v1/admin/ingest?extra=1',
      { method: 'POST', headers, body },
      makeEnv(db)
    );
    expect(queryRes.status).toBe(400);

    const mediaRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: { ...headers, 'Content-Type': 'text/plain' }, body },
      makeEnv(db)
    );
    expect(mediaRes.status).toBe(415);

    const emptyRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers, body: '' },
      makeEnv(db)
    );
    expect(emptyRes.status).toBe(400);
  });

  it('enforces strict body byte size limit via both Content-Length and chunked stream (413)', async () => {
    const { db } = makeDb();
    const payload = makePayload();
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce);

    const malformedClRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: { ...headers, 'Content-Length': '-5' }, body },
      makeEnv(db)
    );
    expect(malformedClRes.status).toBe(400);

    const declaredOverRes = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: { ...headers, 'Content-Length': String(MAX_INGEST_BODY_BYTES + 1) },
        body,
      },
      makeEnv(db)
    );
    expect(declaredOverRes.status).toBe(413);

    // Stream exceeding limit without Content-Length header
    const chunk = new Uint8Array(1024 * 1024);
    const stream = new ReadableStream({
      start(controller) {
        for (let i = 0; i < 6; i++) controller.enqueue(chunk);
        controller.close();
      },
    });
    const streamReq = new Request('http://localhost/v1/admin/ingest', {
      method: 'POST',
      headers: {
        'CF-Access-Client-Id': ACCESS_ID,
        'CF-Access-Client-Secret': ACCESS_SECRET,
        'Content-Type': 'application/json',
        'X-Ingest-Signature': '0'.repeat(64),
        'X-Ingest-Timestamp': String(payload.timestamp),
        'X-Ingest-Nonce': payload.nonce,
      },
      body: stream,
      // @ts-expect-error duplex required by Node Request for ReadableStream body
      duplex: 'half',
    });
    const streamRes = await app.request(streamReq, undefined, makeEnv(db));
    expect(streamRes.status).toBe(413);
  });

  it('binds HMAC v2 to method, path, timestamp, nonce, and exact raw body bytes', async () => {
    const { db } = makeDb();
    const payload = makePayload();
    const body = JSON.stringify(payload);
    const env = makeEnv(db);

    // Wrong path signed
    const wrongPathHeaders = await signedHeaders(body, payload.timestamp, 'nonce_path_001', {
      path: '/v1/admin/other',
    });
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: wrongPathHeaders, body }, env))
        .status
    ).toBe(401);

    // Wrong method signed
    const wrongMethodHeaders = await signedHeaders(body, payload.timestamp, 'nonce_method_01', {
      method: 'PUT',
    });
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: wrongMethodHeaders, body }, env))
        .status
    ).toBe(401);

    // Tampered body byte
    const validHeaders = await signedHeaders(body, payload.timestamp, payload.nonce);
    expect(
      (
        await app.request(
          '/v1/admin/ingest',
          { method: 'POST', headers: validHeaders, body: body + ' ' },
          env
        )
      ).status
    ).toBe(401);

    // Mismatched X-Ingest-Body-SHA256 header
    expect(
      (
        await app.request(
          '/v1/admin/ingest',
          {
            method: 'POST',
            headers: { ...validHeaders, 'X-Ingest-Body-SHA256': 'f'.repeat(64) },
            body,
          },
          env
        )
      ).status
    ).toBe(401);

    // Trailing junk in timestamp
    expect(
      (
        await app.request(
          '/v1/admin/ingest',
          {
            method: 'POST',
            headers: { ...validHeaders, 'X-Ingest-Timestamp': `${payload.timestamp}abc` },
            body,
          },
          env
        )
      ).status
    ).toBe(401);

    // Non-hex signature
    expect(
      (
        await app.request(
          '/v1/admin/ingest',
          {
            method: 'POST',
            headers: { ...validHeaders, 'X-Ingest-Signature': 'z'.repeat(64) },
            body,
          },
          env
        )
      ).status
    ).toBe(401);

    // Invalid nonce characters
    const badNonce = 'bad.nonce!chars';
    const badNonceHeaders = await signedHeaders(body, payload.timestamp, badNonce);
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: badNonceHeaders, body }, env))
        .status
    ).toBe(401);
  });

  it('rejects invalid UTF-8 bytes, non-object JSON, and header-to-body timestamp/nonce mismatches', async () => {
    const { db } = makeDb();
    const env = makeEnv(db);
    const nowSec = Math.floor(Date.now() / 1000);

    // Invalid UTF-8 bytes signed with valid HMAC
    const badUtf8 = new Uint8Array([0xff, 0xfe, 0xfd]);
    const utf8Headers = await signedHeaders(badUtf8, nowSec, 'nonce_utf8_001');
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: utf8Headers, body: badUtf8 }, env))
        .status
    ).toBe(400);

    // JSON array instead of object
    const arrayBody = '[]';
    const arrayHeaders = await signedHeaders(arrayBody, nowSec, 'nonce_array_001');
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: arrayHeaders, body: arrayBody }, env))
        .status
    ).toBe(400);

    // Envelope nonce disagrees with signed header nonce
    const mismatchPayload = makePayload({ timestamp: nowSec, nonce: 'envelope_nonce_99' });
    const mismatchBody = JSON.stringify(mismatchPayload);
    const mismatchHeaders = await signedHeaders(mismatchBody, nowSec, 'header_nonce_111');
    const mismatchRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: mismatchHeaders, body: mismatchBody },
      env
    );
    expect(mismatchRes.status).toBe(401);
  });

  it('rejects schema violations: extra fields, non-hex digest, bad date, path traversal, count mismatch, duplicate keys', async () => {
    const { db } = makeDb();
    const env = makeEnv(db);
    const nowSec = Math.floor(Date.now() / 1000);

    const invalidCases: Array<{ name: string; payload: unknown }> = [
      {
        name: 'extra field on root payload',
        payload: makePayload({ unexpected: true }),
      },
      {
        name: 'non-hex payloadSha256',
        payload: makePayload({
          manifest: { ...makePayload().manifest, payloadSha256: 'g'.repeat(64) },
        }),
      },
      {
        name: 'invalid calendar date 2026-02-31',
        payload: makePayload({
          manifest: { ...makePayload().manifest, tradingDate: '2026-02-31' },
        }),
      },
      {
        name: 'archivePath traversal',
        payload: makePayload({
          manifest: { ...makePayload().manifest, archivePath: '../secrets/key.pem' },
        }),
      },
      {
        name: 'manifest.totalBars mismatch',
        payload: makePayload({
          manifest: { ...makePayload().manifest, totalBars: 99 },
        }),
      },
      {
        name: 'millisecond timestamp',
        payload: makePayload({
          timestamp: nowSec * 1000,
        }),
      },
      {
        name: 'duplicate bar key',
        payload: (() => {
          const p = makePayload();
          return {
            ...p,
            manifest: { ...p.manifest, totalBars: 2 },
            bars: [p.bars[0], p.bars[0]],
          };
        })(),
      },
    ];

    for (let i = 0; i < invalidCases.length; i++) {
      const tc = invalidCases[i];
      const nonce = `nonce_schema_${String(i).padStart(3, '0')}`;
      const body = JSON.stringify({ ...(tc.payload as Record<string, unknown>), nonce });
      const headers = await signedHeaders(body, (tc.payload as any).timestamp, nonce);
      // Note: ms timestamp case fails header format check (401)
      const res = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, env);
      expect([400, 401], tc.name).toContain(res.status);
      if (tc.name !== 'millisecond timestamp') {
        expect(res.status, tc.name).toBe(400);
      }
    }
  });

  it('enforces atomic unique nonce replay protection under concurrent requests in real SQLite', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);
    const payload = makePayload({ nonce: 'nonce_concurrent_01' });
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce);

    const [r1, r2] = await Promise.all([
      app.request('/v1/admin/ingest', { method: 'POST', headers, body }, env),
      app.request('/v1/admin/ingest', { method: 'POST', headers, body }, env),
    ]);

    const statuses = [r1.status, r2.status].sort();
    expect(statuses).toEqual([200, 401]);

    const nonceCount = raw.prepare('SELECT COUNT(*) as c FROM seen_nonces').get() as { c: number };
    expect(nonceCount.c).toBe(1);
  });

  it('accepts pipeline-shaped payload with FK-enforced SQLite, tracks indices in records_count, detects 409 conflicts, and allows matching FAILED retry', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);

    const payload = makePayload();
    const body = JSON.stringify(payload);
    const headers = await signedHeaders(body, payload.timestamp, payload.nonce);

    const okRes = await app.request('/v1/admin/ingest', { method: 'POST', headers, body }, env);
    expect(okRes.status).toBe(200);
    const okData = (await okRes.json()) as any;
    expect(okData.processedBars).toBe(1);
    expect(okData.processedIndices).toBe(1);

    // Verify FK row created and records_count includes bars + indices (1 + 1 = 2)
    const ingRow = raw
      .prepare('SELECT status, records_count, sha256 FROM raw_ingestions WHERE ingestion_id = ?')
      .get(payload.collectorRunId) as { status: string; records_count: number; sha256: string };
    expect(ingRow).toEqual({ status: 'ACCEPTED', records_count: 2, sha256: '1'.repeat(64) });
    const symRow = raw.prepare('SELECT symbol FROM symbols WHERE symbol = ?').get('OGDC');
    expect(symRow).toBeTruthy();

    // Conflict: same collectorRunId, DIFFERENT payloadSha256 -> 409 Conflict
    const conflictPayload = makePayload({
      nonce: 'nonce_conflict_001',
      manifest: { ...payload.manifest, payloadSha256: '9'.repeat(64) },
    });
    const conflictBody = JSON.stringify(conflictPayload);
    const conflictHeaders = await signedHeaders(conflictBody, conflictPayload.timestamp, conflictPayload.nonce);
    const conflictRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: conflictHeaders, body: conflictBody },
      env
    );
    expect(conflictRes.status).toBe(409);

    // Original accepted row must be completely untouched
    const afterConflict = raw
      .prepare('SELECT status, sha256 FROM raw_ingestions WHERE ingestion_id = ?')
      .get(payload.collectorRunId) as { status: string; sha256: string };
    expect(afterConflict).toEqual({ status: 'ACCEPTED', sha256: '1'.repeat(64) });

    // Seed a FAILED row for a second runId: conflicting payload -> 409, matching retry -> 200
    const failedRunId = 'cycle-2026-10-30-failed';
    raw
      .prepare(
        `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, status, records_count, fetched_at_utc)
         VALUES (?, ?, ?, ?, 'FAILED', ?, ?)`
      )
      .run(failedRunId, 'psx-dps', '2026-10-30', 'a'.repeat(64), 2, '2026-10-30T10:30:00.000Z');

    const badRetry = makePayload({
      collectorRunId: failedRunId,
      nonce: 'nonce_bad_retry_01',
      manifest: { ...payload.manifest, cycleId: failedRunId, payloadSha256: 'b'.repeat(64) },
    });
    const badRetryBody = JSON.stringify(badRetry);
    const badRetryHeaders = await signedHeaders(badRetryBody, badRetry.timestamp, badRetry.nonce);
    expect(
      (await app.request('/v1/admin/ingest', { method: 'POST', headers: badRetryHeaders, body: badRetryBody }, env))
        .status
    ).toBe(409);

    const goodRetry = makePayload({
      collectorRunId: failedRunId,
      nonce: 'nonce_good_retry_1',
      manifest: { ...payload.manifest, cycleId: failedRunId, payloadSha256: 'A'.repeat(64) },
    });
    const goodRetryBody = JSON.stringify(goodRetry);
    const goodRetryHeaders = await signedHeaders(goodRetryBody, goodRetry.timestamp, goodRetry.nonce);
    const goodRetryRes = await app.request(
      '/v1/admin/ingest',
      { method: 'POST', headers: goodRetryHeaders, body: goodRetryBody },
      env
    );
    expect(goodRetryRes.status).toBe(200);
    const retriedRow = raw
      .prepare('SELECT status, sha256 FROM raw_ingestions WHERE ingestion_id = ?')
      .get(failedRunId) as { status: string; sha256: string };
    expect(retriedRow.status).toBe('ACCEPTED');

    // Non-FAILED (STAGING) row with matching identity must return 409 Conflict
    const stagingRunId = 'cycle-2026-10-30-staging';
    raw
      .prepare(
        `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, status, records_count, fetched_at_utc)
         VALUES (?, ?, ?, ?, 'STAGING', ?, ?)`
      )
      .run(stagingRunId, 'psx-dps', '2026-10-30', 'd'.repeat(64), 2, '2026-10-30T10:30:00.000Z');
    const stagingRetry = makePayload({
      collectorRunId: stagingRunId,
      nonce: 'nonce_staging_try_1',
      manifest: { ...payload.manifest, cycleId: stagingRunId, payloadSha256: 'd'.repeat(64) },
    });
    const stagingRetryBody = JSON.stringify(stagingRetry);
    const stagingRetryHeaders = await signedHeaders(stagingRetryBody, stagingRetry.timestamp, stagingRetry.nonce);
    expect(
      (
        await app.request(
          '/v1/admin/ingest',
          { method: 'POST', headers: stagingRetryHeaders, body: stagingRetryBody },
          env
        )
      ).status
    ).toBe(409);
  });

  it('verifies real Python IngestClient HMAC v2 signature interoperability end-to-end', async () => {
    const { db } = makeDb();
    const env = makeEnv(db);
    const payload = makePayload({ nonce: 'nonce_py_interop_01' });
    const rawBody = JSON.stringify(payload);

    const pyCode = [
      'import json, sys',
      `sys.path.insert(0, ${JSON.stringify(COLLECTOR_SRC)})`,
      'from collector.ingest_client import IngestClient',
      'data = json.loads(sys.stdin.read())',
      'sig = IngestClient.compute_hmac_signature(data["secret"], data["timestamp"], data["nonce"], data["body"])',
      'body_sha = IngestClient.compute_body_sha256(data["body"])',
      'print(json.dumps({"signature": sig, "bodySha256": body_sha}))',
    ].join('; ');

    const out = execFileSync('python3', ['-c', pyCode], {
      encoding: 'utf8',
      input: JSON.stringify({
        secret: TEST_SECRET,
        timestamp: payload.timestamp,
        nonce: payload.nonce,
        body: rawBody,
      }),
    });
    const { signature, bodySha256 } = JSON.parse(out.trim()) as {
      signature: string;
      bodySha256: string;
    };

    const res = await app.request(
      '/v1/admin/ingest',
      {
        method: 'POST',
        headers: {
          'CF-Access-Client-Id': ACCESS_ID,
          'CF-Access-Client-Secret': ACCESS_SECRET,
          'Content-Type': 'application/json',
          'X-Ingest-Signature': signature,
          'X-Ingest-Timestamp': String(payload.timestamp),
          'X-Ingest-Nonce': payload.nonce,
          'X-Ingest-Body-SHA256': bodySha256,
        },
        body: rawBody,
      },
      env
    );
    expect(res.status).toBe(200);
    const data = (await res.json()) as any;
    expect(data.status).toBe('ACCEPTED');
  });
});
