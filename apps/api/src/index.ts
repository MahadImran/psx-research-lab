import { Hono } from 'hono';
import {
  MAX_UPSTREAM_REQUESTS_PER_24H,
  MAX_INGEST_BODY_BYTES,
  MAX_INGEST_SNAPSHOT_OBSERVATIONS,
  INGEST_HMAC_MIN_SECRET_LENGTH,
  AI_QUOTA,
  HealthStatusSchema,
  IngestPayloadSchema,
  type IngestPayload,
  isValidCalendarDate,
} from '@psx/shared';
import {
  isAccessEnforcementRequired,
  parseAllowedOrigins,
  resolveCallerIdentity,
  verifyAllowedHost,
  verifyHmacSignature,
  verifyAndRecordNonce,
  type AccessEnv,
  type CallerRole,
  type IdentityResult,
} from './middleware/auth';
import {
  MAX_COORD_BODY_BYTES,
  acquireLeaseD1,
  executeCutoverActionD1,
  readCoordSnapshot,
  recordCooldownD1,
  releaseLeaseD1,
  renewLeaseD1,
  reserveRequestD1,
  updateHashesAndCyclesD1,
} from './coordination';

import {
  noCollectorActivity,
  parseCollectorReceipt,
  publicationAgeSeconds,
  readCollectorActivity,
  recordCollectorReceipt,
} from './health/collector';

const CONTENT_LENGTH_REGEX = /^\d+$/;
const TICKER_REGEX = /^[A-Z0-9._-]{1,20}$/;
const POSITIVE_INT_REGEX = /^[1-9]\d{0,9}$/;
const MAX_SYMBOLS_LIMIT = 1000;
const DEFAULT_SYMBOLS_LIMIT = 500;
const MAX_HISTORY_LIMIT = 2000;
const DEFAULT_HISTORY_LIMIT = 500;
const MAX_INDICES_LIMIT = 200;
const UTF8_DECODER = new TextDecoder('utf-8', { fatal: true });
const LOOKUP_CHUNK_SIZE = 80;
const STAGING_CHUNK_SIZE = 90;
const ROLLING_WINDOW_MS = 24 * 60 * 60 * 1000;
const KARACHI_OFFSET_MS = 5 * 60 * 60 * 1000;
const HISTORY_BATCH_PREFIX = 'history-v1-';
const HISTORY_BATCH_ID = /^history-v1-[0-9a-f]{64}$/;
const MAX_HISTORY_PUBLICATION_BARS = 1000; // The collector accepts at most 1000 rows per settlement.

function validHistoryPublication({ collectorRunId, manifest, bars, snapshot, indices }: IngestPayload): boolean {
  const nowMs = Date.now();
  const todayKarachi = new Date(nowMs + KARACHI_OFFSET_MS).toISOString().slice(0, 10);
  const capturedMs = Date.parse(manifest.generatedAtUtc);
  if (
    !HISTORY_BATCH_ID.test(collectorRunId) || manifest.cycleId !== collectorRunId ||
    manifest.source !== 'psx-dps' || manifest.tradingDate >= todayKarachi ||
    !Number.isFinite(capturedMs) || capturedMs > nowMs ||
    new Date(capturedMs + KARACHI_OFFSET_MS).toISOString().slice(0, 10) < manifest.tradingDate ||
    snapshot || indices.length !== 0 || bars.length === 0 || bars.length > MAX_HISTORY_PUBLICATION_BARS
  ) {
    return false;
  }

  const archivePath = manifest.archivePath;
  if (!archivePath || manifest.verifiedArchiveFiles?.length !== 1 || manifest.verifiedArchiveFiles[0] !== archivePath) {
    return false;
  }
  const archiveRoot = `raw/${manifest.tradingDate.replaceAll('-', '/')}/psx-dps_`;
  const metadata = manifest.fileMetadata?.[archivePath];
  const legacyPath = `${archiveRoot}history_date_${manifest.tradingDate}_${metadata?.raw_sha256}.raw.gz`;
  const currentPath = `${archiveRoot}historical_date_${metadata?.raw_sha256}.raw.gz`;
  if (
    !metadata?.raw_sha256 || !metadata.compressed_sha256 ||
    manifest.fileHashes?.[archivePath] !== metadata.compressed_sha256 ||
    (archivePath !== currentPath && archivePath !== legacyPath)
  ) {
    return false;
  }

  return new Set(bars.map((bar) => bar.symbol)).size === bars.length && bars.every((bar) =>
    bar.source === manifest.source && bar.tradingDate === manifest.tradingDate &&
    bar.fetchedAtUtc === manifest.generatedAtUtc && TICKER_REGEX.test(bar.symbol) &&
    Number.isSafeInteger(bar.volume) && /^[0-9a-f]{64}$/.test(bar.hash) &&
    !bar.isQuarantined && (bar.dataGrade === 'GRADE_A' || bar.dataGrade === 'GRADE_B')
  );
}

function parseBoundedLimit(raw: string | undefined, fallback: number, max: number): number | null {
  if (raw === undefined || raw === '') return fallback;
  const trimmed = raw.trim();
  if (!POSITIVE_INT_REGEX.test(trimmed)) return null;
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < 1) return null;
  return Math.min(parsed, max);
}

function computeKarachiMarketStatus(nowMs: number = Date.now()): 'OPEN' | 'CLOSED' | 'PRE_OPEN' | 'BREAK' {
  // Asia/Karachi is UTC+5 year-round (no DST)
  const pkt = new Date(nowMs + KARACHI_OFFSET_MS);
  const day = pkt.getUTCDay(); // 0=Sun, 5=Fri, 6=Sat
  if (day === 0 || day === 6) return 'CLOSED';
  const minutes = pkt.getUTCHours() * 60 + pkt.getUTCMinutes();
  if (minutes < 9 * 60 + 15) return 'PRE_OPEN';
  if (day === 5) {
    if (minutes < 12 * 60) return 'OPEN';
    if (minutes < 14 * 60 + 30) return 'BREAK';
    if (minutes < 16 * 60 + 30) return 'OPEN';
    return 'CLOSED';
  }
  return minutes < 15 * 60 + 30 ? 'OPEN' : 'CLOSED';
}

interface HealthCoordMetrics {
  available: boolean;
  authorityMode: string;
  dailyLimit: number;
  requestsUsed24h: number;
  remainingRequests24h: number;
  isCircuitBreakerTripped: boolean;
  cooldownUntilUtc: string | null;
  isCooldownActive: boolean;
  leaseHeld: boolean;
  leaseEpoch: number;
}

async function readHealthCoordMetrics(db: D1Database, nowMs: number = Date.now()): Promise<HealthCoordMetrics> {
  const defaults: HealthCoordMetrics = {
    available: false,
    authorityMode: 'UNKNOWN',
    dailyLimit: MAX_UPSTREAM_REQUESTS_PER_24H,
    requestsUsed24h: 0,
    remainingRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
    isCircuitBreakerTripped: false,
    cooldownUntilUtc: null,
    isCooldownActive: false,
    leaseHeld: false,
    leaseEpoch: 0,
  };
  try {
    const state = await db
      .prepare(
        `SELECT authority_mode, daily_limit, lease_owner, lease_epoch, lease_expires_at_ms,
                cooldown_until_utc, cooldown_until_ms, circuit_breaker_tripped
         FROM coordination_state WHERE id = 1`
      )
      .first<{
        authority_mode: string;
        daily_limit: number;
        lease_owner: string | null;
        lease_epoch: number;
        lease_expires_at_ms: number | null;
        cooldown_until_utc: string | null;
        cooldown_until_ms: number | null;
        circuit_breaker_tripped: number;
      }>();
    if (!state) return defaults;

    const cutoffMs = nowMs - ROLLING_WINDOW_MS;
    const countRow = await db
      .prepare('SELECT COUNT(*) as cnt FROM upstream_request_history WHERE requested_at_ms >= ?')
      .bind(cutoffMs)
      .first<{ cnt: number }>();

    const dailyLimit = Math.max(1, Math.min(Number(state.daily_limit) || MAX_UPSTREAM_REQUESTS_PER_24H, MAX_UPSTREAM_REQUESTS_PER_24H));
    const used = Math.max(0, Number(countRow?.cnt) || 0);
    const isCooldownActive = state.cooldown_until_ms !== null && state.cooldown_until_ms > nowMs;
    const leaseHeld = Boolean(
      state.lease_owner &&
      state.lease_expires_at_ms !== null &&
      state.lease_expires_at_ms > nowMs
    );

    return {
      available: true,
      authorityMode: state.authority_mode,
      dailyLimit,
      requestsUsed24h: used,
      remainingRequests24h: Math.max(0, dailyLimit - used),
      isCircuitBreakerTripped: state.circuit_breaker_tripped === 1,
      cooldownUntilUtc: isCooldownActive ? state.cooldown_until_utc : null,
      isCooldownActive,
      leaseHeld,
      leaseEpoch: Number(state.lease_epoch) || 0,
    };
  } catch {
    return defaults;
  }
}

