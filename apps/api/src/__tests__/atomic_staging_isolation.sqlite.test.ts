import { describe, it, expect, afterEach } from 'vitest';
import app from '../index';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

describe('M2-09 Atomic Staging, Activation, Revision Safety & Read Isolation', () => {
  const TEST_SECRET = 'super-secret-hmac-key-for-test-32chars';
  const ACCESS_ID = 'cf-access-id-m209';
  const ACCESS_SECRET = 'cf-access-secret-m209';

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

  function makeEnv(db: D1Database, kv: KVNamespace = createMockKV()) {
    return {
      CLOUDFLARE_CLIENT_ID: ACCESS_ID,
      CLOUDFLARE_CLIENT_SECRET: ACCESS_SECRET,
      INGEST_HMAC_SECRET: TEST_SECRET,
      DB: db,
      KV: kv,
    };
  }

  function makeBar(overrides: Record<string, unknown> = {}) {
    return {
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
      fetchedAtUtc: '2026-10-30T10:29:00.000Z',
      ...overrides,
    };
  }

  function makeIndex(overrides: Record<string, unknown> = {}) {
    return {
      code: 'KSE100',
      current: 90000.0,
      change: 250.0,
      changePercent: 0.28,
      volume: 200000000,
      revision: 0,
      tradingDate: '2026-10-30',
      fetchedAtUtc: '2026-10-30T10:29:00.000Z',
      ...overrides,
    };
  }

  function makeSnapshot(batchId: string, overrides: Record<string, unknown> = {}) {
    const observations = (overrides.observations as any[]) || [
      {
        symbol: 'OGDC',
        current: 153.5,
        change: 1.5,
        changePercent: 0.99,
        volume: 100000,
        high: 155.0,
        low: 149.0,
      },
    ];
    return {
      source: 'psx-dps',
      batchId,
      tradingDate: '2026-10-30',
      fetchedAtUtc: '2026-10-30T10:29:00.000Z',
      totalSymbols: observations.length,
      observations,
      rawSha256: '5'.repeat(64),
      ...overrides,
    };
  }

  function makePayload(params: {
    runId: string;
    nonce: string;
    tradingDate?: string;
    payloadSha256?: string;
    bars?: any[];
    indices?: any[];
    snapshot?: any;
    generatedAtUtc?: string;
  }) {
    const bars = params.bars ?? [];
    const indices = params.indices ?? [];
    const snapshot = params.snapshot ?? null;
    const nowSec = Math.floor(Date.now() / 1000);
    return {
      manifest: {
        cycleId: params.runId,
        manifestVersion: '1.0.0',
        generatedAtUtc: params.generatedAtUtc ?? '2026-10-30T10:30:00.000Z',
        tradingDate: params.tradingDate ?? '2026-10-30',
        source: 'psx-dps',
        totalBars: bars.length,
        totalSnapshots: snapshot ? snapshot.observations.length : 0,
        totalIndices: indices.length,
        payloadSha256: params.payloadSha256 ?? '1'.repeat(64),
        archivePath: 'raw/2026/10/30/data.json.gz',
      },
      bars,
      snapshot,
      indices,
      collectorRunId: params.runId,
      timestamp: nowSec,
      nonce: params.nonce,
    };
  }

  async function postIngest(env: ReturnType<typeof makeEnv>, payload: Record<string, any>) {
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
          'CF-Access-Client-Id': ACCESS_ID,
          'CF-Access-Client-Secret': ACCESS_SECRET,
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

  it('keeps STAGING/FAILED multi-batch rows, symbols, indices, and snapshots invisible and allows clean retry', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);

    // Seed accepted baseline v1
    const snap1 = '11111111-1111-4111-8111-111111111111';
    const v1Res = await postIngest(
      env,
      makePayload({
        runId: 'run-v1',
        nonce: 'nonce_v1_base_01',
        payloadSha256: 'a'.repeat(64),
        bars: [makeBar({ symbol: 'OGDC', close: 150.0, high: 155.0, hash: '1'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE100', current: 90000.0 })],
        snapshot: makeSnapshot(snap1, { rawSha256: '2'.repeat(64) }),
      })
    );
    expect(v1Res.status).toBe(200);
    expect(((await v1Res.json()) as any).publishVersion).toBe(1);

    // Build v2 with > 90 staging statements so chunk 2 triggers
    const manyBars = Array.from({ length: 60 }, (_, i) =>
      makeBar({
        symbol: `NEW${String(i).padStart(2, '0')}`,
        tradingDate: '2026-10-31',
        open: 100 + i,
        high: 105 + i,
        low: 95 + i,
        close: 102 + i,
        hash: (i + 1).toString(16).padStart(64, '0'),
      })
    );
    const snap2 = '22222222-2222-4222-8222-222222222222';
    const v2Payload = makePayload({
      runId: 'run-v2-multibatch',
      nonce: 'nonce_v2_fail_01',
      tradingDate: '2026-10-31',
      generatedAtUtc: '2026-10-31T10:30:00.000Z',
      payloadSha256: 'b'.repeat(64),
      bars: manyBars,
      indices: [makeIndex({ code: 'KMI30', tradingDate: '2026-10-31', current: 145000.0 })],
      snapshot: makeSnapshot(snap2, { tradingDate: '2026-10-31', rawSha256: '3'.repeat(64) }),
    });

    // Inject failure on 2nd db.batch call (chunk 2 of staging)
    let batchCalls = 0;
    const origBatch = db.batch.bind(db);
    const faultyDb = {
      ...db,
      batch: async (stmts: D1PreparedStatement[]) => {
        batchCalls += 1;
        if (batchCalls === 2) {
          throw new Error('Injected staging chunk 2 failure');
        }
        return origBatch(stmts);
      },
    } as unknown as D1Database;

    const failRes = await postIngest(makeEnv(faultyDb), v2Payload);
    expect(failRes.status).toBe(500);

    // Confirm raw_ingestions transitioned to FAILED and chunk 1 rows are strictly inactive
    const ingRow = raw
      .prepare('SELECT status FROM raw_ingestions WHERE ingestion_id = ?')
      .get('run-v2-multibatch') as { status: string };
    expect(ingRow.status).toBe('FAILED');
    const stagedCount = raw
      .prepare('SELECT COUNT(*) as c FROM daily_bars WHERE ingestion_id = ? AND is_active = 1')
      .get('run-v2-multibatch') as { c: number };
    expect(stagedCount.c).toBe(0);

    // Every read route must see ONLY v1
    const syms = (await (await app.request('/v1/symbols', {}, env)).json()) as any[];
    expect(syms.map((s) => s.symbol)).toEqual(['OGDC']);

    const new00Hist = (await (await app.request('/v1/stocks/NEW00/history', {}, env)).json()) as any;
    expect(new00Hist.barsCount).toBe(0);

    const kmiRes = await app.request('/v1/indices/KMI30', {}, env);
    expect(kmiRes.status).toBe(404);

    const kseData = (await (await app.request('/v1/indices/KSE100', {}, env)).json()) as any;
    expect(kseData.current_value).toBe(90000.0);

    const latestSnap = (await (await app.request('/v1/market/latest', {}, env)).json()) as any;
    expect(latestSnap.batchId).toBe(snap1);

    const manifestData = (await (await app.request('/v1/data/manifest', {}, env)).json()) as any;
    expect(manifestData.publishVersion).toBe(1);
    expect(manifestData.activeDataVersion).toBe('2026-10-30-v1');

    const healthData = (await (await app.request('/v1/health', {}, env)).json()) as any;
    expect(healthData.activeDataVersion).toBe('2026-10-30-v1');

    // Retry same failed run cleanly without fault injection
    const retryRes = await postIngest(env, { ...v2Payload, nonce: 'nonce_v2_retry_01' });
    expect(retryRes.status).toBe(200);
    expect(((await retryRes.json()) as any).publishVersion).toBe(2);

    const symsAfter = (await (await app.request('/v1/symbols', {}, env)).json()) as any[];
    expect(symsAfter.length).toBe(61);
    const kmiAfter = await app.request('/v1/indices/KMI30', {}, env);
    expect(kmiAfter.status).toBe(200);
    const latestAfter = (await (await app.request('/v1/market/latest', {}, env)).json()) as any;
    expect(latestAfter.batchId).toBe(snap2);
  });

  it('rolls back entire publication batch atomically on publish failure, preserving prior active revisions', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);

    const snap1 = '33333333-3333-4333-8333-333333333333';
    const v1Res = await postIngest(
      env,
      makePayload({
        runId: 'run-pub-v1',
        nonce: 'nonce_pub_v1_001',
        payloadSha256: 'c'.repeat(64),
        bars: [makeBar({ symbol: 'OGDC', revision: 0, close: 150.0, high: 155.0, hash: '1'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE100', revision: 0, current: 90000.0 })],
        snapshot: makeSnapshot(snap1, { rawSha256: '2'.repeat(64) }),
      })
    );
    expect(v1Res.status).toBe(200);

    // Trigger fails on the final statement of publishStatements (after data_publications, symbols, bars, indices, snapshots)
    raw.exec(`
      CREATE TRIGGER fail_accept_v2
      BEFORE UPDATE OF status ON raw_ingestions
      WHEN NEW.ingestion_id = 'run-pub-v2' AND NEW.status = 'ACCEPTED'
      BEGIN
        SELECT RAISE(ABORT, 'simulated publication failure');
      END;
    `);

    const snap2 = '44444444-4444-4444-8444-444444444444';
    const v2Payload = makePayload({
      runId: 'run-pub-v2',
      nonce: 'nonce_pub_v2_001',
      payloadSha256: 'd'.repeat(64),
      bars: [
        makeBar({ symbol: 'OGDC', revision: 1, close: 155.0, high: 160.0, hash: '6'.repeat(64) }),
        makeBar({ symbol: 'ENGRO', revision: 0, close: 320.0, high: 325.0, low: 315.0, open: 318.0, hash: '7'.repeat(64) }),
      ],
      indices: [makeIndex({ code: 'KSE100', revision: 1, current: 91500.0 })],
      snapshot: makeSnapshot(snap2, { rawSha256: '8'.repeat(64), fetchedAtUtc: '2026-10-30T11:29:00.000Z' }),
    });

    const failPubRes = await postIngest(env, v2Payload);
    expect(failPubRes.status).toBe(500);

    // Verify full atomic rollback: v1 active, v2 inactive, no v2 publication row
    const pubs = raw.prepare('SELECT COUNT(*) as c FROM data_publications').get() as { c: number };
    expect(pubs.c).toBe(1);

    const v2Ing = raw
      .prepare('SELECT status FROM raw_ingestions WHERE ingestion_id = ?')
      .get('run-pub-v2') as { status: string };
    expect(v2Ing.status).toBe('FAILED');

    const ogdcHist = (await (await app.request('/v1/stocks/OGDC/history', {}, env)).json()) as any;
    expect(ogdcHist.barsCount).toBe(1);
    expect(ogdcHist.bars[0].revision).toBe(0);
    expect(ogdcHist.bars[0].close).toBe(150.0);

    const kseIdx = (await (await app.request('/v1/indices/KSE100', {}, env)).json()) as any;
    expect(kseIdx.revision).toBe(0);
    expect(kseIdx.current_value).toBe(90000.0);

    const syms = (await (await app.request('/v1/symbols', {}, env)).json()) as any[];
    expect(syms.map((s) => s.symbol)).toEqual(['OGDC']);

    const latestSnap = (await (await app.request('/v1/market/latest', {}, env)).json()) as any;
    expect(latestSnap.batchId).toBe(snap1);

    // Drop trigger and retry v2 -> publishes atomically, superseding rev 0 with rev 1
    raw.exec('DROP TRIGGER fail_accept_v2;');
    const retryRes = await postIngest(env, { ...v2Payload, nonce: 'nonce_pub_v2_002' });
    expect(retryRes.status).toBe(200);
    expect(((await retryRes.json()) as any).publishVersion).toBe(2);

    const ogdcAfter = (await (await app.request('/v1/stocks/OGDC/history', {}, env)).json()) as any;
    expect(ogdcAfter.barsCount).toBe(1);
    expect(ogdcAfter.bars[0].revision).toBe(1);
    expect(ogdcAfter.bars[0].close).toBe(155.0);

    const kseAfter = (await (await app.request('/v1/indices/KSE100', {}, env)).json()) as any;
    expect(kseAfter.revision).toBe(1);
    expect(kseAfter.current_value).toBe(91500.0);

    // Confirm rev 0 retained immutably in DB with is_active = 0
    const rev0Bar = raw
      .prepare('SELECT close, is_active FROM daily_bars WHERE symbol = ? AND revision = 0')
      .get('OGDC') as { close: number; is_active: number };
    expect(rev0Bar).toEqual({ close: 150.0, is_active: 0 });
  });

  it('aborts publication when staged rows or digest are tampered prior to atomic publish guard', async () => {
    const { db, raw } = makeDb();
    const origBatch = db.batch.bind(db);

    // Delete staged bar right before publication batch executes -> count guard must roll back
    let tampered = false;
    const guardedDb = {
      ...db,
      batch: async (stmts: D1PreparedStatement[]) => {
        if (!tampered && stmts.length > 0) {
          const isPublish = stmts.some((s: any) =>
            String(s?.__internal?.sql || '').includes('INSERT INTO data_publications')
          );
          if (isPublish) {
            tampered = true;
            raw.prepare('DELETE FROM daily_bars WHERE ingestion_id = ?').run('run-tampered-count');
          }
        }
        return origBatch(stmts);
      },
    } as unknown as D1Database;

    const res = await postIngest(
      makeEnv(guardedDb),
      makePayload({
        runId: 'run-tampered-count',
        nonce: 'nonce_tamper_001',
        bars: [makeBar({ symbol: 'LUCK', hash: '9'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE100', current: 90000.0 })],
      })
    );
    expect(res.status).toBe(500);
    expect((raw.prepare('SELECT COUNT(*) as c FROM data_publications').get() as { c: number }).c).toBe(0);
    expect((raw.prepare('SELECT COUNT(*) as c FROM index_history WHERE is_active = 1').get() as { c: number }).c).toBe(0);

    // Also mutate raw_ingestions.sha256 right before publish batch -> digest guard must roll back
    let tamperedDigest = false;
    const digestGuardedDb = {
      ...db,
      batch: async (stmts: D1PreparedStatement[]) => {
        if (!tamperedDigest && stmts.length > 0) {
          const isPublish = stmts.some((s: any) =>
            String(s?.__internal?.sql || '').includes('INSERT INTO data_publications')
          );
          if (isPublish) {
            tamperedDigest = true;
            raw
              .prepare('UPDATE raw_ingestions SET sha256 = ? WHERE ingestion_id = ?')
              .run('0'.repeat(64), 'run-tampered-digest');
          }
        }
        return origBatch(stmts);
      },
    } as unknown as D1Database;

    const digestRes = await postIngest(
      makeEnv(digestGuardedDb),
      makePayload({
        runId: 'run-tampered-digest',
        nonce: 'nonce_tamper_002',
        bars: [makeBar({ symbol: 'DGKC', hash: '8'.repeat(64) })],
        indices: [makeIndex({ code: 'KMIALLSHR', current: 55000.0 })],
      })
    );
    expect(digestRes.status).toBe(500);
    expect((raw.prepare('SELECT COUNT(*) as c FROM data_publications').get() as { c: number }).c).toBe(0);
    expect((raw.prepare('SELECT COUNT(*) as c FROM daily_bars WHERE symbol = ? AND is_active = 1').get('DGKC') as { c: number }).c).toBe(0);
    expect((raw.prepare('SELECT COUNT(*) as c FROM index_history WHERE code = ? AND is_active = 1').get('KMIALLSHR') as { c: number }).c).toBe(0);
  });

  it('compares snapshot observations deterministically independent of localeCompare vs SQLite BINARY collation', async () => {
    const { db } = makeDb();
    const env = makeEnv(db);
    const snapId = '66666666-6666-4666-8666-666666666666';
    // These symbols sort differently under ICU localeCompare vs SQLite BINARY code-unit order
    const obs = ['AB', 'A-C', 'A_B', 'A0'].map((symbol, i) => ({
      symbol,
      current: 100 + i,
      change: 1,
      changePercent: 1,
      volume: 1000,
      high: 101 + i,
      low: 99 + i,
    }));

    const firstRes = await postIngest(
      env,
      makePayload({
        runId: 'run-snap-order-1',
        nonce: 'nonce_snapord_01',
        payloadSha256: 'a'.repeat(64),
        snapshot: makeSnapshot(snapId, { rawSha256: 'b'.repeat(64), observations: obs }),
      })
    );
    expect(firstRes.status).toBe(200);

    // Second run reusing identical active snapshot with shuffled observation order must succeed (no spurious 409)
    const secondRes = await postIngest(
      env,
      makePayload({
        runId: 'run-snap-order-2',
        nonce: 'nonce_snapord_02',
        payloadSha256: 'c'.repeat(64),
        snapshot: makeSnapshot(snapId, { rawSha256: 'b'.repeat(64), observations: [...obs].reverse() }),
      })
    );
    expect(secondRes.status).toBe(200);
  });

  it('never destructively overwrites conflicting bar, index, snapshot, or batch content digest', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);
    const snapId = '55555555-5555-4555-8555-555555555555';

    const okRes = await postIngest(
      env,
      makePayload({
        runId: 'run-orig',
        nonce: 'nonce_orig_00001',
        payloadSha256: 'e'.repeat(64),
        bars: [makeBar({ symbol: 'OGDC', revision: 0, close: 150.0, high: 155.0, hash: '1'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE100', revision: 0, current: 90000.0 })],
        snapshot: makeSnapshot(snapId, { rawSha256: '2'.repeat(64) }),
      })
    );
    expect(okRes.status).toBe(200);

    // Same collectorRunId + same payloadSha256, mutated bar close -> 409 (content_sha256 mismatch)
    const mutatedRunRes = await postIngest(
      env,
      makePayload({
        runId: 'run-orig',
        nonce: 'nonce_mut_run_01',
        payloadSha256: 'e'.repeat(64),
        bars: [makeBar({ symbol: 'OGDC', revision: 0, close: 154.0, high: 155.0, hash: '1'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE100', revision: 0, current: 90000.0 })],
        snapshot: makeSnapshot(snapId, { rawSha256: '2'.repeat(64) }),
      })
    );
    expect(mutatedRunRes.status).toBe(409);

    // New runId, conflicting daily_bar at same rev 0 -> 409
    const conflictBarRes = await postIngest(
      env,
      makePayload({
        runId: 'run-conflict-bar',
        nonce: 'nonce_conf_bar_1',
        payloadSha256: 'f'.repeat(64),
        bars: [makeBar({ symbol: 'OGDC', revision: 0, close: 154.5, high: 155.0, hash: '3'.repeat(64) })],
      })
    );
    expect(conflictBarRes.status).toBe(409);

    // New runId, conflicting index_history at same rev 0 -> 409
    const conflictIdxRes = await postIngest(
      env,
      makePayload({
        runId: 'run-conflict-idx',
        nonce: 'nonce_conf_idx_1',
        payloadSha256: 'f'.repeat(64),
        indices: [makeIndex({ code: 'KSE100', revision: 0, current: 99999.0 })],
      })
    );
    expect(conflictIdxRes.status).toBe(409);

    // New runId, conflicting snapshot with same batchId -> 409
    const conflictSnapRes = await postIngest(
      env,
      makePayload({
        runId: 'run-conflict-snap',
        nonce: 'nonce_conf_snp_1',
        payloadSha256: 'f'.repeat(64),
        snapshot: makeSnapshot(snapId, {
          rawSha256: '2'.repeat(64),
          observations: [
            {
              symbol: 'OGDC',
              current: 199.0,
              change: 40.0,
              changePercent: 25.0,
              volume: 100000,
              high: 199.0,
              low: 149.0,
            },
          ],
        }),
      })
    );
    expect(conflictSnapRes.status).toBe(409);

    // Original accepted records must remain completely untouched
    expect(
      raw.prepare('SELECT close, is_active FROM daily_bars WHERE symbol = ? AND revision = 0').get('OGDC')
    ).toEqual({ close: 150.0, is_active: 1 });
    expect(
      raw.prepare('SELECT current_value, is_active FROM index_history WHERE code = ? AND revision = 0').get('KSE100')
    ).toEqual({ current_value: 90000.0, is_active: 1 });
    expect(
      raw.prepare('SELECT current_price FROM snapshot_observations WHERE batch_id = ?').get(snapId)
    ).toEqual({ current_price: 153.5 });
  });

  it('prevents older out-of-order revision from displacing active higher revision', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);

    const rev1Res = await postIngest(
      env,
      makePayload({
        runId: 'run-rev1',
        nonce: 'nonce_ooo_rev1_1',
        payloadSha256: '1'.repeat(64),
        bars: [makeBar({ symbol: 'PSO', revision: 1, close: 210.0, open: 205.0, high: 212.0, low: 204.0, hash: '1'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE30', revision: 1, current: 28000.0 })],
      })
    );
    expect(rev1Res.status).toBe(200);

    const rev0Res = await postIngest(
      env,
      makePayload({
        runId: 'run-rev0',
        nonce: 'nonce_ooo_rev0_1',
        payloadSha256: '2'.repeat(64),
        bars: [makeBar({ symbol: 'PSO', revision: 0, close: 206.0, open: 205.0, high: 208.0, low: 204.0, hash: '2'.repeat(64) })],
        indices: [makeIndex({ code: 'KSE30', revision: 0, current: 27500.0 })],
      })
    );
    expect(rev0Res.status).toBe(200);

    const hist = (await (await app.request('/v1/stocks/PSO/history', {}, env)).json()) as any;
    expect(hist.barsCount).toBe(1);
    expect(hist.bars[0].revision).toBe(1);
    expect(hist.bars[0].close).toBe(210.0);

    const idx = (await (await app.request('/v1/indices/KSE30', {}, env)).json()) as any;
    expect(idx.revision).toBe(1);
    expect(idx.current_value).toBe(28000.0);

    expect(
      raw.prepare('SELECT is_active FROM daily_bars WHERE symbol = ? AND revision = 0').get('PSO')
    ).toEqual({ is_active: 0 });
    expect(
      raw.prepare('SELECT is_active FROM index_history WHERE code = ? AND revision = 0').get('KSE30')
    ).toEqual({ is_active: 0 });
  });

  it('scopes activation to ingestion_id, never payload_sha256 alone', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);
    const sharedSha = '7'.repeat(64);

    // Seed a STAGING ingestion A with bar SYM_A sharing the exact same payload_sha256
    raw
      .prepare(
        `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, status, records_count, fetched_at_utc)
         VALUES ('run-shared-a', 'psx-dps', '2026-10-30', ?, 'STAGING', 1, '2026-10-30T10:00:00.000Z')`
      )
      .run(sharedSha);
    raw
      .prepare(
        `INSERT INTO symbols (symbol, name, is_index, is_active, first_seen_date, last_seen_date)
         VALUES ('SYMA', 'SYMA', 0, 0, '2026-10-30', '2026-10-30')`
      )
      .run();
    raw
      .prepare(
        `INSERT INTO daily_bars (source, symbol, trading_date, revision, open, high, low, close, volume, is_quarantined, data_grade, row_hash, payload_sha256, ingestion_id, fetched_at_utc, is_active)
         VALUES ('psx-dps', 'SYMA', '2026-10-30', 0, 10, 11, 9, 10.5, 100, 0, 'GRADE_A', ?, ?, 'run-shared-a', '2026-10-30T10:00:00.000Z', 0)`
      )
      .run('a'.repeat(64), sharedSha);

    // Publish ingestion B with the SAME payloadSha256
    const bRes = await postIngest(
      env,
      makePayload({
        runId: 'run-shared-b',
        nonce: 'nonce_shared_b_1',
        payloadSha256: sharedSha,
        bars: [makeBar({ symbol: 'SYMB', open: 20, high: 21, low: 19, close: 20.5, hash: 'b'.repeat(64) })],
      })
    );
    expect(bRes.status).toBe(200);

    const syms = (await (await app.request('/v1/symbols', {}, env)).json()) as any[];
    expect(syms.map((s) => s.symbol)).toEqual(['SYMB']);

    const symAHist = (await (await app.request('/v1/stocks/SYMA/history', {}, env)).json()) as any;
    expect(symAHist.barsCount).toBe(0);
    const symBHist = (await (await app.request('/v1/stocks/SYMB/history', {}, env)).json()) as any;
    expect(symBHist.barsCount).toBe(1);
  });

  it('handles concurrent activations, same-row races, and concurrent FAILED retries safely', async () => {
    const { db, raw } = makeDb();
    const env = makeEnv(db);

    // 1. Disjoint concurrent activations -> both succeed with distinct monotonic versions
    const [rA, rB] = await Promise.all([
      postIngest(
        env,
        makePayload({
          runId: 'run-conc-a',
          nonce: 'nonce_conc_a_001',
          payloadSha256: '1'.repeat(64),
          bars: [makeBar({ symbol: 'MEBL', open: 240, high: 245, low: 238, close: 243, hash: '1'.repeat(64) })],
        })
      ),
      postIngest(
        env,
        makePayload({
          runId: 'run-conc-b',
          nonce: 'nonce_conc_b_001',
          payloadSha256: '2'.repeat(64),
          bars: [makeBar({ symbol: 'UBL', open: 300, high: 305, low: 298, close: 303, hash: '2'.repeat(64) })],
        })
      ),
    ]);
    expect([rA.status, rB.status]).toEqual([200, 200]);
    const vA = ((await rA.json()) as any).publishVersion;
    const vB = ((await rB.json()) as any).publishVersion;
    expect([vA, vB].sort((x, y) => x - y)).toEqual([1, 2]);

    const manifest = (await (await app.request('/v1/data/manifest', {}, env)).json()) as any;
    expect(manifest.publishVersion).toBe(2);

    // 2. Same-row concurrent race with conflicting values -> strictly one winner (200), one loser (409)
    const [sr1, sr2] = await Promise.all([
      postIngest(
        env,
        makePayload({
          runId: 'run-same-row-1',
          nonce: 'nonce_samerow_01',
          payloadSha256: '4'.repeat(64),
          bars: [makeBar({ symbol: 'PIOC', open: 180, high: 185, low: 178, close: 182, hash: '4'.repeat(64) })],
        })
      ),
      postIngest(
        env,
        makePayload({
          runId: 'run-same-row-2',
          nonce: 'nonce_samerow_02',
          payloadSha256: '5'.repeat(64),
          bars: [makeBar({ symbol: 'PIOC', open: 180, high: 185, low: 178, close: 184, hash: '5'.repeat(64) })],
        })
      ),
    ]);
    expect([sr1.status, sr2.status].sort()).toEqual([200, 409]);

    // 3. Concurrent FAILED retry race (forced interleaving while retry1 holds STAGING) -> strictly [200, 409]
    const failedRunId = 'run-conc-retry';
    raw
      .prepare(
        `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, status, records_count, fetched_at_utc)
         VALUES (?, 'psx-dps', '2026-10-30', ?, 'FAILED', 1, '2026-10-30T10:30:00.000Z')`
      )
      .run(failedRunId, '3'.repeat(64));

    const retry1 = makePayload({
      runId: failedRunId,
      nonce: 'nonce_retry_c_01',
      payloadSha256: '3'.repeat(64),
      bars: [makeBar({ symbol: 'HBL', open: 130, high: 135, low: 129, close: 134, hash: '3'.repeat(64) })],
    });
    const retry2 = { ...retry1, nonce: 'nonce_retry_c_02' };

    let releaseRetry1!: () => void;
    const retry1Paused = new Promise<void>((resolve) => {
      releaseRetry1 = resolve;
    });
    let signalRetry1InStaging!: () => void;
    const retry1InStaging = new Promise<void>((resolve) => {
      signalRetry1InStaging = resolve;
    });

    const origBatch = db.batch.bind(db);
    let heldOnce = false;
    const interleaveDb = {
      ...db,
      batch: async (stmts: D1PreparedStatement[]) => {
        if (
          !heldOnce &&
          stmts.some((s: any) => String(s?.__internal?.sql || '').includes('INSERT INTO data_publications'))
        ) {
          heldOnce = true;
          signalRetry1InStaging();
          await retry1Paused;
        }
        return origBatch(stmts);
      },
    } as unknown as D1Database;

    const p1 = postIngest(makeEnv(interleaveDb, env.KV), retry1);
    await retry1InStaging;
    const rr2 = await postIngest(env, retry2);
    expect(rr2.status).toBe(409);
    releaseRetry1();
    const rr1 = await p1;
    expect(rr1.status).toBe(200);

    const retryPubs = raw
      .prepare('SELECT COUNT(*) as c FROM data_publications WHERE ingestion_id = ?')
      .get(failedRunId) as { c: number };
    expect(retryPubs.c).toBe(1);
  });

  it('filters manifest/health to ACCEPTED publications only, prefers D1 over stale KV, ignores KV write failure, and sanitizes health errors', async () => {
    const { db, raw } = makeDb();
    const poisonedKv = {
      get: async () =>
        JSON.stringify({
          manifestVersion: '1.0.0',
          latestTradingDate: '2099-01-01',
          source: 'poisoned-kv',
          recordsCount: 999999,
          payloadSha256: '0'.repeat(64),
          fetchedAtUtc: '2099-01-01T00:00:00.000Z',
        }),
      put: async () => {
        throw new Error('KV quota exceeded');
      },
      delete: async () => {},
    } as unknown as KVNamespace;

    const env = makeEnv(db, poisonedKv);

    // Valid ingestion succeeds even though KV.put fails
    const okRes = await postIngest(
      env,
      makePayload({
        runId: 'run-clean-v1',
        nonce: 'nonce_clean_v1_1',
        payloadSha256: 'a'.repeat(64),
        bars: [makeBar({ symbol: 'MCB', open: 220, high: 225, low: 218, close: 222, hash: 'a'.repeat(64) })],
      })
    );
    expect(okRes.status).toBe(200);

    // Insert newer STAGING, FAILED, and QUARANTINED rows into raw_ingestions
    for (const [id, status] of [
      ['run-future-staging', 'STAGING'],
      ['run-future-failed', 'FAILED'],
      ['run-future-quarantined', 'QUARANTINED'],
    ]) {
      raw
        .prepare(
          `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, status, records_count, fetched_at_utc, created_at_utc)
           VALUES (?, 'psx-dps', '2099-12-31', ?, ?, 99, '2099-12-31T00:00:00.000Z', '2099-12-31 00:00:00')`
        )
        .run(id, 'f'.repeat(64), status);
    }

    const manifest = (await (await app.request('/v1/data/manifest', {}, env)).json()) as any;
    expect(manifest.ingestionId).toBe('run-clean-v1');
    expect(manifest.latestTradingDate).toBe('2026-10-30');
    expect(manifest.publishVersion).toBe(1);
    expect(manifest.source).toBe('psx-dps');

    const health = (await (await app.request('/v1/health', {}, env)).json()) as any;
    expect(health.activeDataVersion).toBe('2026-10-30-v1');
    expect(health.lastSuccessfulIngestUtc).toBe('2026-10-30T10:30:00.000Z');

    // Health on broken DB returns 500 without leaking raw SQLite error details
    const emptySchema = makeDb({ skipSchema: true });
    const errRes = await app.request('/v1/health', {}, makeEnv(emptySchema.db));
    expect(errRes.status).toBe(500);
    const errBody = (await errRes.json()) as any;
    expect(errBody.error).toBe('Failed to query database health');
    expect(JSON.stringify(errBody)).not.toContain('no such table');
  });
});
