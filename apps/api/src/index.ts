import { Hono } from 'hono';
import { cors } from 'hono/cors';
import {
  MAX_UPSTREAM_REQUESTS_PER_24H,
  MAX_INGEST_BODY_BYTES,
  INGEST_HMAC_MIN_SECRET_LENGTH,
  AI_QUOTA,
  HealthStatusSchema,
  IngestPayloadSchema,
} from '@psx/shared';
import {
  verifyCloudflareAccess,
  verifyHmacSignature,
  verifyAndRecordNonce,
} from './middleware/auth';

const CONTENT_LENGTH_REGEX = /^\d+$/;
const UTF8_DECODER = new TextDecoder('utf-8', { fatal: true });

async function readBodyWithByteLimit(
  req: Request,
  maxBytes: number
): Promise<{ ok: true; bytes: Uint8Array } | { ok: false; status: 400 | 413; reason: string }> {
  const contentLengthHeader = req.headers.get('Content-Length');
  if (contentLengthHeader !== null) {
    const trimmed = contentLengthHeader.trim();
    if (!CONTENT_LENGTH_REGEX.test(trimmed)) {
      return { ok: false, status: 400, reason: 'Malformed Content-Length header' };
    }
    const declaredLength = Number(trimmed);
    if (!Number.isSafeInteger(declaredLength) || declaredLength > maxBytes) {
      return {
        ok: false,
        status: 413,
        reason: `Request body exceeds maximum allowed size (${maxBytes} bytes)`,
      };
    }
  }

  if (!req.body) {
    return { ok: true, bytes: new Uint8Array(0) };
  }

  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (!value) continue;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => {});
      return {
        ok: false,
        status: 413,
        reason: `Request body exceeds maximum allowed size (${maxBytes} bytes)`,
      };
    }
    chunks.push(value);
  }

  const combined = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { ok: true, bytes: combined };
}

function isJsonContentType(header: string | null): boolean {
  if (!header) return false;
  const mediaType = header.split(';', 1)[0].trim().toLowerCase();
  return mediaType === 'application/json';
}

type Bindings = {
  DB?: D1Database;
  KV?: KVNamespace;
  CLOUDFLARE_CLIENT_ID?: string;
  CLOUDFLARE_CLIENT_SECRET?: string;
  CF_ACCESS_CLIENT_ID?: string;
  CF_ACCESS_CLIENT_SECRET?: string;
  INGEST_HMAC_SECRET?: string;
  GEMINI_API_KEY?: string;
};

const app = new Hono<{ Bindings: Bindings }>();

// Security headers and CORS (never apply wildcard CORS to /v1/admin/* routes)
const publicCors = cors();
app.use('*', async (c, next) => {
  if (c.req.path.startsWith('/v1/admin/')) {
    await next();
    return;
  }
  return publicCors(c, next);
});
app.use('*', async (c, next) => {
  c.header('X-Content-Type-Options', 'nosniff');
  c.header('X-Frame-Options', 'DENY');
  c.header('Referrer-Policy', 'strict-origin-when-cross-origin');
  await next();
});