function buildManifestResponse(latest: AcceptedPublicationRow) {
  let manifestVersion = '1.0.0';
  let verifiedArchiveFiles: string[] | undefined;
  let fileHashes: Record<string, string> | undefined;
  let fileMetadata: Record<string, Record<string, string | null>> | undefined;
  let archivePath: string | null = null;
  if (latest.manifest_json) {
    try {
      const parsed = JSON.parse(latest.manifest_json) as Record<string, unknown>;
      if (typeof parsed.manifestVersion === 'string') {
        manifestVersion = parsed.manifestVersion;
      }
      if (typeof parsed.archivePath === 'string' || parsed.archivePath === null) {
        archivePath = (parsed.archivePath as string | null) ?? null;
      }
      if (Array.isArray(parsed.verifiedArchiveFiles)) {
        verifiedArchiveFiles = parsed.verifiedArchiveFiles.filter((v): v is string => typeof v === 'string');
      }
      if (parsed.fileHashes && typeof parsed.fileHashes === 'object' && !Array.isArray(parsed.fileHashes)) {
        fileHashes = parsed.fileHashes as Record<string, string>;
      }
      if (parsed.fileMetadata && typeof parsed.fileMetadata === 'object' && !Array.isArray(parsed.fileMetadata)) {
        fileMetadata = parsed.fileMetadata as Record<string, Record<string, string | null>>;
      }
    } catch {
      // Ignore malformed legacy manifest_json and serve authoritative columns
    }
  }
  return {
    authority: 'd1',
    manifestVersion,
    publishVersion: latest.publish_version,
    activeDataVersion: formatActiveDataVersion(latest),
    ingestionId: latest.ingestion_id,
    latestTradingDate: latest.trading_date,
    source: latest.source,
    recordsCount: latest.records_count,
    payloadSha256: latest.payload_sha256,
    contentSha256: latest.content_sha256,
    archivePath,
    ...(verifiedArchiveFiles ? { verifiedArchiveFiles } : {}),
    ...(fileHashes ? { fileHashes } : {}),
    ...(fileMetadata ? { fileMetadata } : {}),
    fetchedAtUtc: latest.fetched_at_utc,
    publishedAtUtc: latest.published_at_utc,
  };
}

function chunkArray<T>(items: T[], size: number): T[][] {
  const chunks: T[][] = [];
  for (let i = 0; i < items.length; i += size) {
    chunks.push(items.slice(i, i + size));
  }
  return chunks;
}

