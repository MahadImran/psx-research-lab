import { afterEach, describe, expect, it } from 'vitest';
import app from '../index';
import { createMockKV, createSqliteD1, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

const ACCESS_ID = 'history-test-client';
const ACCESS_SECRET = 'history-test-client-secret';
const HMAC_SECRET = 'history-test-secret-of-at-least-32-characters';
const accessHeaders = {
  'CF-Access-Client-Id': ACCESS_ID,
  'CF-Access-Client-Secret': ACCESS_SECRET,
};
const ingestPath = '/v1/admin/ingest';
const verificationPath = '/v1/admin/coord/state';
const historyId = `history-v1-${'a'.repeat(64)}`;
const liveId = 'live-publication-test';
const historicalDay = '2024-08-07';
const rawHash = 'b'.repeat(64);
const compressedHash = 'c'.repeat(64);
const payloadHash = 'd'.repeat(64);
const rowHash = 'e'.repeat(64);
const archivePath = `raw/2024/08/07/psx-dps_historical_date_${rawHash}.raw.gz`;

function ingestCandidate(batchId: string, tradingDate: string, capturedAt: string, revision = 0) {
  return {
    collectorRunId: batchId,
    manifest: {
      cycleId: batchId,
      manifestVersion: '1.0.0',
      generatedAtUtc: capturedAt,
      tradingDate,
      source: 'psx-dps',
      totalBars: 1,
      totalSnapshots: 0,
      totalIndices: 0,
      payloadSha256: payloadHash,
      archivePath,
      verifiedArchiveFiles: [archivePath],
      fileHashes: { [archivePath]: compressedHash },
      fileMetadata: { [archivePath]: { raw_sha256: rawHash, compressed_sha256: compressedHash } },
    },
    bars: [{
      source: 'psx-dps', symbol: 'OGDC', tradingDate, revision,
      open: 100, high: 103, low: 99, close: 102, volume: 200, hash: rowHash,
      dataGrade: 'GRADE_A', isQuarantined: false, fetchedAtUtc: capturedAt,
    }],
    snapshot: null,
    indices: [],
  };
}

describe('M3-05 historical settlement publication', () => {
  let handle: SqliteD1Handle | undefined;

  afterEach(() => {
    handle?.close();
    handle = undefined;
  });

  function makeEnv() {
    handle = createSqliteD1();
    return {
      CLOUDFLARE_CLIENT_ID: ACCESS_ID,
      CLOUDFLARE_CLIENT_SECRET: ACCESS_SECRET,
      INGEST_HMAC_SECRET: HMAC_SECRET,
      DB: handle.db,
      KV: createMockKV(),
    };
  }

  async function postSigned(
    env: ReturnType<typeof makeEnv>,
    path: string,
    payload: Record<string, unknown>,
    nonce: string
  ) {
    const timestamp = Math.floor(Date.now() / 1000);
    const body = JSON.stringify({ ...payload, timestamp, nonce });
    const { signature, bodySha256 } = await signIngestRequest({
      secret: HMAC_SECRET, method: 'POST', path, timestamp, nonce, body,
    });
    return app.request(path, {
      method: 'POST',
      headers: {
        ...accessHeaders,
        'Content-Type': 'application/json',
        'X-Ingest-Signature': signature,
        'X-Ingest-Timestamp': String(timestamp),
        'X-Ingest-Nonce': nonce,
        'X-Ingest-Body-SHA256': bodySha256,
      },
      body,
    }, env);
  }

  function publish(
    env: ReturnType<typeof makeEnv>,
    candidate: ReturnType<typeof ingestCandidate>,
    nonce: string
  ) {
    return postSigned(env, ingestPath, candidate, nonce);
  }

  it('keeps live freshness stable and exposes the accepted historical batch by version and protected row count', async () => {
    const env = makeEnv();
    const liveCapture = new Date(Date.now() - 60_000).toISOString();
    const live = ingestCandidate(liveId, liveCapture.slice(0, 10), liveCapture);
    expect((await publish(env, live, 'live-publication-nonce')).status).toBe(200);
    const before = await postSigned(env, verificationPath, { historyPublication: true }, 'history-verification-before');
    expect(before.status).toBe(200);
    const liveStatus = await before.json();
    expect(liveStatus).toEqual({
      historyPublicationVersion: 1,
      authorityMode: 'LEGACY_GITHUB',
      live: {
        activeDataVersion: `${live.manifest.tradingDate}-v1`,
        ingestionId: liveId,
        lastIngestUtc: liveCapture,
        publishVersion: 1,
        payloadSha256: payloadHash,
      },
    });
    const latestCache = await env.KV.get('latest_manifest');
    const latestIngestCache = await env.KV.get('last_ingest_utc');
    expect(latestCache).toBeTruthy();
    expect(latestIngestCache).toBeTruthy();

    const historical = ingestCandidate(historyId, historicalDay, new Date().toISOString());
    const response = await publish(env, historical, 'history-publication-nonce');
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({ status: 'ACCEPTED', batchId: historyId, publishVersion: 2 });

    const retry = await publish(env, historical, 'history-publication-retry');
    expect(retry.status).toBe(200);
    expect(await retry.json()).toMatchObject({ status: 'ACCEPTED', idempotent: true, publishVersion: 2 });

    const status = await app.request('/v1/data/status', {}, env);
    expect(await status.json()).toMatchObject({ publishVersion: 1, lastIngestUtc: liveCapture });
    const health = await app.request('/v1/health', {}, env);
    expect(await health.json()).toMatchObject({ lastSuccessfulIngestUtc: liveCapture, staleBadge: false });
    const latest = await app.request('/v1/data/manifest', {}, env);
    expect(await latest.json()).toMatchObject({ ingestionId: liveId, publishVersion: 1 });
    const version = await app.request('/v1/data/manifest?version=2', {}, env);
    const manifest = await version.json();
    expect(manifest).toMatchObject({
      ingestionId: historyId,
      payloadSha256: payloadHash,
      archivePath,
      fileHashes: { [archivePath]: compressedHash },
      fileMetadata: { [archivePath]: { raw_sha256: rawHash, compressed_sha256: compressedHash } },
    });
    expect(await env.KV.get('latest_manifest')).toBe(latestCache);
    expect(await env.KV.get('last_ingest_utc')).toBe(latestIngestCache);
    expect(JSON.parse((await env.KV.get('manifest:v2')) ?? '{}')).toMatchObject({ ingestionId: historyId });

    const readback = await postSigned(env, verificationPath, { historyPublication: true, batchId: historyId }, 'history-verification-after');
    expect(readback.status).toBe(200);
    expect(await readback.json()).toMatchObject({
      ...(liveStatus as Record<string, unknown>),
      readback: {
        batchId: historyId, publishVersion: 2, tradingDate: historicalDay,
        recordsCount: 1, activeRows: 1, payloadSha256: payloadHash, manifest,
      },
    });
    const rows = await app.request(`/v1/stocks/OGDC/history?from=${historicalDay}&to=${historicalDay}`, {}, env);
    expect(await rows.json()).toMatchObject({
      barsCount: 1, bars: [{ trading_date: historicalDay, row_hash: rowHash }],
    });
  });

  it('does not treat a first-ever historical batch as live data', async () => {
    const env = makeEnv();
    const historical = ingestCandidate(historyId, historicalDay, new Date().toISOString());
    expect((await publish(env, historical, 'history-only-nonce')).status).toBe(200);
    const status = await app.request('/v1/data/status', {}, env);
    expect(await status.json()).toMatchObject({ publishVersion: null, lastIngestUtc: null, activeDataVersion: 'NONE' });
    const serviceStatus = await postSigned(env, verificationPath, { historyPublication: true }, 'history-only-verification');
    expect(await serviceStatus.json()).toEqual({
      historyPublicationVersion: 1, authorityMode: 'LEGACY_GITHUB', live: null,
    });
    expect((await app.request('/v1/data/manifest', {}, env)).status).toBe(404);
    expect(await env.KV.get('latest_manifest')).toBeNull();
  });

  it('requires service credentials plus HMAC, rejects replays, and validates an optional batch ID', async () => {
    const env = makeEnv();
    expect((await app.request(verificationPath, { method: 'POST' }, env)).status).toBe(403);
    expect((await app.request(verificationPath, {
      method: 'POST', headers: { ...accessHeaders, 'Content-Type': 'application/json' }, body: '{}',
    }, env)).status).toBe(401);
    expect((await postSigned(env, verificationPath, { historyPublication: true }, 'history-verification-signature')).status).toBe(200);
    expect((await postSigned(env, verificationPath, { historyPublication: true }, 'history-verification-signature')).status).toBe(401);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: null }, 'history-invalid-batch-id')).status).toBe(400);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: liveId }, 'history-invalid-batch-prefix')).status).toBe(400);
    expect((await postSigned(env, verificationPath, { historyPublication: true, unexpected: 1 }, 'history-invalid-extra-key')).status).toBe(400);
  });

  it('fails readback when active rows do not match the accepted batch date', async () => {
    const env = makeEnv();
    const historical = ingestCandidate(historyId, historicalDay, new Date().toISOString());
    expect((await publish(env, historical, 'history-readback-scope')).status).toBe(200);
    handle?.raw.prepare('UPDATE daily_bars SET trading_date = ? WHERE ingestion_id = ?')
      .run('2024-08-08', historyId);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: historyId }, 'history-verify-tampered')).status).toBe(409);
  });

  it('rejects settlement batches with wrong row scope, wrong provenance, or a current Karachi date', async () => {
    const env = makeEnv();
    const now = new Date();
    const currentKarachiDay = new Date(now.getTime() + 5 * 60 * 60 * 1000).toISOString().slice(0, 10);
    const historical = ingestCandidate(historyId, historicalDay, now.toISOString());
    const wrongDate = { ...historical, bars: [{ ...historical.bars[0], tradingDate: '2024-08-06' }] };
    const wrongArchive = { ...historical, manifest: { ...historical.manifest, archivePath: 'unverified.gz' } };
    const current = ingestCandidate(historyId, currentKarachiDay, now.toISOString());
    expect((await publish(env, wrongDate, 'history-invalid-date')).status).toBe(400);
    expect((await publish(env, wrongArchive, 'history-invalid-archive')).status).toBe(400);
    expect((await publish(env, current, 'history-current-date')).status).toBe(400);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: historyId }, 'history-verify-invalid')).status).toBe(404);
    expect(handle?.raw.prepare('SELECT COUNT(*) AS count FROM raw_ingestions').get()).toMatchObject({ count: 0 });
  });

  it('preserves accepted active rows when an overlapping historical revision attempts to replace them', async () => {
    const env = makeEnv();
    const current = new Date().toISOString();
    const existing = ingestCandidate(liveId, historicalDay, current);
    expect((await publish(env, existing, 'already-active-nonce')).status).toBe(200);
    const overlapping = ingestCandidate(historyId, historicalDay, current, 1);
    expect((await publish(env, overlapping, 'overlap-history-nonce')).status).toBe(409);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: historyId }, 'history-verify-overlap')).status).toBe(404);
    expect(handle?.raw.prepare('SELECT ingestion_id FROM daily_bars WHERE is_active = 1').all()).toEqual([
      { ingestion_id: liveId },
    ]);
  });

  it('rejects an overlapping history batch when ordinary ingestion wins just before atomic activation', async () => {
    const env = makeEnv();
    const capture = new Date().toISOString();
    const history = ingestCandidate(historyId, historicalDay, capture, 1);
    const ordinary = ingestCandidate(liveId, historicalDay, capture);
    let ordinaryResponse: Response | undefined;
    const batch = env.DB.batch.bind(env.DB);
    const interceptedDb = {
      ...env.DB,
      batch: async (statements: D1PreparedStatement[]) => {
        const reachesPublication = statements.some((statement) =>
          (statement as D1PreparedStatement & { __internal?: { sql: string } })
            .__internal?.sql.includes('INSERT INTO data_publications')
        );
        if (reachesPublication) {
          ordinaryResponse = await publish(env, ordinary, 'ordinary-overlaps-history');
        }
        return batch(statements);
      },
    } as D1Database;

    const historyResponse = await publish({ ...env, DB: interceptedDb }, history, 'concurrent-history-nonce');
    expect(ordinaryResponse?.status).toBe(200);
    expect(historyResponse.status).toBe(500);
    expect((await postSigned(env, verificationPath, { historyPublication: true, batchId: historyId }, 'history-verify-race')).status).toBe(404);
    expect(handle?.raw.prepare('SELECT ingestion_id FROM daily_bars WHERE is_active = 1').all()).toEqual([
      { ingestion_id: liveId },
    ]);
  });
});