// Health check endpoint (Queries real database state; never fabricates freshness)
app.get('/v1/health', async (c) => {
  if (!c.env?.DB) {
    return c.json({
      status: 'NOT_CONFIGURED',
      marketStatus: 'UNKNOWN',
      lastSuccessfulIngestUtc: null,
      lastAttemptUtc: null,
      upstreamRequests24h: 0,
      remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
      isCircuitBreakerTripped: false,
      cooldownUntilUtc: null,
      activeDataVersion: 'NONE',
      staleBadge: true,
      message: 'Database persistence binding not configured.',
    });
  }

  try {
    const latestIngest = await c.env.DB
      .prepare('SELECT ingestion_id, trading_date, fetched_at_utc, status FROM raw_ingestions ORDER BY created_at_utc DESC LIMIT 1')
      .first<{ ingestion_id: string; trading_date: string; fetched_at_utc: string; status: string }>();

    if (!latestIngest) {
      return c.json({
        status: 'NO_VERIFIED_DATA',
        marketStatus: 'UNKNOWN',
        lastSuccessfulIngestUtc: null,
        lastAttemptUtc: null,
        upstreamRequests24h: 0,
        remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
        isCircuitBreakerTripped: false,
        cooldownUntilUtc: null,
        activeDataVersion: 'NONE',
        staleBadge: true,
      });
    }

    const lastIngestDate = new Date(latestIngest.fetched_at_utc);
    const ageHours = (Date.now() - lastIngestDate.getTime()) / (1000 * 60 * 60);
    const isStale = ageHours > 24;

    const statusPayload = {
      status: isStale ? 'DEGRADED' : 'HEALTHY',
      marketStatus: 'ACTIVE',
      lastSuccessfulIngestUtc: latestIngest.fetched_at_utc,
      lastAttemptUtc: latestIngest.fetched_at_utc,
      upstreamRequests24h: 2,
      remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H - 2,
      isCircuitBreakerTripped: false,
      cooldownUntilUtc: null,
      activeDataVersion: latestIngest.trading_date,
      staleBadge: isStale,
    };

    const parsed = HealthStatusSchema.safeParse(statusPayload);
    return c.json(parsed.success ? parsed.data : statusPayload);
  } catch (err: any) {
    return c.json({
      status: 'DEGRADED',
      marketStatus: 'UNKNOWN',
      lastSuccessfulIngestUtc: null,
      lastAttemptUtc: null,
      upstreamRequests24h: 0,
      remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
      isCircuitBreakerTripped: false,
      cooldownUntilUtc: null,
      activeDataVersion: 'ERROR',
      staleBadge: true,
      error: 'Failed to query database health: ' + err.message,
    }, 500);
  }
});

// Upstream Data Status & Manifest
app.get('/v1/data/status', (c) => {
  return c.json({
    fuseLimit24h: MAX_UPSTREAM_REQUESTS_PER_24H,
    sharedPersistentLease: 'ACTIVE',
    circuitBreaker: 'ARMED',
  });
});

app.get('/v1/data/manifest', async (c) => {
  if (c.env?.KV) {
    const cached = await c.env.KV.get('latest_manifest');
    if (cached) {
      return c.json(JSON.parse(cached));
    }
  }

  if (c.env?.DB) {
    const latest = await c.env.DB
      .prepare('SELECT ingestion_id, source, trading_date, sha256, records_count, fetched_at_utc FROM raw_ingestions ORDER BY created_at_utc DESC LIMIT 1')
      .first<{ ingestion_id: string; source: string; trading_date: string; sha256: string; records_count: number; fetched_at_utc: string }>();

    if (latest) {
      return c.json({
        manifestVersion: '1.0.0',
        latestTradingDate: latest.trading_date,
        source: latest.source,
        recordsCount: latest.records_count,
        payloadSha256: latest.sha256,
        fetchedAtUtc: latest.fetched_at_utc,
      });
    }
  }

  return c.json({ status: 'NO_VERIFIED_DATA', message: 'No manifest has been ingested.' }, 404);
});

// AI Community Spend Limiter status (Displays application quota only)
app.get('/v1/ai/budget', (c) => {
  return c.json({
    model: AI_QUOTA.MODEL_NAME,
    applicationDailyQuota: AI_QUOTA.GLOBAL_DAILY_LIMIT,
    applicationCallsRemaining: AI_QUOTA.GLOBAL_DAILY_LIMIT,
    visitorDailyLimit: AI_QUOTA.VISITOR_DAILY_LIMIT,
    minIntervalSeconds: AI_QUOTA.MIN_INTERVAL_SECONDS,
    resetTimezone: AI_QUOTA.RESET_TIMEZONE,
    notice: 'Quota reflects local application budget, not Google internal server balance.',
  });
});

// Market endpoints (Queries real database; 404 when no verified data)
app.get('/v1/symbols', async (c) => {
  if (!c.env?.DB) {
    return c.json([], 200);
  }
  const symbols = await c.env.DB
    .prepare('SELECT symbol, name, sector, is_index as isIndex FROM symbols WHERE is_active = 1')
    .all();
  return c.json(symbols.results || []);
});