function stableStringify(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableStringify(item)).join(',')}]`;
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj)
    .filter((k) => obj[k] !== undefined)
    .sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${stableStringify(obj[k])}`).join(',')}}`;
}

async function sha256Hex(input: string): Promise<string> {
  const bytes = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

function compareCodeUnits(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

async function computeCanonicalBatchDigest(payload: {
  manifest: Record<string, unknown>;
  bars: Array<Record<string, unknown>>;
  snapshot: Record<string, unknown> | null | undefined;
  indices: Array<Record<string, unknown>>;
}): Promise<string> {
  const sortedBars = [...payload.bars].sort((a, b) => {
    const ka = `${a.source}\0${a.symbol}\0${a.tradingDate}\0${String(a.revision).padStart(10, '0')}`;
    const kb = `${b.source}\0${b.symbol}\0${b.tradingDate}\0${String(b.revision).padStart(10, '0')}`;
    return compareCodeUnits(ka, kb);
  });
  const sortedIndices = [...payload.indices].sort((a, b) => {
    const ka = `${a.code}\0${a.tradingDate}\0${String(a.revision ?? 0).padStart(10, '0')}`;
    const kb = `${b.code}\0${b.tradingDate}\0${String(b.revision ?? 0).padStart(10, '0')}`;
    return compareCodeUnits(ka, kb);
  });
  const normalizedSnapshot = payload.snapshot
    ? {
        ...payload.snapshot,
        observations: [
          ...((payload.snapshot.observations as Array<Record<string, unknown>>) || []),
        ].sort((a, b) => compareCodeUnits(String(a.symbol), String(b.symbol))),
      }
    : null;

  return sha256Hex(
    stableStringify({
      manifest: payload.manifest,
      bars: sortedBars,
      snapshot: normalizedSnapshot,
      indices: sortedIndices,
    })
  );
}

interface AcceptedPublicationRow {
  publish_version: number;
  ingestion_id: string;
  manifest_json: string;
  payload_sha256: string;
  content_sha256: string | null;
  trading_date: string;
  source: string;
  records_count: number;
  fetched_at_utc: string;
  published_at_utc: string;
}

interface ExistingAcceptedIngestionRow {
  ingestion_id: string;
  source: string;
  trading_date: string;
  sha256: string;
  content_sha256: string | null;
  records_count: number;
  fetched_at_utc: string;
  accepted_at_utc: string | null;
  publish_version: number | null;
}

async function getLatestLivePublication(db: D1Database): Promise<AcceptedPublicationRow | null> {
  const pub = await db
    .prepare(
      `SELECT publish_version, ingestion_id, manifest_json, payload_sha256, content_sha256,
              trading_date, source, records_count, fetched_at_utc, published_at_utc
       FROM data_publications
       WHERE ingestion_id NOT GLOB ?
       ORDER BY publish_version DESC
       LIMIT 1`
    )
    .bind(`${HISTORY_BATCH_PREFIX}*`)
    .first<AcceptedPublicationRow>();

  if (pub) return pub;

  // Fallback for legacy pre-publication ACCEPTED rows only
  const legacy = await db
    .prepare(
      `SELECT ingestion_id, source, trading_date, sha256, content_sha256, records_count,
              fetched_at_utc, accepted_at_utc, publish_version
       FROM raw_ingestions
       WHERE status = 'ACCEPTED' AND ingestion_id NOT GLOB ?
       ORDER BY COALESCE(publish_version, 0) DESC, COALESCE(accepted_at_utc, created_at_utc) DESC, rowid DESC
       LIMIT 1`
    )
    .bind(`${HISTORY_BATCH_PREFIX}*`)
    .first<ExistingAcceptedIngestionRow>();

  if (!legacy) return null;

  return {
    publish_version: legacy.publish_version ?? 0,
    ingestion_id: legacy.ingestion_id,
    manifest_json: '',
    payload_sha256: legacy.sha256,
    content_sha256: legacy.content_sha256,
    trading_date: legacy.trading_date,
    source: legacy.source,
    records_count: legacy.records_count,
    fetched_at_utc: legacy.fetched_at_utc,
    published_at_utc: legacy.accepted_at_utc ?? legacy.fetched_at_utc,
  };
}

function formatActiveDataVersion(pub: AcceptedPublicationRow): string {
  return pub.publish_version > 0 ? `${pub.trading_date}-v${pub.publish_version}` : pub.trading_date;
}

async function markIngestionFailed(db: D1Database, ingestionId: string): Promise<void> {
  await db
    .prepare("UPDATE raw_ingestions SET status = 'FAILED' WHERE ingestion_id = ? AND status = 'STAGING'")
    .bind(ingestionId)
    .run()
    .catch(() => {});
}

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

type Bindings = AccessEnv & {
  DB?: D1Database;
  KV?: KVNamespace;
  GEMINI_API_KEY?: string;
};

type Variables = {
  identity?: IdentityResult;
};

function allowedRolesForPath(pathname: string): readonly CallerRole[] {
  if (pathname === '/v1/admin/ingest' || pathname.startsWith('/v1/admin/coord/')) {
    return ['service'];
  }
  if (pathname.startsWith('/v1/admin/')) {
    return ['admin'];
  }
  if (
    pathname === '/v1/health' ||
    pathname === '/v1/data/status' ||
    pathname === '/v1/data/manifest'
  ) {
    return ['browser', 'admin', 'service'];
  }
  return ['browser', 'admin'];
}

const app = new Hono<{ Bindings: Bindings; Variables: Variables }>();

// Hardened security headers on every response (no caching of private data, strict CSP & HSTS)
app.use('*', async (c, next) => {
  c.header('X-Content-Type-Options', 'nosniff');
  c.header('X-Frame-Options', 'DENY');
  c.header('Referrer-Policy', 'strict-origin-when-cross-origin');
  c.header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
  c.header('Cache-Control', 'no-store');
  c.header('Strict-Transport-Security', 'max-age=31536000; includeSubDomains');
  c.header('Permissions-Policy', 'geolocation=(), camera=(), microphone=()');
  await next();
});

// Strict origin-allowlisted CORS (never wildcard; never enabled on /v1/admin/*)
app.use('*', async (c, next) => {
  const origin = c.req.header('Origin');
  if (c.req.path.startsWith('/v1/admin/')) {
    if (c.req.method === 'OPTIONS') {
      return c.json({ error: 'Forbidden', reason: 'CORS preflight is not permitted on admin routes' }, 403);
    }
    await next();
    return;
  }

  if (origin) {
    const allowedOrigins = parseAllowedOrigins(c.env?.ALLOWED_ORIGINS);
    if (!allowedOrigins.includes(origin)) {
      if (c.req.method === 'OPTIONS') {
        return c.json({ error: 'Forbidden', reason: 'Origin is not permitted by CORS policy' }, 403);
      }
      await next();
      return;
    }
    c.header('Access-Control-Allow-Origin', origin);
    c.header('Vary', 'Origin');
    c.header('Access-Control-Allow-Credentials', 'true');
    c.header('Access-Control-Allow-Methods', 'GET, OPTIONS');
    c.header(
      'Access-Control-Allow-Headers',
      'Content-Type, Cf-Access-Jwt-Assertion'
    );
    if (c.req.method === 'OPTIONS') {
      return c.body(null, 204);
    }
  } else if (c.req.method === 'OPTIONS') {
    return c.json({ error: 'Forbidden', reason: 'CORS preflight requires an allowed Origin' }, 403);
  }

  await next();
});

// Fail-closed host allowlist & Cloudflare Access identity enforcement across ALL routes
app.use('*', async (c, next) => {
  const env = c.env ?? {};
  const hostCheck = verifyAllowedHost(c.req.raw, env);
  if (!hostCheck.valid) {
    return c.json({ error: 'Forbidden', reason: hostCheck.reason }, 403);
  }

  if (!isAccessEnforcementRequired(c.req.raw, env)) {
    await next();
    return;
  }

  const roles = allowedRolesForPath(c.req.path);
  const identity = await resolveCallerIdentity(c.req.raw, env, roles);
  if (!identity.valid) {
    return c.json({ error: 'Forbidden', reason: identity.reason }, 403);
  }
  c.set('identity', identity);
  await next();
});

// Admin-only identity verification endpoint (M3-03: distinguishes admin JWT from browser JWT and service token)
app.get('/v1/admin/identity', async (c) => {
  const existingIdentity = c.get('identity');
  const identity =
    existingIdentity?.valid && existingIdentity.role === 'admin'
      ? existingIdentity
      : await resolveCallerIdentity(c.req.raw, c.env ?? {}, ['admin']);
  if (!identity.valid || identity.role !== 'admin') {
    return c.json({ error: 'Forbidden', reason: identity.reason || 'Admin identity required' }, 403);
  }
  return c.json({
    authenticated: true,
    role: identity.role,
    authMethod: identity.authMethod,
  });
});

// Health check endpoint (Queries real database state; never fabricates freshness)
app.get('/v1/health', async (c) => {
  const unavailable = {
    ...noCollectorActivity,
    marketStatus: 'UNKNOWN',
    lastSuccessfulIngestUtc: null,
    lastDataChangeUtc: null,
    lastPublishUtc: null,
    source: null,
    sourceTradingDate: null,
    staleAgeSeconds: null,
    coordinationAvailable: false,
    upstreamRequests24h: 0,
    remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
    isCircuitBreakerTripped: false,
    cooldownUntilUtc: null,
    staleBadge: true,
  };

  if (!c.env?.DB) {
    return c.json({
      ...unavailable,
      status: 'NOT_CONFIGURED',
      activeDataVersion: 'NONE',
      message: 'Database persistence binding not configured.',
    });
  }

  try {
    const nowMs = Date.now();
    const [latestAccepted, coord, activity] = await Promise.all([
      getLatestLivePublication(c.env.DB),
      readHealthCoordMetrics(c.env.DB, nowMs),
      readCollectorActivity(c.env.DB, nowMs),
    ]);
    const staleAgeSeconds = publicationAgeSeconds(latestAccepted?.fetched_at_utc, nowMs);
    const staleBadge = staleAgeSeconds === null || staleAgeSeconds >= 24 * 60 * 60;
    const operationalGap = activity.watchdogStatus === 'OVERDUE' || activity.watchdogStatus === 'COLLECTION_GAP';
    const status = !latestAccepted ? 'NO_VERIFIED_DATA' :
      staleBadge || !coord.available || coord.isCircuitBreakerTripped || coord.isCooldownActive || operationalGap
        ? 'DEGRADED' : 'HEALTHY';

    const statusPayload = {
      status,
      marketStatus: computeKarachiMarketStatus(nowMs),
      lastSuccessfulIngestUtc: latestAccepted?.fetched_at_utc ?? null,
      lastAttemptUtc: activity.lastAttemptUtc,
      upstreamRequests24h: coord.requestsUsed24h,
      remainingUpstreamRequests24h: coord.remainingRequests24h,
      isCircuitBreakerTripped: coord.isCircuitBreakerTripped,
      cooldownUntilUtc: coord.cooldownUntilUtc,
      activeDataVersion: latestAccepted ? formatActiveDataVersion(latestAccepted) : 'NONE',
      staleBadge,
    };
    const parsed = HealthStatusSchema.safeParse(statusPayload);
    return c.json({
      ...(parsed.success ? parsed.data : statusPayload),
      ...activity,
      // These refer only to accepted live publications, never history backfill.
      lastDataChangeUtc: latestAccepted?.fetched_at_utc ?? null,
      lastPublishUtc: latestAccepted?.published_at_utc ?? null,
      source: latestAccepted?.source ?? null,
      sourceTradingDate: latestAccepted?.trading_date ?? null,
      staleAgeSeconds,
      coordinationAvailable: coord.available,
    });
  } catch {
    return c.json({
      ...unavailable,
      status: 'DEGRADED',
      activeDataVersion: 'ERROR',
      error: 'Failed to query database health',
    }, 500);
  }
});

// Upstream Data Status & Manifest
app.get('/v1/data/status', async (c) => {
  if (!c.env?.DB) {
    return c.json({
      authorityMode: 'NOT_CONFIGURED',
      fuseLimit24h: MAX_UPSTREAM_REQUESTS_PER_24H,
      upstreamRequests24h: 0,
      remainingUpstreamRequests24h: MAX_UPSTREAM_REQUESTS_PER_24H,
      sharedPersistentLease: 'UNAVAILABLE',
      leaseEpoch: 0,
      circuitBreaker: 'UNKNOWN',
      cooldownUntilUtc: null,
      activeDataVersion: 'NONE',
      publishVersion: null,
      lastIngestUtc: null,
    });
  }
  const nowMs = Date.now();
  const [coord, latest] = await Promise.all([
    readHealthCoordMetrics(c.env.DB, nowMs),
    getLatestLivePublication(c.env.DB),
  ]);
  const circuitBreaker = coord.isCircuitBreakerTripped
    ? 'TRIPPED'
    : coord.isCooldownActive
      ? 'COOLDOWN'
      : 'ARMED';
  return c.json({
    authorityMode: coord.authorityMode,
    fuseLimit24h: coord.dailyLimit,
    upstreamRequests24h: coord.requestsUsed24h,
    remainingUpstreamRequests24h: coord.remainingRequests24h,
    sharedPersistentLease: coord.available ? (coord.leaseHeld ? 'HELD' : 'IDLE') : 'UNAVAILABLE',
    leaseEpoch: coord.leaseEpoch,
    circuitBreaker,
    cooldownUntilUtc: coord.cooldownUntilUtc,
    activeDataVersion: latest ? formatActiveDataVersion(latest) : 'NONE',
    publishVersion: latest ? latest.publish_version : null,
    lastIngestUtc: latest ? latest.fetched_at_utc : null,
  });
});

app.get('/v1/data/manifest', async (c) => {
  const versionParam = c.req.query('version');
  let requestedVersion: number | null = null;
  if (versionParam !== undefined && versionParam !== '') {
    if (!POSITIVE_INT_REGEX.test(versionParam.trim())) {
      return c.json({ error: 'Bad Request', reason: 'version must be a positive integer' }, 400);
    }
    requestedVersion = Number(versionParam.trim());
    if (!Number.isSafeInteger(requestedVersion) || requestedVersion < 1) {
      return c.json({ error: 'Bad Request', reason: 'version must be a positive integer' }, 400);
    }
  }

  // D1 is authoritative for accepted publication state (KV is non-authoritative cache only)
  if (c.env?.DB) {
    const publication =
      requestedVersion !== null
        ? await c.env.DB
            .prepare(
              `SELECT publish_version, ingestion_id, manifest_json, payload_sha256, content_sha256,
                      trading_date, source, records_count, fetched_at_utc, published_at_utc
               FROM data_publications
               WHERE publish_version = ?`
            )
            .bind(requestedVersion)
            .first<AcceptedPublicationRow>()
        : await getLatestLivePublication(c.env.DB);
    if (publication) {
      return c.json(buildManifestResponse(publication));
    }
    return c.json({ status: 'NO_VERIFIED_DATA', message: 'No manifest has been ingested.' }, 404);
  }

  if (c.env?.KV) {
    const kvKey = requestedVersion !== null ? `manifest:v${requestedVersion}` : 'latest_manifest';
    const cached = await c.env.KV.get(kvKey);
    if (cached) {
      try {
        return c.json({ authority: 'kv_cache', ...JSON.parse(cached) });
      } catch {
        return c.json({ status: 'NO_VERIFIED_DATA', message: 'Cached manifest is invalid.' }, 404);
      }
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

// Market endpoints (Queries real database; bounded reads; 404 when no verified data)
app.get('/v1/symbols', async (c) => {
  const limit = parseBoundedLimit(c.req.query('limit'), DEFAULT_SYMBOLS_LIMIT, MAX_SYMBOLS_LIMIT);
  if (limit === null) {
    return c.json({ error: 'Bad Request', reason: `limit must be a positive integer <= ${MAX_SYMBOLS_LIMIT}` }, 400);
  }
  const isIndexParam = c.req.query('isIndex');
  let isIndexFilter: number | null = null;
  if (isIndexParam === 'true') isIndexFilter = 1;
  else if (isIndexParam === 'false') isIndexFilter = 0;
  else if (isIndexParam !== undefined && isIndexParam !== '') {
    return c.json({ error: 'Bad Request', reason: 'isIndex must be true or false' }, 400);
  }

  if (!c.env?.DB) {
    return c.json([], 200);
  }
  const query =
    isIndexFilter === null
      ? 'SELECT symbol, name, sector, is_index as isIndex FROM symbols WHERE is_active = 1 ORDER BY symbol ASC LIMIT ?'
      : 'SELECT symbol, name, sector, is_index as isIndex FROM symbols WHERE is_active = 1 AND is_index = ? ORDER BY symbol ASC LIMIT ?';
  const stmt =
    isIndexFilter === null
      ? c.env.DB.prepare(query).bind(limit)
      : c.env.DB.prepare(query).bind(isIndexFilter, limit);
  const symbols = await stmt.all();
  return c.json(symbols.results || []);
});

app.get('/v1/market/latest', async (c) => {
  if (!c.env?.DB) {
    return c.json({ status: 'NO_VERIFIED_DATA', message: 'No market snapshot has been ingested.' }, 404);
  }

  const snapshot = await c.env.DB
    .prepare(
      'SELECT batch_id, source, trading_date, raw_sha256, symbols_count, ingestion_id, fetched_at_utc FROM snapshots WHERE is_active = 1 ORDER BY trading_date DESC, fetched_at_utc DESC, rowid DESC LIMIT 1'
    )
    .first<{
      batch_id: string;
      source: string;
      trading_date: string;
      raw_sha256: string;
      symbols_count: number;
      ingestion_id: string | null;
      fetched_at_utc: string;
    }>();

  if (!snapshot) {
    return c.json({ status: 'NO_VERIFIED_DATA', message: 'No market snapshot has been ingested.' }, 404);
  }

  const response: Record<string, any> = {
    batchId: snapshot.batch_id,
    ingestionId: snapshot.ingestion_id,
    tradingDate: snapshot.trading_date,
    source: snapshot.source,
    rawSha256: snapshot.raw_sha256,
    symbolsCount: snapshot.symbols_count,
    fetchedAtUtc: snapshot.fetched_at_utc,
  };

  if (c.req.query('observations') === 'true') {
    const obsLimit = parseBoundedLimit(
      c.req.query('limit'),
      MAX_INGEST_SNAPSHOT_OBSERVATIONS,
      MAX_INGEST_SNAPSHOT_OBSERVATIONS
    );
    if (obsLimit === null) {
      return c.json(
        { error: 'Bad Request', reason: `limit must be a positive integer <= ${MAX_INGEST_SNAPSHOT_OBSERVATIONS}` },
        400
      );
    }
    const obs = await c.env.DB
      .prepare(
        'SELECT symbol, current_price as currentPrice, change_value as changeValue, change_percent as changePercent, volume, high, low FROM snapshot_observations WHERE batch_id = ? ORDER BY symbol ASC LIMIT ?'
      )
      .bind(snapshot.batch_id, obsLimit)
      .all();
    response.observations = obs.results || [];
  }

  return c.json(response);
});

app.get('/v1/stocks/:ticker/history', async (c) => {
  const ticker = c.req.param('ticker').trim().toUpperCase();
  if (!TICKER_REGEX.test(ticker)) {
    return c.json({ error: 'Bad Request', reason: 'Invalid ticker symbol format' }, 400);
  }
  const fromDate = c.req.query('from');
  const toDate = c.req.query('to');
  if (fromDate && !isValidCalendarDate(fromDate)) {
    return c.json({ error: 'Bad Request', reason: 'from must be a valid YYYY-MM-DD date' }, 400);
  }
  if (toDate && !isValidCalendarDate(toDate)) {
    return c.json({ error: 'Bad Request', reason: 'to must be a valid YYYY-MM-DD date' }, 400);
  }
  if (fromDate && toDate && fromDate > toDate) {
    return c.json({ error: 'Bad Request', reason: 'from date must be <= to date' }, 400);
  }
  const limit = parseBoundedLimit(c.req.query('limit'), DEFAULT_HISTORY_LIMIT, MAX_HISTORY_LIMIT);
  if (limit === null) {
    return c.json({ error: 'Bad Request', reason: `limit must be a positive integer <= ${MAX_HISTORY_LIMIT}` }, 400);
  }

  if (!c.env?.DB) {
    return c.json({ symbol: ticker, coverage: 'NONE', barsCount: 0, bars: [] }, 404);
  }

  let query =
    'SELECT trading_date, open, high, low, close, volume, revision, data_grade, row_hash FROM daily_bars WHERE symbol = ? AND is_active = 1';
  const params: any[] = [ticker];

  if (fromDate) {
    query += ' AND trading_date >= ?';
    params.push(fromDate);
  }
  if (toDate) {
    query += ' AND trading_date <= ?';
    params.push(toDate);
  }

  query += ' ORDER BY trading_date ASC, revision DESC LIMIT ?';
  params.push(limit);

  const bars = await c.env.DB
    .prepare(query)
    .bind(...params)
    .all();

  return c.json({
    symbol: ticker,
    limit,
    barsCount: bars.results?.length || 0,
    bars: bars.results || [],
  });
});

app.get('/v1/indices', async (c) => {
  const limit = parseBoundedLimit(c.req.query('limit'), MAX_INDICES_LIMIT, MAX_INDICES_LIMIT);
  if (limit === null) {
    return c.json({ error: 'Bad Request', reason: `limit must be a positive integer <= ${MAX_INDICES_LIMIT}` }, 400);
  }
  if (!c.env?.DB) {
    return c.json({ indicesCount: 0, indices: [] }, 200);
  }
  const rows = await c.env.DB
    .prepare(
      `SELECT code, trading_date, revision, current_value, change_value, change_percent, volume, payload_sha256, fetched_at_utc
       FROM index_history i
       WHERE is_active = 1
         AND NOT EXISTS (
           SELECT 1 FROM index_history newer
           WHERE newer.code = i.code
             AND newer.is_active = 1
             AND (newer.trading_date > i.trading_date OR (newer.trading_date = i.trading_date AND newer.revision > i.revision))
         )
       ORDER BY code ASC
       LIMIT ?`
    )
    .bind(limit)
    .all();
  const indices = rows.results || [];
  return c.json({
    indicesCount: indices.length,
    indices,
  });
});

app.get('/v1/indices/:code', async (c) => {
  const code = c.req.param('code').trim().toUpperCase();
  if (!TICKER_REGEX.test(code)) {
    return c.json({ error: 'Bad Request', reason: 'Invalid index code format' }, 400);
  }
  if (!c.env?.DB) {
    return c.json({ error: 'Not Found', status: 'NO_VERIFIED_DATA' }, 404);
  }

  const idx = await c.env.DB
    .prepare(
      'SELECT code, trading_date, revision, current_value, change_value, change_percent, volume, payload_sha256, ingestion_id, fetched_at_utc FROM index_history WHERE code = ? AND is_active = 1 ORDER BY trading_date DESC, revision DESC LIMIT 1'
    )
    .bind(code)
    .first();

  if (!idx) {
    return c.json({ error: 'Index not found', code }, 404);
  }

  return c.json(idx);
});

// Protected Ingestion Endpoint (Requires Cloudflare Access service identity + HMAC v2 + Durable Replay Nonce + D1 Persistence)
app.post('/v1/admin/ingest', async (c) => {
  // 1. Verify Cloudflare Access service identity (reuse middleware result; fail closed if absent/invalid)
  const existingIdentity = c.get('identity');
  const accessCheck =
    existingIdentity?.valid && existingIdentity.role === 'service'
      ? existingIdentity
      : await resolveCallerIdentity(c.req.raw, c.env ?? {}, ['service']);
  if (!accessCheck.valid || accessCheck.role !== 'service') {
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

  const isHistoryPublication = collectorRunId.startsWith(HISTORY_BATCH_PREFIX);
  if (isHistoryPublication && !validHistoryPublication(parsed.data)) {
    return c.json({ error: 'Invalid Payload', reason: 'Expected a bounded official settlement for one completed date' }, 400);
  }

  const db = c.env.DB;
  const expectedRecordsCount = bars.length + (snapshot?.observations.length || 0) + indices.length;
  const manifestJson = JSON.stringify(manifest);
  const contentSha256 = await computeCanonicalBatchDigest({
    manifest: manifest as unknown as Record<string, unknown>,
    bars: bars as unknown as Array<Record<string, unknown>>,
    snapshot: (snapshot ?? null) as unknown as Record<string, unknown> | null,
    indices: indices as unknown as Array<Record<string, unknown>>,
  });

  let ownsStagingClaim = false;

  try {
    // 8. Idempotency & Batch Identity Conflict Check
    const existingIngest = await db
      .prepare(
        'SELECT status, sha256, content_sha256, source, trading_date, records_count, publish_version FROM raw_ingestions WHERE ingestion_id = ?'
      )
      .bind(collectorRunId)
      .first<{
        status: string;
        sha256: string;
        content_sha256: string | null;
        source: string;
        trading_date: string;
        records_count: number;
        publish_version: number | null;
      }>();

    if (existingIngest) {
      const contentMatches =
        existingIngest.content_sha256 === null ||
        existingIngest.content_sha256.toLowerCase() === contentSha256;
      const identityMatches =
        existingIngest.sha256.toLowerCase() === manifest.payloadSha256.toLowerCase() &&
        existingIngest.source === manifest.source &&
        existingIngest.trading_date === manifest.tradingDate &&
        existingIngest.records_count === expectedRecordsCount &&
        contentMatches;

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
          publishVersion: existingIngest.publish_version,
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

    // 9. Atomically claim STAGING ownership of collectorRunId before touching any data table
    if (existingIngest) {
      const claimRes = await db
        .prepare(
          `UPDATE raw_ingestions
           SET status = 'STAGING',
               archive_path = ?,
               fetched_at_utc = ?,
               content_sha256 = ?,
               manifest_json = ?
           WHERE ingestion_id = ?
             AND lower(sha256) = ?
             AND source = ?
             AND trading_date = ?
             AND records_count = ?
             AND status = 'FAILED'
             AND (content_sha256 IS NULL OR lower(content_sha256) = ?)`
        )
        .bind(
          manifest.archivePath || null,
          manifest.generatedAtUtc,
          contentSha256,
          manifestJson,
          collectorRunId,
          manifest.payloadSha256,
          manifest.source,
          manifest.tradingDate,
          expectedRecordsCount,
          contentSha256
        )
        .run();

      if ((claimRes.meta?.changes ?? 0) !== 1) {
        return c.json(
          {
            error: 'Conflict',
            reason: 'Concurrent retry conflict for collectorRunId',
            batchId: collectorRunId,
          },
          409
        );
      }
      ownsStagingClaim = true;

      // Clear ONLY this failed run's own inactive staging rows in FK-safe order before re-staging
      await db.batch([
        db
          .prepare(
            `DELETE FROM snapshot_observations
             WHERE batch_id IN (SELECT batch_id FROM snapshots WHERE ingestion_id = ? AND is_active = 0)`
          )
          .bind(collectorRunId),
        db
          .prepare(`DELETE FROM snapshots WHERE ingestion_id = ? AND is_active = 0`)
          .bind(collectorRunId),
        db
          .prepare(`DELETE FROM daily_bars WHERE ingestion_id = ? AND is_active = 0`)
          .bind(collectorRunId),
        db
          .prepare(`DELETE FROM index_history WHERE ingestion_id = ? AND is_active = 0`)
          .bind(collectorRunId),
      ]);
    } else {
      try {
        await db
          .prepare(
            `INSERT INTO raw_ingestions (ingestion_id, source, trading_date, sha256, content_sha256, archive_path, status, records_count, manifest_json, fetched_at_utc)
             VALUES (?, ?, ?, ?, ?, ?, 'STAGING', ?, ?, ?)`
          )
          .bind(
            collectorRunId,
            manifest.source,
            manifest.tradingDate,
            manifest.payloadSha256,
            contentSha256,
            manifest.archivePath || null,
            expectedRecordsCount,
            manifestJson,
            manifest.generatedAtUtc
          )
          .run();
        ownsStagingClaim = true;
      } catch (insertErr: any) {
        const errMsg = String(insertErr?.message || '');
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
        throw insertErr;
      }
    }

    // 10. Detect row-level conflicts against existing immutable rows (NO destructive INSERT OR REPLACE)
    // Daily bars: group lookups by (source, tradingDate) in chunks of LOOKUP_CHUNK_SIZE
    const barsToInsert: typeof bars = [];
    if (bars.length > 0) {
      type ExistingBarRow = {
        source: string;
        symbol: string;
        trading_date: string;
        revision: number;
        open: number;
        high: number | null;
        low: number | null;
        close: number;
        volume: number;
        is_quarantined: number;
        quarantine_reason: string | null;
        data_grade: string;
        row_hash: string | null;
        is_active: number;
      };
      const existingBarMap = new Map<string, ExistingBarRow>();
      const barGroups = new Map<string, { source: string; tradingDate: string; symbols: Set<string> }>();
      for (const bar of bars) {
        const gKey = `${bar.source}\0${bar.tradingDate}`;
        let group = barGroups.get(gKey);
        if (!group) {
          group = { source: bar.source, tradingDate: bar.tradingDate, symbols: new Set() };
          barGroups.set(gKey, group);
        }
        group.symbols.add(bar.symbol);
      }
      for (const group of barGroups.values()) {
        for (const symChunk of chunkArray(Array.from(group.symbols), LOOKUP_CHUNK_SIZE)) {
          const placeholders = symChunk.map(() => '?').join(',');
          const res = await db
            .prepare(
              `SELECT source, symbol, trading_date, revision, open, high, low, close, volume,
                      is_quarantined, quarantine_reason, data_grade, row_hash, is_active
               FROM daily_bars
               WHERE source = ? AND trading_date = ? AND symbol IN (${placeholders})`
            )
            .bind(group.source, group.tradingDate, ...symChunk)
            .all<ExistingBarRow>();
          for (const row of res.results || []) {
            if (isHistoryPublication && row.is_active === 1) {
              await markIngestionFailed(db, collectorRunId);
              return c.json({ error: 'Conflict', reason: 'History publication overlaps accepted daily bars' }, 409);
            }
            existingBarMap.set(`${row.source}\0${row.symbol}\0${row.trading_date}\0${row.revision}`, row);
          }
        }
      }

      for (const bar of bars) {
        const key = `${bar.source}\0${bar.symbol}\0${bar.tradingDate}\0${bar.revision}`;
        const existing = existingBarMap.get(key);
        if (!existing) {
          barsToInsert.push(bar);
          continue;
        }
        const identicalActive =
          existing.is_active === 1 &&
          existing.open === bar.open &&
          (existing.high ?? null) === (bar.high ?? null) &&
          (existing.low ?? null) === (bar.low ?? null) &&
          existing.close === bar.close &&
          existing.volume === bar.volume &&
          existing.is_quarantined === (bar.isQuarantined ? 1 : 0) &&
          (existing.quarantine_reason ?? null) === (bar.quarantineReason ?? null) &&
          existing.data_grade === (bar.dataGrade || 'GRADE_B') &&
          existing.row_hash !== null &&
          existing.row_hash.toLowerCase() === bar.hash.toLowerCase();

        if (!identicalActive) {
          await markIngestionFailed(db, collectorRunId);
          return c.json(
            {
              error: 'Conflict',
              reason: `Conflicting or non-active daily bar already exists for (${bar.source}, ${bar.symbol}, ${bar.tradingDate}, rev ${bar.revision})`,
              batchId: collectorRunId,
            },
            409
          );
        }
      }
    }

    // Indices: group lookups by tradingDate in chunks of LOOKUP_CHUNK_SIZE
    const indicesToInsert: typeof indices = [];
    if (indices.length > 0) {
      type ExistingIndexRow = {
        code: string;
        trading_date: string;
        revision: number;
        current_value: number;
        change_value: number;
        change_percent: number;
        volume: number;
        is_active: number;
      };
      const existingIndexMap = new Map<string, ExistingIndexRow>();
      const idxGroups = new Map<string, Set<string>>();
      for (const idx of indices) {
        let codes = idxGroups.get(idx.tradingDate);
        if (!codes) {
          codes = new Set();
          idxGroups.set(idx.tradingDate, codes);
        }
        codes.add(idx.code);
      }
      for (const [tradingDate, codes] of idxGroups.entries()) {
        for (const codeChunk of chunkArray(Array.from(codes), LOOKUP_CHUNK_SIZE)) {
          const placeholders = codeChunk.map(() => '?').join(',');
          const res = await db
            .prepare(
              `SELECT code, trading_date, revision, current_value, change_value, change_percent, volume, is_active
               FROM index_history
               WHERE trading_date = ? AND code IN (${placeholders})`
            )
            .bind(tradingDate, ...codeChunk)
            .all<ExistingIndexRow>();
          for (const row of res.results || []) {
            existingIndexMap.set(`${row.code}\0${row.trading_date}\0${row.revision}`, row);
          }
        }
      }

      for (const idx of indices) {
        const rev = idx.revision ?? 0;
        const key = `${idx.code}\0${idx.tradingDate}\0${rev}`;
        const existing = existingIndexMap.get(key);
        if (!existing) {
          indicesToInsert.push(idx);
          continue;
        }
        const identicalActive =
          existing.is_active === 1 &&
          existing.current_value === idx.current &&
          existing.change_value === idx.change &&
          existing.change_percent === idx.changePercent &&
          existing.volume === idx.volume;

        if (!identicalActive) {
          await markIngestionFailed(db, collectorRunId);
          return c.json(
            {
              error: 'Conflict',
              reason: `Conflicting or non-active index row already exists for (${idx.code}, ${idx.tradingDate}, rev ${rev})`,
              batchId: collectorRunId,
            },
            409
          );
        }
      }
    }

    // Snapshot: check existing batch_id before staging
    let insertSnapshot = false;
    if (snapshot) {
      const existingSnap = await db
        .prepare(
          `SELECT batch_id, source, trading_date, raw_sha256, symbols_count, is_active
           FROM snapshots WHERE batch_id = ?`
        )
        .bind(snapshot.batchId)
        .first<{
          batch_id: string;
          source: string;
          trading_date: string;
          raw_sha256: string;
          symbols_count: number;
          is_active: number;
        }>();

      if (!existingSnap) {
        insertSnapshot = true;
      } else {
        let identicalSnap =
          existingSnap.is_active === 1 &&
          existingSnap.source === snapshot.source &&
          existingSnap.trading_date === snapshot.tradingDate &&
          existingSnap.raw_sha256.toLowerCase() === snapshot.rawSha256.toLowerCase() &&
          existingSnap.symbols_count === snapshot.totalSymbols;

        if (identicalSnap) {
          const existingObs = await db
            .prepare(
              `SELECT symbol, current_price, change_value, change_percent, volume, high, low
               FROM snapshot_observations WHERE batch_id = ? ORDER BY symbol ASC`
            )
            .bind(snapshot.batchId)
            .all<{
              symbol: string;
              current_price: number;
              change_value: number;
              change_percent: number;
              volume: number;
              high: number | null;
              low: number | null;
            }>();
          const obsRows = existingObs.results || [];
          const existingObsBySymbol = new Map(obsRows.map((row) => [row.symbol, row]));
          if (obsRows.length !== snapshot.observations.length) {
            identicalSnap = false;
          } else {
            for (const inc of snapshot.observations) {
              const r = existingObsBySymbol.get(inc.symbol);
              if (
                !r ||
                r.current_price !== inc.current ||
                r.change_value !== inc.change ||
                r.change_percent !== inc.changePercent ||
                r.volume !== inc.volume ||
                (r.high ?? null) !== (inc.high ?? null) ||
                (r.low ?? null) !== (inc.low ?? null)
              ) {
                identicalSnap = false;
                break;
              }
            }
          }
        }

        if (!identicalSnap) {
          await markIngestionFailed(db, collectorRunId);
          return c.json(
            {
              error: 'Conflict',
              reason: `Conflicting or non-active snapshot already exists for batchId ${snapshot.batchId}`,
              batchId: collectorRunId,
            },
            409
          );
        }
      }
    }

    // 11. Build Staging Statements (strictly INSERT, never INSERT OR REPLACE; everything is_active = 0)
    const stagingStatements: D1PreparedStatement[] = [];

    // Ensure referenced symbols exist with is_active = 0 so failed runs never leak symbols
    const seenSymbols = new Set<string>();
    for (const bar of barsToInsert) {
      if (seenSymbols.has(bar.symbol)) continue;
      seenSymbols.add(bar.symbol);
      stagingStatements.push(
        db
          .prepare(
            `INSERT OR IGNORE INTO symbols (symbol, name, is_index, is_active, first_seen_date, last_seen_date)
             VALUES (?, ?, 0, 0, ?, ?)`
          )
          .bind(bar.symbol, bar.symbol, bar.tradingDate, bar.tradingDate)
      );
    }

    // Stage daily bars with is_active = 0 and owning ingestion_id + row_hash
    for (const bar of barsToInsert) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT INTO daily_bars (source, symbol, trading_date, revision, open, high, low, close, volume, is_quarantined, quarantine_reason, data_grade, row_hash, payload_sha256, ingestion_id, fetched_at_utc, is_active)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)`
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
            bar.hash,
            manifest.payloadSha256,
            collectorRunId,
            bar.fetchedAtUtc
          )
      );
    }

    // Stage snapshot and observations with is_active = 0 and owning ingestion_id
    if (snapshot && insertSnapshot) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT INTO snapshots (batch_id, source, trading_date, raw_sha256, symbols_count, ingestion_id, fetched_at_utc, is_active)
             VALUES (?, ?, ?, ?, ?, ?, ?, 0)`
          )
          .bind(
            snapshot.batchId,
            snapshot.source,
            snapshot.tradingDate,
            snapshot.rawSha256,
            snapshot.totalSymbols,
            collectorRunId,
            snapshot.fetchedAtUtc
          )
      );

      for (const obs of snapshot.observations) {
        stagingStatements.push(
          db
            .prepare(
              `INSERT INTO snapshot_observations (batch_id, symbol, current_price, change_value, change_percent, volume, high, low)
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

    // Stage index history with is_active = 0 and owning ingestion_id + revision
    for (const idx of indicesToInsert) {
      stagingStatements.push(
        db
          .prepare(
            `INSERT INTO index_history (code, trading_date, revision, current_value, change_value, change_percent, volume, payload_sha256, ingestion_id, fetched_at_utc, is_active)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)`
          )
          .bind(
            idx.code,
            idx.tradingDate,
            idx.revision ?? 0,
            idx.current,
            idx.change,
            idx.changePercent,
            idx.volume,
            manifest.payloadSha256,
            collectorRunId,
            idx.fetchedAtUtc
          )
      );
    }

    // 12. Multi-Batch Staging Execution: Fail closed if ANY statement in any batch fails
    if (stagingStatements.length > 0) {
      try {
        for (const chunk of chunkArray(stagingStatements, STAGING_CHUNK_SIZE)) {
          await db.batch(chunk);
        }
      } catch (batchErr: any) {
        await markIngestionFailed(db, collectorRunId);
        const errMsg = String(batchErr?.message || '');
        if (errMsg.includes('UNIQUE') || errMsg.includes('PRIMARY KEY')) {
          return c.json(
            {
              error: 'Conflict',
              reason: 'Concurrent row conflict during staging; existing records preserved',
              batchId: collectorRunId,
            },
            409
          );
        }

        return c.json(
          {
            error: 'Persistence Error',
            reason: 'Database staging batch failed (all records held in unverified state)',
          },
          500
        );
      }
    }

    // 13. Atomic Publication Phase: single db.batch guarded by NOT NULL subquery on data_publications
    const publishedAtUtc = new Date().toISOString();
    const expectedNewBars = barsToInsert.length;
    const expectedNewSnapshots = snapshot && insertSnapshot ? 1 : 0;
    const expectedNewSnapshotObs = snapshot && insertSnapshot ? snapshot.observations.length : 0;
    const expectedNewIndices = indicesToInsert.length;

    const publishStatements: D1PreparedStatement[] = [
      // Guarded publication insert: rolls back ENTIRE batch if status != STAGING, digest mismatches, or staged counts differ
      db
        .prepare(
          `INSERT INTO data_publications (
             ingestion_id, manifest_json, payload_sha256, content_sha256,
             trading_date, source, records_count, fetched_at_utc, published_at_utc
           ) VALUES (
             (SELECT r.ingestion_id
              FROM raw_ingestions r
              WHERE r.ingestion_id = ?
                AND r.status = 'STAGING'
                AND lower(r.sha256) = ?
                AND lower(COALESCE(r.content_sha256, '')) = ?
                AND (SELECT COUNT(*) FROM daily_bars b WHERE b.ingestion_id = r.ingestion_id AND b.is_active = 0) = ?
                AND (? = 0 OR NOT EXISTS (
                  SELECT 1 FROM daily_bars staged
                  JOIN daily_bars active
                    ON active.source = staged.source AND active.symbol = staged.symbol
                    AND active.trading_date = staged.trading_date AND active.is_active = 1
                  WHERE staged.ingestion_id = r.ingestion_id AND staged.is_active = 0
                ))
                AND (SELECT COUNT(*) FROM snapshots s WHERE s.ingestion_id = r.ingestion_id AND s.is_active = 0) = ?
                AND (SELECT COUNT(*) FROM snapshot_observations o INNER JOIN snapshots s ON s.batch_id = o.batch_id WHERE s.ingestion_id = r.ingestion_id AND s.is_active = 0) = ?
                AND (SELECT COUNT(*) FROM index_history i WHERE i.ingestion_id = r.ingestion_id AND i.is_active = 0) = ?),
             ?, ?, ?, ?, ?, ?, ?, ?
           )`
        )
        .bind(
          collectorRunId,
          manifest.payloadSha256,
          contentSha256,
          expectedNewBars,
          isHistoryPublication ? 1 : 0,
          expectedNewSnapshots,
          expectedNewSnapshotObs,
          expectedNewIndices,
          manifestJson,
          manifest.payloadSha256,
          contentSha256,
          manifest.tradingDate,
          manifest.source,
          expectedRecordsCount,
          manifest.generatedAtUtc,
          publishedAtUtc
        ),
      // Activate newly staged symbols referenced by THIS ingestion's staged bars
      db
        .prepare(
          `UPDATE symbols
           SET is_active = 1
           WHERE is_active = 0
             AND symbol IN (SELECT DISTINCT symbol FROM daily_bars WHERE ingestion_id = ? AND is_active = 0)`
        )
        .bind(collectorRunId),
    ];

    // Gap-only history has no existing revisions or index rows to supersede.
    if (!isHistoryPublication) {
      publishStatements.push(
        // Supersede lower active daily_bars revisions ONLY when this ingestion publishes a strictly higher revision
        db
          .prepare(
            `UPDATE daily_bars
             SET is_active = 0
             WHERE is_active = 1
               AND daily_bars.ingestion_id IS NOT ?
               AND EXISTS (
                 SELECT 1 FROM daily_bars staged
                 WHERE staged.ingestion_id = ?
                   AND staged.is_active = 0
                   AND staged.source = daily_bars.source
                   AND staged.symbol = daily_bars.symbol
                   AND staged.trading_date = daily_bars.trading_date
                   AND staged.revision > daily_bars.revision
               )`
          )
          .bind(collectorRunId, collectorRunId)
      );
    }
    publishStatements.push(
      // Activate ONLY this ingestion's staged daily_bars where no higher active/staged revision supersedes them
      db
        .prepare(
          `UPDATE daily_bars
           SET is_active = 1
           WHERE ingestion_id = ?
             AND is_active = 0
             AND NOT EXISTS (
               SELECT 1 FROM daily_bars newer
               WHERE newer.source = daily_bars.source
                 AND newer.symbol = daily_bars.symbol
                 AND newer.trading_date = daily_bars.trading_date
                 AND (newer.is_active = 1 OR newer.ingestion_id = daily_bars.ingestion_id)
                 AND newer.revision > daily_bars.revision
             )`
        )
        .bind(collectorRunId)
    );
    if (!isHistoryPublication) {
      publishStatements.push(
        // Supersede lower active index_history revisions ONLY when this ingestion publishes a strictly higher revision
        db
          .prepare(
            `UPDATE index_history
             SET is_active = 0
             WHERE is_active = 1
               AND index_history.ingestion_id IS NOT ?
               AND EXISTS (
                 SELECT 1 FROM index_history staged
                 WHERE staged.ingestion_id = ?
                   AND staged.is_active = 0
                   AND staged.code = index_history.code
                   AND staged.trading_date = index_history.trading_date
                   AND staged.revision > index_history.revision
               )`
          )
          .bind(collectorRunId, collectorRunId),
        // Activate ONLY this ingestion's staged index_history where no higher active/staged revision supersedes them
        db
          .prepare(
            `UPDATE index_history
             SET is_active = 1
             WHERE ingestion_id = ?
               AND is_active = 0
               AND NOT EXISTS (
                 SELECT 1 FROM index_history newer
                 WHERE newer.code = index_history.code
                   AND newer.trading_date = index_history.trading_date
                   AND (newer.is_active = 1 OR newer.ingestion_id = index_history.ingestion_id)
                   AND newer.revision > index_history.revision
               )`
          )
          .bind(collectorRunId)
      );
    }

    if (snapshot && insertSnapshot) {
      publishStatements.push(
        db
          .prepare(`UPDATE snapshots SET is_active = 1 WHERE ingestion_id = ? AND batch_id = ? AND is_active = 0`)
          .bind(collectorRunId, snapshot.batchId)
      );
    }

    publishStatements.push(
      db
        .prepare(
          `UPDATE raw_ingestions
           SET status = 'ACCEPTED',
               accepted_at_utc = ?,
               publish_version = (SELECT publish_version FROM data_publications WHERE ingestion_id = ?)
           WHERE ingestion_id = ? AND status = 'STAGING'`
        )
        .bind(publishedAtUtc, collectorRunId, collectorRunId)
    );

    try {
      await db.batch(publishStatements);
    } catch {
      await markIngestionFailed(db, collectorRunId);
      return c.json(
        {
          error: 'Publication Error',
          reason: 'Staging succeeded but atomic publication failed; previous active state preserved',
        },
        500
      );
    }

    const pubRow = await db
      .prepare('SELECT publish_version FROM data_publications WHERE ingestion_id = ?')
      .bind(collectorRunId)
      .first<{ publish_version: number }>();
    const publishVersion = pubRow?.publish_version ?? null;

    // 14. Best-effort KV cache update AFTER D1 commit (never fails an accepted ingestion)
    if (c.env?.KV) {
      try {
        const cachedPayload = JSON.stringify({
          ...manifest,
          publishVersion,
          ingestionId: collectorRunId,
          contentSha256,
          publishedAtUtc,
        });
        if (!isHistoryPublication) {
          await c.env.KV.put('latest_manifest', cachedPayload);
        }
        if (publishVersion !== null) {
          await c.env.KV.put(`manifest:v${publishVersion}`, cachedPayload);
        }
        if (!isHistoryPublication) {
          await c.env.KV.put('last_ingest_utc', publishedAtUtc);
        }
      } catch {
        // Non-fatal: D1 is the authoritative source of truth
      }
    }

    return c.json({
      status: 'ACCEPTED',
      batchId: collectorRunId,
      publishVersion,
      processedBars: bars.length,
      processedSnapshotObservations: snapshot?.observations.length || 0,
      processedIndices: indices.length,
      receivedAtUtc: publishedAtUtc,
    });
  } catch {
    if (ownsStagingClaim) {
      await markIngestionFailed(db, collectorRunId);
    }
    return c.json({ error: 'Persistence Error', reason: 'Unexpected ingestion persistence error' }, 500);
  }
});

