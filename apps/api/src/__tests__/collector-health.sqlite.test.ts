import { afterEach, describe, expect, it, vi } from 'vitest';
import app from '../index';
import { recordCollectorReceipt, readCollectorActivity } from '../health/collector';
import { createSqliteD1, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

const path = '/v1/admin/coord/health';
const secret = 'fixture-signing-secret-at-least-32-characters';
const env = {
  CLOUDFLARE_CLIENT_ID: 'fixture-id',
  CLOUDFLARE_CLIENT_SECRET: 'fixture-secret',
  INGEST_HMAC_SECRET: secret,
};
const runId = 'run-0123456789ab';

describe('collector health receipts and watchdog', () => {
  let fixture: SqliteD1Handle | undefined;

  afterEach(() => {
    fixture?.close();
    vi.restoreAllMocks();
  });

  async function post(db: D1Database, fields: object) {
    const timestamp = Math.floor(Date.now() / 1000);
    const nonce = crypto.randomUUID().replaceAll('-', '');
    const body = JSON.stringify({ ...fields, timestamp, nonce });
    const { signature, bodySha256 } = await signIngestRequest({
      secret, method: 'POST', path, timestamp, nonce, body,
    });
    return app.request(path, {
      method: 'POST',
      body,
      headers: {
        'Content-Type': 'application/json',
        'CF-Access-Client-Id': env.CLOUDFLARE_CLIENT_ID,
        'CF-Access-Client-Secret': env.CLOUDFLARE_CLIENT_SECRET,
        'X-Ingest-Signature': signature,
        'X-Ingest-Timestamp': String(timestamp),
        'X-Ingest-Nonce': nonce,
        'X-Ingest-Body-SHA256': bodySha256,
      },
    }, { ...env, DB: db });
  }

  it('authenticates, bounds and reads back an archive-pending heartbeat without inventing success', async () => {
    const { db, raw } = fixture = createSqliteD1();
    const startedAtUtc = new Date(Date.now() - 1000).toISOString();
    const fields = { runId, startedAtUtc, outcome: 'STARTED' };

    expect((await app.request(path, { method: 'POST' }, { ...env, DB: db })).status).toBe(403);
    expect((await post(db, { ...fields, message: 'unsupported free text' })).status).toBe(400);
    expect((await post(db, { ...fields, startedAtUtc: '2026-02-30T01:00:00.000Z' })).status).toBe(400);
    const started = await post(db, fields);
    expect(started.status).toBe(200);
    expect(await started.json()).toEqual({ recorded: true });

    const terminal = { ...fields, outcome: 'ARCHIVE_COMMITTED_INGEST_PENDING' };
    expect((await post(db, terminal)).status).toBe(200);
    expect((await post(db, terminal)).status).toBe(200);
    expect((await post(db, { ...fields, outcome: 'FULLY_SUCCESSFUL_CYCLE' })).status).toBe(409);
    expect(raw.prepare('SELECT COUNT(*) AS count FROM health_logs').get()).toEqual({ count: 2 });

    const response = await app.request('/v1/health', {}, { DB: db });
    expect(await response.json()).toMatchObject({
      lastAttemptUtc: startedAtUtc,
      lastSuccessfulIngestUtc: null,
      lastPublishUtc: null,
      lastCollectorOutcome: 'ARCHIVE_COMMITTED_INGEST_PENDING',
      lastVerifiedSourceCycleUtc: null,
      staleBadge: true,
      recentCollectionGapCount: 1,
      watchdogStatus: 'COLLECTION_GAP',
    });
  });

  it('flags an unfinished attempt after grace, despite a later market-closed observation', async () => {
    const { db, raw } = fixture = createSqliteD1();
    const now = Date.now();
    const start = now - 16 * 60_000;
    await recordCollectorReceipt(db, {
      runId, startedAtUtc: new Date(start).toISOString(), outcome: 'STARTED',
    }, start);
    await recordCollectorReceipt(db, {
      runId: 'run-123456789abc', startedAtUtc: new Date(now).toISOString(), outcome: 'MARKET_CLOSED',
    }, now);

    expect(await readCollectorActivity(db, start + 14 * 60_000)).toMatchObject({
      watchdogStatus: 'NO_ACTIVE_GAP',
    });
    expect(await readCollectorActivity(db, now)).toMatchObject({
      lastCollectorOutcome: 'MARKET_CLOSED',
      watchdogStatus: 'OVERDUE',
      recentCollectionGapCount: 1,
    });
    const log = vi.spyOn(console, 'info').mockImplementation(() => {});
    const network = vi.spyOn(globalThis, 'fetch');
    await app.scheduled({ scheduledTime: now } as ScheduledController, { DB: db });
    expect(log).toHaveBeenCalledWith('collector_watchdog', {
      activity: 'OVERDUE', publication: 'NO_VERIFIED_PUBLICATION', recentCollectionGapCount: 1,
    });
    expect(network).not.toHaveBeenCalled();
    expect(raw.prepare('SELECT COUNT(*) AS count FROM health_logs').get()).toEqual({ count: 2 });
  });

  it('keeps a publication gap visible until a retry succeeds', async () => {
    const { db } = fixture = createSqliteD1();
    const now = Date.now();
    const retry = 'run-123456789abc';
    const startedAtUtc = new Date(now - 1000).toISOString();
    await recordCollectorReceipt(db, {
      runId, startedAtUtc: new Date(now - 10_000).toISOString(), outcome: 'INGEST_FAILED',
    }, now - 5000);
    await recordCollectorReceipt(db, { runId: retry, startedAtUtc, outcome: 'STARTED' }, now - 1000);
    expect(await readCollectorActivity(db, now)).toMatchObject({
      lastCollectorOutcome: 'STARTED', watchdogStatus: 'COLLECTION_GAP',
    });
    await recordCollectorReceipt(db, { runId: retry, startedAtUtc, outcome: 'FULLY_SUCCESSFUL_CYCLE' }, now);
    expect(await readCollectorActivity(db, now)).toMatchObject({
      lastCollectorOutcome: 'FULLY_SUCCESSFUL_CYCLE', watchdogStatus: 'NO_ACTIVE_GAP',
    });
  });

  it('keeps a newer attempt ahead of an older completion', async () => {
    const { db } = fixture = createSqliteD1();
    const now = Date.now();
    const old = new Date(now - 300_000).toISOString();
    const latest = new Date(now - 1000).toISOString();
    await recordCollectorReceipt(db, {
      runId: 'run-123456789abc', startedAtUtc: latest, outcome: 'STARTED',
    }, now - 1000);
    await recordCollectorReceipt(db, { runId, startedAtUtc: old, outcome: 'DATA_UNCHANGED' }, now);
    expect(await readCollectorActivity(db, now)).toMatchObject({
      lastAttemptUtc: latest,
      lastCollectorOutcome: 'STARTED',
      lastVerifiedSourceCycleUtc: new Date(now).toISOString(),
      recentCollectionGapCount: 0,
    });
  });
});