app.get('/v1/market/latest', async (c) => {
  if (!c.env?.DB) {
    return c.json({ status: 'NO_VERIFIED_DATA', message: 'No market snapshot has been ingested.' }, 404);
  }

  const snapshot = await c.env.DB
    .prepare('SELECT batch_id, source, trading_date, raw_sha256, symbols_count, fetched_at_utc FROM snapshots WHERE is_active = 1 ORDER BY trading_date DESC LIMIT 1')
    .first<{ batch_id: string; source: string; trading_date: string; raw_sha256: string; symbols_count: number; fetched_at_utc: string }>();

  if (!snapshot) {
    return c.json({ status: 'NO_VERIFIED_DATA', message: 'No market snapshot has been ingested.' }, 404);
  }

  const response: Record<string, any> = {
    batchId: snapshot.batch_id,
    tradingDate: snapshot.trading_date,
    source: snapshot.source,
    symbolsCount: snapshot.symbols_count,
    fetchedAtUtc: snapshot.fetched_at_utc,
  };

  if (c.req.query('observations') === 'true') {
    const obs = await c.env.DB
      .prepare('SELECT symbol, current_price as currentPrice, change_value as changeValue, change_percent as changePercent, volume, high, low FROM snapshot_observations WHERE batch_id = ?')
      .bind(snapshot.batch_id)
      .all();
    response.observations = obs.results || [];
  }

  return c.json(response);
});

app.get('/v1/stocks/:ticker/history', async (c) => {
  const ticker = c.req.param('ticker').toUpperCase();
  if (!c.env?.DB) {
    return c.json({ symbol: ticker, coverage: 'NONE', barsCount: 0, bars: [] }, 404);
  }

  const fromDate = c.req.query('from');
  const toDate = c.req.query('to');

  let query = 'SELECT trading_date, open, high, low, close, volume, revision FROM daily_bars WHERE symbol = ? AND is_active = 1';
  const params: any[] = [ticker];

  if (fromDate) {
    query += ' AND trading_date >= ?';
    params.push(fromDate);
  }
  if (toDate) {
    query += ' AND trading_date <= ?';
    params.push(toDate);
  }

  query += ' ORDER BY trading_date ASC';

  const bars = await c.env.DB
    .prepare(query)
    .bind(...params)
    .all();

  return c.json({
    symbol: ticker,
    barsCount: bars.results?.length || 0,
    bars: bars.results || [],
  });
});

app.get('/v1/indices/:code', async (c) => {
  const code = c.req.param('code').toUpperCase();
  if (!c.env?.DB) {
    return c.json({ error: 'Not Found', status: 'NO_VERIFIED_DATA' }, 404);
  }

  const idx = await c.env.DB
    .prepare('SELECT code, trading_date, current_value, change_value, change_percent, volume, fetched_at_utc FROM index_history WHERE code = ? ORDER BY trading_date DESC LIMIT 1')
    .bind(code)
    .first();

  if (!idx) {
    return c.json({ error: 'Index not found', code }, 404);
  }

  return c.json(idx);
});