// Shared D1 Single-Authority Coordination Routes (M3-02)
// Protected by the exact same Access + HMAC v2 + durable replay nonce auth stack as /v1/admin/ingest.
async function authenticateAdminCoordRequest(
  c: any
): Promise<
  | { ok: true; db: D1Database; body: Record<string, unknown> }
  | { ok: false; response: Response }
> {
  const existingIdentity: IdentityResult | undefined = c.get('identity');
  const accessCheck =
    existingIdentity?.valid && existingIdentity.role === 'service'
      ? existingIdentity
      : await resolveCallerIdentity(c.req.raw, c.env ?? {}, ['service']);
  if (!accessCheck.valid || accessCheck.role !== 'service') {
    return { ok: false, response: c.json({ error: 'Forbidden', reason: accessCheck.reason }, 403) };
  }

  const hmacSecret = c.env?.INGEST_HMAC_SECRET;
  if (!hmacSecret || hmacSecret.length < INGEST_HMAC_MIN_SECRET_LENGTH) {
    return {
      ok: false,
      response: c.json(
        { error: 'Server Configuration Error', reason: 'INGEST_HMAC_SECRET is not configured securely on server (fail closed)' },
        500
      ),
    };
  }

  if (!c.env?.DB) {
    return {
      ok: false,
      response: c.json(
        { error: 'Server Configuration Error', reason: 'D1 Database binding required for coordination (fail closed)' },
        500
      ),
    };
  }

  const requestUrl = new URL(c.req.url);
  if (requestUrl.search !== '') {
    return {
      ok: false,
      response: c.json({ error: 'Bad Request', reason: 'Query parameters are not permitted on coordination endpoints' }, 400),
    };
  }

  if (!isJsonContentType(c.req.header('Content-Type') || null)) {
    return {
      ok: false,
      response: c.json({ error: 'Unsupported Media Type', reason: 'Content-Type must be application/json' }, 415),
    };
  }

  const bodyResult = await readBodyWithByteLimit(c.req.raw, MAX_COORD_BODY_BYTES);
  if (!bodyResult.ok) {
    return {
      ok: false,
      response: c.json(
        { error: bodyResult.status === 413 ? 'Payload Too Large' : 'Bad Request', reason: bodyResult.reason },
        bodyResult.status
      ),
    };
  }
  if (bodyResult.bytes.byteLength === 0) {
    return { ok: false, response: c.json({ error: 'Bad Request', reason: 'Empty request body' }, 400) };
  }

  const nowSec = Math.floor(Date.now() / 1000);
  const hmacCheck = await verifyHmacSignature({
    method: c.req.method,
    path: requestUrl.pathname,
    rawBody: bodyResult.bytes,
    signatureHeader: c.req.header('X-Ingest-Signature') || null,
    timestampHeader: c.req.header('X-Ingest-Timestamp') || null,
    nonceHeader: c.req.header('X-Ingest-Nonce') || null,
    bodySha256Header: c.req.header('X-Ingest-Body-SHA256') || null,
    secret: hmacSecret,
    nowSec,
  });
  if (!hmacCheck.valid || hmacCheck.timestampSec === undefined) {
    return { ok: false, response: c.json({ error: 'Unauthorized', reason: hmacCheck.reason }, 401) };
  }

  const nonceHeader = c.req.header('X-Ingest-Nonce')!;
  const nonceCheck = await verifyAndRecordNonce(nonceHeader, hmacCheck.timestampSec, c.env?.KV, c.env.DB, nowSec);
  if (!nonceCheck.valid) {
    if (nonceCheck.isServerError) {
      return { ok: false, response: c.json({ error: 'Service Unavailable', reason: nonceCheck.reason }, 503) };
    }
    return { ok: false, response: c.json({ error: 'Unauthorized', reason: nonceCheck.reason }, 401) };
  }

  let parsedText: string;
  try {
    parsedText = UTF8_DECODER.decode(bodyResult.bytes);
  } catch {
    return { ok: false, response: c.json({ error: 'Bad Request', reason: 'Request body must be valid UTF-8' }, 400) };
  }

  let json: unknown;
  try {
    json = JSON.parse(parsedText);
  } catch {
    return { ok: false, response: c.json({ error: 'Malformed JSON', reason: 'Request body is not valid JSON' }, 400) };
  }
  if (json === null || typeof json !== 'object' || Array.isArray(json)) {
    return { ok: false, response: c.json({ error: 'Invalid Payload', reason: 'Coordination payload must be a JSON object' }, 400) };
  }

  const bodyObj = json as Record<string, unknown>;
  if (bodyObj.timestamp !== hmacCheck.timestampSec || bodyObj.nonce !== nonceHeader) {
    return {
      ok: false,
      response: c.json(
        { error: 'Unauthorized', reason: 'Signed HMAC header timestamp/nonce does not match payload envelope' },
        401
      ),
    };
  }

  return { ok: true, db: c.env.DB, body: bodyObj };
}

// Signed collector lifecycle telemetry. This never writes market or coordinator state.
app.post('/v1/admin/coord/health', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const nowMs = Date.now();
  const receipt = parseCollectorReceipt(auth.body, nowMs);
  if (!receipt) return c.json({ error: 'Invalid collector health receipt' }, 400);
  try {
    const recorded = await recordCollectorReceipt(auth.db, receipt, nowMs);
    return recorded ? c.json({ recorded: true }) : c.json({ error: 'Collector receipt conflict' }, 409);
  } catch {
    return c.json({ error: 'Collector health receipt store unavailable' }, 503);
  }
});

// Signed service readback of operational freshness and, optionally, one accepted history batch.
app.post('/v1/admin/coord/state', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const { db, body } = auth;
  const { batchId, historyPublication } = body;
  if (historyPublication === undefined) {
    const result = await readCoordSnapshot(db);
    return c.json(result.body, result.status as any);
  }
  if (
    historyPublication !== true ||
    Object.keys(body).some((key) => !['timestamp', 'nonce', 'historyPublication', 'batchId'].includes(key)) ||
    (batchId !== undefined && (typeof batchId !== 'string' || !HISTORY_BATCH_ID.test(batchId)))
  ) {
    return c.json({ error: 'Bad Request', reason: 'Invalid history publication request' }, 400);
  }
  const [coord, latest] = await Promise.all([
    readHealthCoordMetrics(db),
    getLatestLivePublication(db),
  ]);
  const status = {
    historyPublicationVersion: 1,
    authorityMode: coord.authorityMode,
    live: latest ? {
      activeDataVersion: formatActiveDataVersion(latest),
      ingestionId: latest.ingestion_id,
      lastIngestUtc: latest.fetched_at_utc,
      publishVersion: latest.publish_version,
      payloadSha256: latest.payload_sha256,
    } : null,
  };
  if (batchId === undefined) {
    return c.json(status);
  }
  const publication = await db.prepare(
    `SELECT p.publish_version, p.ingestion_id, p.manifest_json, p.payload_sha256, p.content_sha256,
            p.trading_date, p.source, p.records_count, p.fetched_at_utc, p.published_at_utc,
            COUNT(b.ingestion_id) AS activeRows,
            COUNT(DISTINCT CASE WHEN b.source = p.source AND b.trading_date = p.trading_date
              AND b.is_quarantined = 0 THEN b.symbol END) AS verifiedRows
     FROM data_publications p
     JOIN raw_ingestions r ON r.ingestion_id = p.ingestion_id
     LEFT JOIN daily_bars b ON b.ingestion_id = p.ingestion_id AND b.is_active = 1
     WHERE p.ingestion_id = ? AND p.source = 'psx-dps'
       AND r.status = 'ACCEPTED' AND r.publish_version = p.publish_version
     GROUP BY p.publish_version`
  ).bind(batchId).first<AcceptedPublicationRow & {
    activeRows: number;
    verifiedRows: number;
  }>();
  if (!publication) {
    return c.json({ error: 'Not Found', reason: 'No accepted history publication for this batch' }, 404);
  }
  if (publication.verifiedRows !== publication.activeRows) {
    return c.json({ error: 'Conflict', reason: 'Active history rows do not match publication scope' }, 409);
  }
  return c.json({
    ...status,
    readback: {
      batchId,
      publishVersion: publication.publish_version,
      tradingDate: publication.trading_date,
      payloadSha256: publication.payload_sha256,
      contentSha256: publication.content_sha256,
      recordsCount: publication.records_count,
      activeRows: publication.activeRows,
      manifest: buildManifestResponse(publication),
    },
  });
});