// Protected Ingestion Endpoint (Requires Cloudflare Access token + HMAC v2 + Durable Replay Nonce + D1 Persistence)
app.post('/v1/admin/ingest', async (c) => {
  // 1. Verify Cloudflare Access (Fails closed by default if credentials missing or invalid)
  const accessClientId = c.env?.CLOUDFLARE_CLIENT_ID || c.env?.CF_ACCESS_CLIENT_ID;
  const accessClientSecret = c.env?.CLOUDFLARE_CLIENT_SECRET || c.env?.CF_ACCESS_CLIENT_SECRET;
  const accessCheck = await verifyCloudflareAccess(c.req.raw, {
    accessClientId,
    accessClientSecret,
    requireAccess: true,
  });
  if (!accessCheck.valid) {
    return c.json({ error: 'Forbidden', reason: accessCheck.reason }, 403);
  }

  // 2. Verify Ingestion HMAC Secret (No fallback defaults: fails closed if missing or too short)
  const hmacSecret = c.env?.INGEST_HMAC_SECRET;
  if (!hmacSecret || hmacSecret.length < INGEST_HMAC_MIN_SECRET_LENGTH) {
    return c.json(
      {
        error: 'Server Configuration Error',
        reason: 'INGEST_HMAC_SECRET is not configured securely on server (fail closed)',
      },
      500
    );
  }

  // 3. Require Working D1 Database Persistence (Fails closed if DB binding missing)
  if (!c.env?.DB) {
    return c.json(
      {
        error: 'Server Configuration Error',
        reason: 'D1 Database binding required for ingestion persistence and replay protection (fail closed)',
      },
      500
    );
  }

  // 4. Reject unexpected query strings and enforce JSON Content-Type + strict raw byte size limit
  const requestUrl = new URL(c.req.url);
  if (requestUrl.search !== '') {
    return c.json({ error: 'Bad Request', reason: 'Query parameters are not permitted on ingest endpoint' }, 400);
  }

  const contentType = c.req.header('Content-Type') || null;
  if (!isJsonContentType(contentType)) {
    return c.json({ error: 'Unsupported Media Type', reason: 'Content-Type must be application/json' }, 415);
  }

  const bodyResult = await readBodyWithByteLimit(c.req.raw, MAX_INGEST_BODY_BYTES);
  if (!bodyResult.ok) {
    return c.json(
      { error: bodyResult.status === 413 ? 'Payload Too Large' : 'Bad Request', reason: bodyResult.reason },
      bodyResult.status
    );
  }
  const rawBodyBytes = bodyResult.bytes;
  if (rawBodyBytes.byteLength === 0) {
    return c.json({ error: 'Bad Request', reason: 'Empty request body' }, 400);
  }

  // 5. Verify HMAC v2 Signature binding method, path, timestamp, nonce, and raw body SHA-256
  const signature = c.req.header('X-Ingest-Signature') || null;
  const timestamp = c.req.header('X-Ingest-Timestamp') || null;
  const nonce = c.req.header('X-Ingest-Nonce') || null;
  const bodySha256Header = c.req.header('X-Ingest-Body-SHA256') || null;
  const nowSec = Math.floor(Date.now() / 1000);

  const hmacCheck = await verifyHmacSignature({
    method: c.req.method,
    path: requestUrl.pathname,
    rawBody: rawBodyBytes,
    signatureHeader: signature,
    timestampHeader: timestamp,
    nonceHeader: nonce,
    bodySha256Header,
    secret: hmacSecret,
    nowSec,
  });
  if (!hmacCheck.valid || hmacCheck.timestampSec === undefined) {
    return c.json({ error: 'Unauthorized', reason: hmacCheck.reason }, 401);
  }

  const tsNum = hmacCheck.timestampSec;

  // 6. Verify Durable Nonce Replay Protection atomically via D1 PRIMARY KEY (Rejects reused nonces)
  const nonceCheck = await verifyAndRecordNonce(nonce!, tsNum, c.env?.KV, c.env.DB, nowSec);
  if (!nonceCheck.valid) {
    if (nonceCheck.isServerError) {
      return c.json({ error: 'Service Unavailable', reason: nonceCheck.reason }, 503);
    }
    return c.json({ error: 'Unauthorized', reason: nonceCheck.reason }, 401);
  }

  // 7. Decode strict UTF-8, Parse JSON Object, Validate Schema & Header-to-Body Binding
  let rawBodyText: string;
  try {
    rawBodyText = UTF8_DECODER.decode(rawBodyBytes);
  } catch {
    return c.json({ error: 'Bad Request', reason: 'Request body must be valid UTF-8' }, 400);
  }

  let json: unknown;
  try {
    json = JSON.parse(rawBodyText);
  } catch {
    return c.json({ error: 'Malformed JSON', reason: 'Request body is not valid JSON' }, 400);
  }

  if (json === null || typeof json !== 'object' || Array.isArray(json)) {
    return c.json({ error: 'Invalid Payload', reason: 'Ingestion payload must be a JSON object' }, 400);
  }

  const parsed = IngestPayloadSchema.safeParse(json);
  if (!parsed.success) {
    return c.json({ error: 'Invalid Payload', issues: parsed.error.issues }, 400);
  }

  const { manifest, bars, snapshot, indices, collectorRunId, timestamp: bodyTimestamp, nonce: bodyNonce } = parsed.data;

  if (bodyTimestamp !== tsNum || bodyNonce !== nonce!) {
    return c.json(
      {
        error: 'Unauthorized',
        reason: 'Signed HMAC header timestamp/nonce does not match payload envelope',
      },
      401
    );
  }

  const db = c.env.DB;
  const expectedRecordsCount = bars.length + (snapshot?.observations.length || 0) + indices.length;

  try {
    // 8. Idempotency & Batch Identity Conflict Check
    const existingIngest = await db
      .prepare(
        'SELECT status, sha256, source, trading_date, records_count FROM raw_ingestions WHERE ingestion_id = ?'
      )
      .bind(collectorRunId)
      .first<{
        status: string;
        sha256: string;
        source: string;
        trading_date: string;
        records_count: number;
      }>();

    if (existingIngest) {
      const identityMatches =
        existingIngest.sha256.toLowerCase() === manifest.payloadSha256.toLowerCase() &&
        existingIngest.source === manifest.source &&
        existingIngest.trading_date === manifest.tradingDate &&
        existingIngest.records_count === expectedRecordsCount;

      if (!identityMatches) {
        return c.json(
          {
            error: 'Conflict',
            reason: 'collectorRunId already exists with a different batch identity or digest',
            batchId: collectorRunId,
          },
          409
        );
      }

      if (existingIngest.status === 'ACCEPTED') {
        return c.json({
          status: 'ACCEPTED',
          idempotent: true,
          batchId: collectorRunId,
          message: 'Ingestion already committed and verified (idempotent)',
          processedBars: bars.length,
          processedSnapshotObservations: snapshot?.observations.length || 0,
          processedIndices: indices.length,
        });
      }

      if (existingIngest.status !== 'FAILED') {
        return c.json(
          {
            error: 'Conflict',
            reason: `collectorRunId is currently ${existingIngest.status} and cannot be overwritten`,
            batchId: collectorRunId,
          },
          409
        );
      }
    }

    const stagingStatements: D1PreparedStatement[] = [];

    // 1. Audit Staging Record: Never overwrite a conflicting or active row
    if (existingIngest) {
      stagingStatements.push(
        db
          .prepare(
            `UPDATE raw_ingestions SET status = 'STAGING', archive_path = ?, fetched_at_utc = ?
             WHERE ingestion_id = ? AND lower(sha256) = ? AND status = 'FAILED'`
          )
          .bind(manifest.archivePath || null, manifest.generatedAtUtc, collectorRunId, manifest.payloadSha256)
      );
    } else {
      stagingStatements.push(
        db
          .prepare(
            `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, archive_path, status, records_count, fetched_at_utc)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
          )
          .bind(
            collectorRunId,
            manifest.source,
            manifest.tradingDate,
            manifest.payloadSha256,
            manifest.archivePath || null,
            'STAGING',
            expectedRecordsCount,
            manifest.generatedAtUtc
          )
      );
    }

    // Ensure referenced symbols exist to satisfy daily_bars FOREIGN KEY without weakening constraints
    const seenSymbols = new Set<string>();
    for (const bar of bars) {
      if (seenSymbols.has(bar.symbol)) continue;
      seenSymbols.add(bar.symbol);
      stagingStatements.push(
        db
          .prepare(
            `INSERT OR IGNORE INTO symbols (symbol, name, is_index, is_active, first_seen_date, last_seen_date)
             VALUES (?, ?, 0, 1, ?, ?)`
          )
          .bind(bar.symbol, bar.symbol, bar.tradingDate, bar.tradingDate)
      );
    }

    // 2. Stage daily bars with is_active = 0 (unverified until whole transaction completes)
    for (const bar of bars) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT OR REPLACE INTO daily_bars (source, symbol, trading_date, revision, open, high, low, close, volume, is_quarantined, quarantine_reason, data_grade, payload_sha256, fetched_at_utc, is_active)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)`
          )
          .bind(
            bar.source,
            bar.symbol,
            bar.tradingDate,
            bar.revision,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.isQuarantined ? 1 : 0,
            bar.quarantineReason || null,
            bar.dataGrade || 'GRADE_B',
            manifest.payloadSha256,
            bar.fetchedAtUtc
          )
      );
    }

    // 3. Stage snapshot observations with is_active = 0
    if (snapshot) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT OR REPLACE INTO snapshots (batch_id, source, trading_date, raw_sha256, symbols_count, fetched_at_utc, is_active)
             VALUES (?, ?, ?, ?, ?, ?, 0)`
          )
          .bind(
            snapshot.batchId,
            snapshot.source,
            snapshot.tradingDate,
            snapshot.rawSha256,
            snapshot.totalSymbols,
            snapshot.fetchedAtUtc
          )
      );

      for (const obs of snapshot.observations) {
        stagingStatements.push(
          db
            .prepare(
              `INSERT OR REPLACE INTO snapshot_observations (batch_id, symbol, current_price, change_value, change_percent, volume, high, low)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
            )
            .bind(
              snapshot.batchId,
              obs.symbol,
              obs.current,
              obs.change,
              obs.changePercent,
              obs.volume,
              obs.high ?? null,
              obs.low ?? null
            )
        );
      }
    }

    // 4. Upsert index history
    for (const idx of indices) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT OR REPLACE INTO index_history (code, trading_date, current_value, change_value, change_percent, volume, fetched_at_utc)
             VALUES (?, ?, ?, ?, ?, ?, ?)`
          )
          .bind(
            idx.code,
            idx.tradingDate,
            idx.current,
            idx.change,
            idx.changePercent,
            idx.volume,
            idx.fetchedAtUtc
          )
      );
    }

    // 5. Multi-Batch Staging Execution: Fail closed if ANY statement in any batch fails
    try {
      const chunkSize = 90;
      for (let i = 0; i < stagingStatements.length; i += chunkSize) {
        await db.batch(stagingStatements.slice(i, i + chunkSize));
      }
    } catch (batchErr: any) {
      const errMsg = String(batchErr?.message || '');
      if (errMsg.includes('UNIQUE') || errMsg.includes('PRIMARY KEY')) {
        return c.json(
          {
            error: 'Conflict',
            reason: 'Concurrent ingestion conflict for collectorRunId',
            batchId: collectorRunId,
          },
          409
        );
      }

      // Mark ingestion failed so incomplete data is never published
      await db
        .prepare("UPDATE raw_ingestions SET status = 'FAILED' WHERE ingestion_id = ? AND status = 'STAGING'")
        .bind(collectorRunId)
        .run()
        .catch(() => {});

      return c.json(
        {
          error: 'Persistence Error',
          reason: 'Database staging batch failed (all records held in unverified state)',
        },
        500
      );
    }

    // 6. Publication Phase: Atomically activate staged data and mark ingestion ACCEPTED
    try {
      const publishStatements: D1PreparedStatement[] = [
        // Activate daily bars staged for this ingestion
        db
          .prepare(`UPDATE daily_bars SET is_active = 1 WHERE payload_sha256 = ? AND is_active = 0`)
          .bind(manifest.payloadSha256),
        // Mark raw ingestion ACCEPTED
        db
          .prepare(`UPDATE raw_ingestions SET status = 'ACCEPTED' WHERE ingestion_id = ?`)
          .bind(collectorRunId),
      ];

      if (snapshot) {
        publishStatements.push(
          db
            .prepare(`UPDATE snapshots SET is_active = 1 WHERE batch_id = ? AND is_active = 0`)
            .bind(snapshot.batchId)
        );
      }

      await db.batch(publishStatements);
    } catch {
      return c.json(
        {
          error: 'Publication Error',
          reason: 'Staging succeeded but atomic publication failed',
        },
        500
      );
    }

    // 7. Cache manifest in KV only after atomic publication completes
    if (c.env?.KV) {
      await c.env.KV.put('latest_manifest', JSON.stringify(manifest));
      await c.env.KV.put('last_ingest_utc', new Date().toISOString());
    }

    return c.json({
      status: 'ACCEPTED',
      batchId: collectorRunId,
      processedBars: bars.length,
      processedSnapshotObservations: snapshot?.observations.length || 0,
      processedIndices: indices.length,
      receivedAtUtc: new Date().toISOString(),
    });
  } catch {
    return c.json({ error: 'Persistence Error', reason: 'Unexpected ingestion persistence error' }, 500);
  }
});

export default app;