app.post('/v1/admin/coord/lease/acquire', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await acquireLeaseD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/lease/renew', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await renewLeaseD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/lease/release', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await releaseLeaseD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/budget/reserve', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await reserveRequestD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/cooldown', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await recordCooldownD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/hashes', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await updateHashesAndCyclesD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

app.post('/v1/admin/coord/cutover', async (c) => {
  const auth = await authenticateAdminCoordRequest(c);
  if (!auth.ok) return auth.response;
  const result = await executeCutoverActionD1(auth.db, auth.body);
  return c.json(result.body, result.status as any);
});

type WorkerApp = typeof app & {
  scheduled(controller: ScheduledController, env: Bindings): Promise<void>;
};

// Keep the watchdog read-only and independent of the collector. Monitor
// delivery and cron activation are operational gates, separate from this handler.
const worker: WorkerApp = Object.assign(app, {
  async scheduled(_controller: ScheduledController, env: Bindings) {
    if (!env.DB) throw new Error('Watchdog database unavailable');
    const nowMs = Date.now();
    const [activity, publication] = await Promise.all([
      readCollectorActivity(env.DB, nowMs),
      getLatestLivePublication(env.DB),
    ]);
    const age = publicationAgeSeconds(publication?.fetched_at_utc, nowMs);
    const publicationStatus = age === null ? 'NO_VERIFIED_PUBLICATION' :
      age >= 24 * 60 * 60 ? 'STALE_PUBLICATION' : 'FRESH_PUBLICATION';
    console.info('collector_watchdog', {
      activity: activity.watchdogStatus ?? 'NO_COLLECTOR_RECEIPTS',
      publication: publicationStatus,
      recentCollectionGapCount: activity.recentCollectionGapCount,
    });
  },
});

export default worker;
