/**
 * Security & Ingestion Authorization Middleware (M2-08 / M3-03)
 * Uses Web Crypto API compatible with Cloudflare Workers Free (no Node crypto dependency).
 * Fails closed:
 * - Exact host allowlist enforcement (no alternate host / workers.dev preview URL bypass)
 * - Cloudflare Access RS256 JWT verification (issuer, audience, exp/nbf/iat, JWKS kid)
 * - Distinct caller identities: browser (read-only JWT), admin (operator JWT),
 *   service (collector Access service token + optional matching JWT + HMAC v2 + D1 nonce)
 * - No default fallback secrets, constant-time comparisons, strict header hygiene.
 */

import {
  INGEST_HMAC_MIN_SECRET_LENGTH,
  INGEST_NONCE_REGEX,
  INGEST_TIMESTAMP_WINDOW_SEC,
  SHA256_HEX_REGEX,
} from '@psx/shared';

const TIMESTAMP_SEC_REGEX = /^\d{10}$/;
const ACCESS_TEAM_DOMAIN_REGEX = /^(?:https:\/\/)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com)$/i;
const HOSTNAME_REGEX = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$/;
const EMAIL_REGEX = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const BASE64URL_REGEX = /^[A-Za-z0-9_-]+$/;
const DEFAULT_JWT_CLOCK_SKEW_SEC = 30;
const JWKS_CACHE_TTL_MS = 5 * 60 * 1000;
const JWKS_REFRESH_COOLDOWN_MS = 30 * 1000;
const MAX_JWKS_BYTES = 128 * 1024;
const MAX_JWT_LENGTH = 16 * 1024;
const MAX_JWKS_KEYS = 32;

export type CallerRole = 'browser' | 'admin' | 'service';

export interface AuthConfig {
  accessClientId?: string;
  accessClientSecret?: string;
  ingestHmacSecret?: string;
  requireAccess?: boolean;
}

export interface AccessEnv {
  REQUIRE_ACCESS?: string;
  ALLOWED_HOSTS?: string;
  ALLOWED_ORIGINS?: string;
  ACCESS_TEAM_DOMAIN?: string;
  ACCESS_AUD?: string;
  ACCESS_BROWSER_AUD?: string;
  ACCESS_ADMIN_AUD?: string;
  ACCESS_SERVICE_AUD?: string;
  ACCESS_BROWSER_EMAILS?: string;
  ACCESS_ADMIN_EMAILS?: string;
  CLOUDFLARE_CLIENT_ID?: string;
  CLOUDFLARE_CLIENT_SECRET?: string;
  CF_ACCESS_CLIENT_ID?: string;
  CF_ACCESS_CLIENT_SECRET?: string;
  INGEST_HMAC_SECRET?: string;
}

export interface JwtVerifyOptions {
  teamDomain?: string;
  expectedAudiences: string[];
  nowSec?: number;
  clockSkewSec?: number;
  staticJwks?: JsonWebKey[];
  fetchImpl?: typeof fetch;
  bypassCache?: boolean;
}

export interface VerifiedJwtClaims {
  iss: string;
  aud: string[];
  exp: number;
  iat?: number;
  nbf?: number;
  sub?: string;
  email?: string;
  common_name?: string;
  service_token_status?: boolean;
}

export interface IdentityResult {
  valid: boolean;
  role?: CallerRole;
  authMethod?: 'access_jwt' | 'service_token' | 'service_token_and_jwt';
  subject?: string;
  reason?: string;
}

export interface HmacVerifyOptions {
  method: string;
  path: string;
  rawBody: string | Uint8Array;
  signatureHeader: string | null;
  timestampHeader: string | null;
  nonceHeader: string | null;
  bodySha256Header?: string | null;
  secret?: string;
  nowSec?: number;
}

interface JwkWithMeta extends JsonWebKey {
  kid?: string;
  use?: string;
  alg?: string;
}

interface JwksCacheEntry {
  keys: JwkWithMeta[];
  fetchedAtMs: number;
  lastRefreshAttemptMs: number;
}

const jwksCache = new Map<string, JwksCacheEntry>();

export function clearJwksCacheForTests(): void {
  jwksCache.clear();
}

function bytesToHex(bytes: Uint8Array): string {
  return Array.from(bytes)
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

function hexToBytes(hex: string): Uint8Array | null {
  if (!SHA256_HEX_REGEX.test(hex)) {
    return null;
  }
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) {
    out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function toBufferSource(bytes: Uint8Array): Uint8Array<ArrayBuffer> {
  if (bytes.buffer instanceof ArrayBuffer) {
    return bytes as Uint8Array<ArrayBuffer>;
  }
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  return copy;
}

function base64UrlDecode(segment: string): Uint8Array | null {
  if (!segment || !BASE64URL_REGEX.test(segment)) {
    return null;
  }
  const padLen = (4 - (segment.length % 4)) % 4;
  if (padLen === 3) {
    return null;
  }
  const padded = segment.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat(padLen);
  try {
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  } catch {
    return null;
  }
}

function parseCsvList(raw: string | undefined): string[] {
  if (!raw) return [];
  return raw
    .split(',')
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

export function isLoopbackHostname(hostname: string): boolean {
  const normalized = hostname.trim().toLowerCase();
  return normalized === 'localhost' || normalized === '127.0.0.1' || normalized === '::1' || normalized === '[::1]';
}

export function isWorkerPreviewHostname(hostname: string): boolean {
  const normalized = hostname.trim().toLowerCase();
  if (!normalized.endsWith('.workers.dev')) return false;
  const labels = normalized.split('.');
  // Standard workers.dev route is <worker>.<subdomain>.workers.dev (4 labels).
  // Preview/version URLs have extra labels or prefix hashes: <version>-<worker>.<subdomain>.workers.dev.
  if (labels.length > 4) return true;
  if (labels.length === 4 && /^[0-9a-f]{8,}-[a-z0-9-]+$/i.test(labels[0])) return true;
  return false;
}

export function parseAllowedHosts(raw: string | undefined): string[] {
  const entries = parseCsvList(raw);
  const valid: string[] = [];
  for (const entry of entries) {
    const lower = entry.toLowerCase();
    if (lower.includes('*') || lower.includes('/') || lower.includes(':') || lower.endsWith('.')) {
      continue;
    }
    if (!HOSTNAME_REGEX.test(lower)) {
      continue;
    }
    valid.push(lower);
  }
  return valid;
}

export function parseAllowedOrigins(raw: string | undefined): string[] {
  const entries = parseCsvList(raw);
  const valid: string[] = [];
  for (const entry of entries) {
    if (entry === '*' || entry.includes('*')) continue;
    try {
      const u = new URL(entry);
      if (u.protocol !== 'https:') continue;
      if (u.pathname !== '/' || u.search !== '' || u.hash !== '') continue;
      if (entry.endsWith('/')) continue;
      valid.push(u.origin);
    } catch {
      continue;
    }
  }
  return valid;
}

export function normalizeAccessIssuer(raw: string | undefined): string | null {
  if (!raw) return null;
  const trimmed = raw.trim().replace(/\/+$/, '');
  const match = ACCESS_TEAM_DOMAIN_REGEX.exec(trimmed);
  if (!match) return null;
  return `https://${match[1].toLowerCase()}`;
}

export function verifyAllowedHost(
  req: Request,
  env: Pick<AccessEnv, 'ALLOWED_HOSTS' | 'REQUIRE_ACCESS'>
): { valid: boolean; hostname?: string; reason?: string } {
  let parsed: URL;
  try {
    parsed = new URL(req.url);
  } catch {
    return { valid: false, reason: 'Malformed request URL' };
  }

  const hostname = parsed.hostname.toLowerCase();
  if (!hostname || hostname.endsWith('.')) {
    return { valid: false, reason: 'Invalid request hostname' };
  }

  const isLoopback = isLoopbackHostname(hostname);
  if (!isLoopback) {
    if (parsed.protocol !== 'https:') {
      return { valid: false, hostname, reason: 'HTTPS is required for non-local requests' };
    }
    if (parsed.port !== '') {
      return { valid: false, hostname, reason: 'Non-standard ports are not permitted on non-local requests' };
    }
  }

  if (isWorkerPreviewHostname(hostname)) {
    return { valid: false, hostname, reason: 'Worker preview URLs are denied' };
  }

  const configuredRaw = (env.ALLOWED_HOSTS ?? '').trim();
  if (configuredRaw.length > 0) {
    const allowed = parseAllowedHosts(configuredRaw);
    if (allowed.length === 0) {
      return { valid: false, hostname, reason: 'ALLOWED_HOSTS is misconfigured (fail closed)' };
    }
    if (!allowed.includes(hostname)) {
      return { valid: false, hostname, reason: 'Host is not permitted by ALLOWED_HOSTS' };
    }
    return { valid: true, hostname };
  }

  // No ALLOWED_HOSTS configured: fail closed on any non-loopback request or when REQUIRE_ACCESS is true.
  if (!isLoopback || env.REQUIRE_ACCESS === 'true') {
    return {
      valid: false,
      hostname,
      reason: 'ALLOWED_HOSTS must be configured for non-local requests (fail closed)',
    };
  }

  return { valid: true, hostname };
}

export function isAccessEnforcementRequired(
  req: Request,
  env: AccessEnv
): boolean {
  if (env.REQUIRE_ACCESS === 'true') return true;
  if (
    (env.ALLOWED_HOSTS ?? '').trim().length > 0 ||
    (env.ACCESS_TEAM_DOMAIN ?? '').trim().length > 0 ||
    (env.ACCESS_AUD ?? '').trim().length > 0 ||
    (env.ACCESS_BROWSER_AUD ?? '').trim().length > 0 ||
    (env.ACCESS_ADMIN_AUD ?? '').trim().length > 0 ||
    (env.ACCESS_SERVICE_AUD ?? '').trim().length > 0 ||
    (env.ACCESS_BROWSER_EMAILS ?? '').trim().length > 0 ||
    (env.ACCESS_ADMIN_EMAILS ?? '').trim().length > 0
  ) {
    return true;
  }
  try {
    const hostname = new URL(req.url).hostname.toLowerCase();
    return !isLoopbackHostname(hostname);
  } catch {
    return true;
  }
}

export async function sha256Hex(input: string | Uint8Array): Promise<string> {
  const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : input;
  const digest = await crypto.subtle.digest('SHA-256', toBufferSource(bytes));
  return bytesToHex(new Uint8Array(digest));
}

export function buildCanonicalHmacMessage(
  method: string,
  path: string,
  timestamp: string,
  nonce: string,
  bodySha256Hex: string
): string {
  return `${method.toUpperCase()}\n${path}\n${timestamp}\n${nonce}\n${bodySha256Hex.toLowerCase()}`;
}

export async function timingSafeEqualStrings(a: string, b: string): Promise<boolean> {
  const encoder = new TextEncoder();
  const [digestA, digestB] = await Promise.all([
    crypto.subtle.digest('SHA-256', encoder.encode(a)),
    crypto.subtle.digest('SHA-256', encoder.encode(b)),
  ]);
  const bytesA = new Uint8Array(digestA);
  const bytesB = new Uint8Array(digestB);
  let diff = a.length === b.length ? 0 : 1;
  for (let i = 0; i < bytesA.length; i++) {
    diff |= bytesA[i] ^ bytesB[i];
  }
  return diff === 0;
}

async function fetchJwksKeys(
  issuer: string,
  kid: string,
  options: JwtVerifyOptions
): Promise<JwkWithMeta[] | null> {
  if (options.staticJwks) {
    return options.staticJwks as JwkWithMeta[];
  }

  const nowMs = (options.nowSec ?? Math.floor(Date.now() / 1000)) * 1000;
  const cached = options.bypassCache ? undefined : jwksCache.get(issuer);
  const cacheFresh = Boolean(cached && nowMs - cached.fetchedAtMs < JWKS_CACHE_TTL_MS);
  const hasKid = Boolean(cached && cacheFresh && cached.keys.some((k) => k.kid === kid));

  if (cached && cacheFresh && (hasKid || nowMs - cached.lastRefreshAttemptMs < JWKS_REFRESH_COOLDOWN_MS)) {
    return cached.keys;
  }

  const markFailedRefresh = (): JwkWithMeta[] | null => {
    if (cached && cacheFresh) {
      cached.lastRefreshAttemptMs = nowMs;
      return cached.keys;
    }
    return null;
  };

  const fetchImpl = options.fetchImpl ?? fetch;
  const certsUrl = `${issuer}/cdn-cgi/access/certs`;
  try {
    // Use redirect: 'manual' + explicit status === 200 check for compatibility with
    // Cloudflare Workers dates prior to 2026-12-22 (where redirect: 'error' throws TypeError).
    const res = await fetchImpl(certsUrl, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      redirect: 'manual',
      signal: AbortSignal.timeout(5_000),
    });
    if (!res.ok || res.status !== 200) {
      return markFailedRefresh();
    }
    const text = await res.text();
    if (text.length > MAX_JWKS_BYTES) {
      return markFailedRefresh();
    }
    const data = JSON.parse(text) as { keys?: unknown };
    if (!Array.isArray(data?.keys) || data.keys.length === 0 || data.keys.length > MAX_JWKS_KEYS) {
      return markFailedRefresh();
    }
    const validKeys = data.keys.filter(
      (k): k is JwkWithMeta =>
        k !== null &&
        typeof k === 'object' &&
        (k as JwkWithMeta).kty === 'RSA' &&
        typeof (k as JwkWithMeta).n === 'string' &&
        typeof (k as JwkWithMeta).e === 'string'
    );
    if (validKeys.length === 0) {
      return markFailedRefresh();
    }
    if (!options.bypassCache) {
      jwksCache.set(issuer, { keys: validKeys, fetchedAtMs: nowMs, lastRefreshAttemptMs: nowMs });
    }
    return validKeys;
  } catch {
    return markFailedRefresh();
  }
}

export async function verifyAccessJwt(
  token: string | null | undefined,
  options: JwtVerifyOptions
): Promise<{ valid: boolean; claims?: VerifiedJwtClaims; reason?: string }> {
  const issuer = normalizeAccessIssuer(options.teamDomain);
  if (!issuer) {
    return { valid: false, reason: 'ACCESS_TEAM_DOMAIN is missing or invalid (fail closed)' };
  }

  const expectedAuds = options.expectedAudiences.filter((a) => typeof a === 'string' && a.trim().length > 0);
  if (expectedAuds.length === 0) {
    return { valid: false, reason: 'Access audience is not configured (fail closed)' };
  }

  if (!token || typeof token !== 'string' || token.length > MAX_JWT_LENGTH) {
    return { valid: false, reason: 'Missing or oversized Cloudflare Access JWT' };
  }

  const parts = token.split('.');
  if (parts.length !== 3) {
    return { valid: false, reason: 'Malformed Cloudflare Access JWT' };
  }

  const [headerB64, payloadB64, sigB64] = parts;
  const headerBytes = base64UrlDecode(headerB64);
  const payloadBytes = base64UrlDecode(payloadB64);
  const sigBytes = base64UrlDecode(sigB64);
  if (!headerBytes || !payloadBytes || !sigBytes || sigBytes.byteLength === 0) {
    return { valid: false, reason: 'Invalid Cloudflare Access JWT encoding' };
  }

  let header: Record<string, unknown>;
  let payload: Record<string, unknown>;
  try {
    const decoder = new TextDecoder('utf-8', { fatal: true });
    header = JSON.parse(decoder.decode(headerBytes));
    payload = JSON.parse(decoder.decode(payloadBytes));
  } catch {
    return { valid: false, reason: 'Malformed Cloudflare Access JWT JSON' };
  }

  if (!header || typeof header !== 'object' || Array.isArray(header)) {
    return { valid: false, reason: 'Invalid JWT header' };
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return { valid: false, reason: 'Invalid JWT payload' };
  }

  // Strictly pin RS256 only (reject none, HS256, ES256, etc.) and reject critical extensions
  if (header.alg !== 'RS256') {
    return { valid: false, reason: 'Unsupported Cloudflare Access JWT algorithm' };
  }
  if (header.typ !== undefined && header.typ !== 'JWT') {
    return { valid: false, reason: 'Unsupported Cloudflare Access JWT type' };
  }
  if (header.crit !== undefined) {
    return { valid: false, reason: 'Unsupported Cloudflare Access JWT critical header' };
  }
  if (typeof header.kid !== 'string' || header.kid.trim().length === 0 || header.kid.length > 128) {
    return { valid: false, reason: 'Missing or invalid JWT key identifier' };
  }

  // Validate issuer
  if (typeof payload.iss !== 'string' || payload.iss.replace(/\/+$/, '') !== issuer) {
    return { valid: false, reason: 'Cloudflare Access JWT issuer mismatch' };
  }

  // Validate audience (must be a non-empty string or an array containing only non-empty strings)
  let audClaim: string[] = [];
  if (typeof payload.aud === 'string' && payload.aud.length > 0) {
    audClaim = [payload.aud];
  } else if (
    Array.isArray(payload.aud) &&
    payload.aud.length > 0 &&
    payload.aud.every((v): v is string => typeof v === 'string' && v.length > 0)
  ) {
    audClaim = payload.aud;
  } else {
    return { valid: false, reason: 'Cloudflare Access JWT missing or malformed audience claim' };
  }
  let audMatched = false;
  for (const actual of audClaim) {
    for (const expected of expectedAuds) {
      if (await timingSafeEqualStrings(actual, expected)) {
        audMatched = true;
      }
    }
  }
  if (!audMatched) {
    return { valid: false, reason: 'Cloudflare Access JWT audience mismatch' };
  }

  // Validate time claims strictly
  const nowSec = options.nowSec ?? Math.floor(Date.now() / 1000);
  const skew = options.clockSkewSec ?? DEFAULT_JWT_CLOCK_SKEW_SEC;

  if (typeof payload.exp !== 'number' || !Number.isSafeInteger(payload.exp)) {
    return { valid: false, reason: 'Cloudflare Access JWT missing valid exp claim' };
  }
  if (nowSec > payload.exp + skew) {
    return { valid: false, reason: 'Cloudflare Access JWT has expired' };
  }

  if (payload.nbf !== undefined) {
    if (typeof payload.nbf !== 'number' || !Number.isSafeInteger(payload.nbf)) {
      return { valid: false, reason: 'Cloudflare Access JWT invalid nbf claim' };
    }
    if (nowSec + skew < payload.nbf) {
      return { valid: false, reason: 'Cloudflare Access JWT is not yet valid' };
    }
  }

  if (payload.iat !== undefined) {
    if (typeof payload.iat !== 'number' || !Number.isSafeInteger(payload.iat)) {
      return { valid: false, reason: 'Cloudflare Access JWT invalid iat claim' };
    }
    if (payload.iat > nowSec + skew) {
      return { valid: false, reason: 'Cloudflare Access JWT issued in the future' };
    }
  }

  // Fetch JWKS and match kid
  const keys = await fetchJwksKeys(issuer, header.kid, options);
  if (!keys) {
    return { valid: false, reason: 'Unable to retrieve Cloudflare Access signing keys (fail closed)' };
  }
  const jwk = keys.find((k) => k.kid === header.kid);
  if (!jwk) {
    return { valid: false, reason: 'Unknown Cloudflare Access JWT signing key' };
  }
  if (jwk.alg !== undefined && jwk.alg !== 'RS256') {
    return { valid: false, reason: 'JWKS key algorithm mismatch' };
  }
  if (jwk.use !== undefined && jwk.use !== 'sig') {
    return { valid: false, reason: 'JWKS key usage mismatch' };
  }

  // Verify RS256 signature via Web Crypto
  try {
    const publicKey = await crypto.subtle.importKey(
      'jwk',
      { kty: 'RSA', n: jwk.n, e: jwk.e, alg: 'RS256', ext: true },
      { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' },
      false,
      ['verify']
    );
    const signingInput = new TextEncoder().encode(`${headerB64}.${payloadB64}`);
    const verified = await crypto.subtle.verify(
      'RSASSA-PKCS1-v1_5',
      publicKey,
      toBufferSource(sigBytes),
      signingInput
    );
    if (!verified) {
      return { valid: false, reason: 'Cloudflare Access JWT signature verification failed' };
    }
  } catch {
    return { valid: false, reason: 'Cloudflare Access JWT cryptographic verification error' };
  }

  if (payload.email !== undefined && typeof payload.email !== 'string') {
    return { valid: false, reason: 'Cloudflare Access JWT malformed email claim' };
  }
  if (payload.common_name !== undefined && typeof payload.common_name !== 'string') {
    return { valid: false, reason: 'Cloudflare Access JWT malformed common_name claim' };
  }
  if (payload.service_token_status !== undefined && typeof payload.service_token_status !== 'boolean') {
    return { valid: false, reason: 'Cloudflare Access JWT malformed service_token_status claim' };
  }
  const email = typeof payload.email === 'string' && payload.email.trim() ? payload.email.trim().toLowerCase() : undefined;
  const commonName =
    typeof payload.common_name === 'string' && payload.common_name.trim()
      ? payload.common_name.trim()
      : undefined;
  const serviceTokenStatus =
    typeof payload.service_token_status === 'boolean' ? payload.service_token_status : undefined;
  const sub = typeof payload.sub === 'string' && payload.sub.trim() ? payload.sub.trim() : undefined;

  return {
    valid: true,
    claims: {
      iss: issuer,
      aud: audClaim,
      exp: payload.exp,
      iat: typeof payload.iat === 'number' ? payload.iat : undefined,
      nbf: typeof payload.nbf === 'number' ? payload.nbf : undefined,
      sub,
      email,
      common_name: commonName,
      service_token_status: serviceTokenStatus,
    },
  };
}

function normalizeEmailAllowlist(raw: string | undefined): string[] {
  return parseCsvList(raw)
    .map((e) => e.toLowerCase())
    .filter((e) => EMAIL_REGEX.test(e));
}

async function emailInList(email: string, allowlist: string[]): Promise<boolean> {
  let matched = false;
  for (const allowed of allowlist) {
    if (await timingSafeEqualStrings(email, allowed)) {
      matched = true;
    }
  }
  return matched;
}

export async function verifyCloudflareAccess(
  req: Request,
  config: AuthConfig
): Promise<{ valid: boolean; reason?: string }> {
  // Fail closed by default: requires valid Access configuration unless explicitly disabled in dev
  const requireAccess = config.requireAccess !== false;
  if (!config.accessClientId || !config.accessClientSecret) {
    if (requireAccess) {
      return {
        valid: false,
        reason: 'Cloudflare Access protection required but not configured on server (fail closed)',
      };
    }
    return { valid: true };
  }

  const cfId = req.headers.get('CF-Access-Client-Id');
  const xId = req.headers.get('X-Cloudflare-Client-Id');
  const cfSecret = req.headers.get('CF-Access-Client-Secret');
  const xSecret = req.headers.get('X-Cloudflare-Client-Secret');

  if (cfId && xId && !(await timingSafeEqualStrings(cfId, xId))) {
    return { valid: false, reason: 'Conflicting Cloudflare Access client ID headers' };
  }
  if (cfSecret && xSecret && !(await timingSafeEqualStrings(cfSecret, xSecret))) {
    return { valid: false, reason: 'Conflicting Cloudflare Access client secret headers' };
  }

  const clientId = cfId || xId;
  const clientSecret = cfSecret || xSecret;

  if (!clientId || !clientSecret) {
    return { valid: false, reason: 'Missing Cloudflare Access service token headers' };
  }

  const [idOk, secretOk] = await Promise.all([
    timingSafeEqualStrings(clientId, config.accessClientId),
    timingSafeEqualStrings(clientSecret, config.accessClientSecret),
  ]);
  if (!idOk || !secretOk) {
    return { valid: false, reason: 'Invalid Cloudflare Access service token' };
  }
  return { valid: true };
}

/**
 * Resolves a strictly distinct caller identity (browser, admin, or service)
 * with fail-closed validation. Never accepts mixed human/service credentials.
 */
export async function resolveCallerIdentity(
  req: Request,
  env: AccessEnv,
  allowedRoles: readonly CallerRole[],
  jwtOpts?: { nowSec?: number; clockSkewSec?: number; staticJwks?: JsonWebKey[]; fetchImpl?: typeof fetch }
): Promise<IdentityResult> {
  const hostCheck = verifyAllowedHost(req, env);
  if (!hostCheck.valid) {
    return { valid: false, reason: hostCheck.reason };
  }

  const hasServiceHeaders =
    req.headers.has('CF-Access-Client-Id') ||
    req.headers.has('X-Cloudflare-Client-Id') ||
    req.headers.has('CF-Access-Client-Secret') ||
    req.headers.has('X-Cloudflare-Client-Secret');
  const jwtHeader = req.headers.get('Cf-Access-Jwt-Assertion');

  const accessClientId = env.CLOUDFLARE_CLIENT_ID || env.CF_ACCESS_CLIENT_ID;
  const accessClientSecret = env.CLOUDFLARE_CLIENT_SECRET || env.CF_ACCESS_CLIENT_SECRET;

  // Service-token path (collector / machine identity)
  if (hasServiceHeaders) {
    if (!allowedRoles.includes('service')) {
      return { valid: false, reason: 'Service identity is not permitted on this endpoint' };
    }
    const tokenCheck = await verifyCloudflareAccess(req, {
      accessClientId,
      accessClientSecret,
      requireAccess: true,
    });
    if (!tokenCheck.valid) {
      return { valid: false, reason: tokenCheck.reason };
    }

    const serviceAuds = parseCsvList(env.ACCESS_SERVICE_AUD || env.ACCESS_AUD);
    const hasTeamDomain = Boolean((env.ACCESS_TEAM_DOMAIN ?? '').trim());
    const requireServiceJwt =
      env.REQUIRE_ACCESS === 'true' ||
      !isLoopbackHostname(hostCheck.hostname ?? '') ||
      hasTeamDomain ||
      serviceAuds.length > 0;

    // Fail closed whenever edge JWT verification is required (non-loopback, REQUIRE_ACCESS=true,
    // or any partial Access JWT config). Header-only service auth is permitted ONLY on loopback
    // when REQUIRE_ACCESS !== 'true' and no Access JWT configuration is present.
    if (requireServiceJwt || jwtHeader) {
      if (!hasTeamDomain || serviceAuds.length === 0) {
        return {
          valid: false,
          reason: 'Access JWT verification required but ACCESS_TEAM_DOMAIN/ACCESS_SERVICE_AUD is not configured (fail closed)',
        };
      }
      if (!jwtHeader) {
        return { valid: false, reason: 'Missing Cloudflare Access JWT assertion for service identity' };
      }
      const jwtCheck = await verifyAccessJwt(jwtHeader, {
        teamDomain: env.ACCESS_TEAM_DOMAIN,
        expectedAudiences: serviceAuds,
        ...jwtOpts,
      });
      if (!jwtCheck.valid || !jwtCheck.claims) {
        return { valid: false, reason: jwtCheck.reason };
      }
      // Service identity JWT must carry common_name matching client_id and must NOT carry a human email.
      if (jwtCheck.claims.email !== undefined) {
        return { valid: false, reason: 'Mixed human JWT and service token credentials rejected' };
      }
      if (jwtCheck.claims.service_token_status === false) {
        return { valid: false, reason: 'Service JWT service_token_status is false' };
      }
      if (
        !jwtCheck.claims.common_name ||
        !accessClientId ||
        !(await timingSafeEqualStrings(jwtCheck.claims.common_name, accessClientId))
      ) {
        return { valid: false, reason: 'Service JWT common_name does not match service token identity' };
      }
      return {
        valid: true,
        role: 'service',
        authMethod: 'service_token_and_jwt',
        subject: 'service',
      };
    }

    return {
      valid: true,
      role: 'service',
      authMethod: 'service_token',
      subject: 'service',
    };
  }

  // No raw service token headers present.
  // In real Cloudflare Access deployments, the edge validates CF-Access-Client-Id / CF-Access-Client-Secret,
  // strips those raw credential headers, and forwards only Cf-Access-Jwt-Assertion with common_name = client_id.
  if (!jwtHeader) {
    if (allowedRoles.length === 1 && allowedRoles[0] === 'service') {
      return { valid: false, reason: 'Missing Cloudflare Access service token headers' };
    }
    return { valid: false, reason: 'Missing Cloudflare Access authentication credentials' };
  }

  const serviceAuds = parseCsvList(env.ACCESS_SERVICE_AUD || env.ACCESS_AUD);
  const hasTeamDomain = Boolean((env.ACCESS_TEAM_DOMAIN ?? '').trim());
  const allowsService = allowedRoles.includes('service');
  const serviceOnly = allowedRoles.length === 1 && allowedRoles[0] === 'service';

  const tryVerifyEdgeServiceJwt = async (): Promise<IdentityResult> => {
    if (!hasTeamDomain || serviceAuds.length === 0 || !accessClientId) {
      return {
        valid: false,
        reason: 'Service Access JWT policy is not configured (ACCESS_TEAM_DOMAIN, ACCESS_SERVICE_AUD, and CLOUDFLARE_CLIENT_ID required)',
      };
    }
    const svcJwt = await verifyAccessJwt(jwtHeader, {
      teamDomain: env.ACCESS_TEAM_DOMAIN,
      expectedAudiences: serviceAuds,
      ...jwtOpts,
    });
    if (!svcJwt.valid || !svcJwt.claims) {
      return { valid: false, reason: svcJwt.reason || 'Service JWT verification failed' };
    }
    if (svcJwt.claims.email !== undefined) {
      return { valid: false, reason: 'Human Access identity is not permitted on this endpoint' };
    }
    if (svcJwt.claims.service_token_status === false) {
      return { valid: false, reason: 'Service JWT service_token_status is false' };
    }
    if (
      !svcJwt.claims.common_name ||
      !(await timingSafeEqualStrings(svcJwt.claims.common_name, accessClientId))
    ) {
      return { valid: false, reason: 'Service JWT common_name does not match configured service token identity' };
    }
    return {
      valid: true,
      role: 'service',
      authMethod: 'access_jwt',
      subject: 'service',
    };
  };

  if (serviceOnly) {
    return tryVerifyEdgeServiceJwt();
  }

  if (!allowedRoles.includes('admin') && !allowedRoles.includes('browser')) {
    return { valid: false, reason: 'Human Access identity is not permitted on this endpoint' };
  }

  const adminAuds = parseCsvList(env.ACCESS_ADMIN_AUD);
  const browserAuds = parseCsvList(env.ACCESS_BROWSER_AUD || env.ACCESS_AUD);
  const adminEmails = normalizeEmailAllowlist(env.ACCESS_ADMIN_EMAILS);
  const browserEmails = normalizeEmailAllowlist(env.ACCESS_BROWSER_EMAILS);

  // Try admin role first when permitted and explicitly configured
  if (allowedRoles.includes('admin') && adminEmails.length > 0 && adminAuds.length > 0) {
    const adminJwt = await verifyAccessJwt(jwtHeader, {
      teamDomain: env.ACCESS_TEAM_DOMAIN,
      expectedAudiences: adminAuds,
      ...jwtOpts,
    });
    if (adminJwt.valid && adminJwt.claims) {
      if (adminJwt.claims.common_name || !adminJwt.claims.email) {
        if (!allowsService) {
          return { valid: false, reason: 'Admin endpoint requires a verified human email identity' };
        }
      } else if (await emailInList(adminJwt.claims.email, adminEmails)) {
        return {
          valid: true,
          role: 'admin',
          authMethod: 'access_jwt',
          subject: adminJwt.claims.sub || 'admin',
        };
      } else if (!allowedRoles.includes('browser') && !allowsService) {
        return { valid: false, reason: 'Authenticated identity is not authorized for admin role' };
      }
    } else if (!allowedRoles.includes('browser') && !allowsService) {
      return { valid: false, reason: adminJwt.reason || 'Admin JWT verification failed' };
    }
  } else if (allowedRoles.includes('admin') && !allowedRoles.includes('browser') && !allowsService) {
    return {
      valid: false,
      reason: 'Admin Access identity policy is not configured (ACCESS_ADMIN_AUD and ACCESS_ADMIN_EMAILS required)',
    };
  }

  // Try browser role when permitted
  let browserFailureReason: string | undefined;
  if (allowedRoles.includes('browser')) {
    if (browserEmails.length === 0 || browserAuds.length === 0) {
      browserFailureReason =
        'Browser Access identity policy is not configured (ACCESS_BROWSER_AUD and ACCESS_BROWSER_EMAILS required)';
    } else {
      const browserJwt = await verifyAccessJwt(jwtHeader, {
        teamDomain: env.ACCESS_TEAM_DOMAIN,
        expectedAudiences: browserAuds,
        ...jwtOpts,
      });
      if (!browserJwt.valid || !browserJwt.claims) {
        browserFailureReason = browserJwt.reason || 'Browser JWT verification failed';
      } else if (browserJwt.claims.common_name || !browserJwt.claims.email) {
        browserFailureReason = 'Browser access requires a verified human email identity';
      } else if (await emailInList(browserJwt.claims.email, browserEmails)) {
        return {
          valid: true,
          role: 'browser',
          authMethod: 'access_jwt',
          subject: browserJwt.claims.sub || 'browser',
        };
      } else {
        browserFailureReason = 'Authenticated identity is not authorized for browser access';
      }
    }
    if (!allowsService) {
      return { valid: false, reason: browserFailureReason };
    }
  }

  if (allowsService) {
    return tryVerifyEdgeServiceJwt();
  }

  return { valid: false, reason: browserFailureReason || 'Insufficient role for this endpoint' };
}

export async function verifyHmacSignature(
  options: HmacVerifyOptions
): Promise<{ valid: boolean; reason?: string; bodySha256Hex?: string; timestampSec?: number }> {
  const {
    method,
    path,
    rawBody,
    signatureHeader,
    timestampHeader,
    nonceHeader,
    bodySha256Header,
    secret,
  } = options;

  if (!secret || secret.length < INGEST_HMAC_MIN_SECRET_LENGTH) {
    return {
      valid: false,
      reason: 'Ingestion HMAC secret is not configured securely on server (fail closed)',
    };
  }

  if (!signatureHeader || !timestampHeader || !nonceHeader) {
    return { valid: false, reason: 'Missing required HMAC signature headers' };
  }

  if (!TIMESTAMP_SEC_REGEX.test(timestampHeader)) {
    return { valid: false, reason: 'Malformed timestamp header (expected integer Unix seconds)' };
  }
  const now = options.nowSec ?? Math.floor(Date.now() / 1000);
  const ts = Number(timestampHeader);
  if (!Number.isSafeInteger(ts) || Math.abs(now - ts) > INGEST_TIMESTAMP_WINDOW_SEC) {
    return {
      valid: false,
      reason: `Timestamp outside acceptable ${INGEST_TIMESTAMP_WINDOW_SEC}-second window`,
    };
  }

  if (!INGEST_NONCE_REGEX.test(nonceHeader)) {
    return { valid: false, reason: 'Invalid nonce header format' };
  }

  const sigBytes = hexToBytes(signatureHeader);
  if (!sigBytes || sigBytes.length !== 32) {
    return { valid: false, reason: 'Malformed HMAC signature format' };
  }

  if (!method || !path || !path.startsWith('/')) {
    return { valid: false, reason: 'Invalid request method or path for HMAC binding' };
  }

  try {
    const computedBodySha256 = await sha256Hex(rawBody);
    if (bodySha256Header !== undefined && bodySha256Header !== null) {
      if (
        !SHA256_HEX_REGEX.test(bodySha256Header) ||
        !(await timingSafeEqualStrings(bodySha256Header.toLowerCase(), computedBodySha256))
      ) {
        return { valid: false, reason: 'Body SHA-256 header mismatch' };
      }
    }

    const encoder = new TextEncoder();
    const cryptoKey = await crypto.subtle.importKey(
      'raw',
      encoder.encode(secret),
      { name: 'HMAC', hash: 'SHA-256' },
      false,
      ['verify']
    );

    const message = buildCanonicalHmacMessage(
      method,
      path,
      timestampHeader,
      nonceHeader,
      computedBodySha256
    );
    const isValid = await crypto.subtle.verify(
      'HMAC',
      cryptoKey,
      toBufferSource(sigBytes),
      encoder.encode(message)
    );
    if (!isValid) {
      return { valid: false, reason: 'HMAC signature verification failed' };
    }

    return { valid: true, bodySha256Hex: computedBodySha256, timestampSec: ts };
  } catch {
    return { valid: false, reason: 'Cryptographic signature verification error' };
  }
}

export async function verifyAndRecordNonce(
  nonce: string,
  timestampSec: number,
  kv?: KVNamespace,
  db?: D1Database,
  nowSec?: number
): Promise<{ valid: boolean; reason?: string; isServerError?: boolean }> {
  if (!nonce || !INGEST_NONCE_REGEX.test(nonce)) {
    return { valid: false, reason: 'Invalid nonce format' };
  }

  // Authoritative atomic lock via D1 PRIMARY KEY constraint (fails closed without D1)
  if (!db) {
    return {
      valid: false,
      isServerError: true,
      reason: 'D1 Database binding required for authoritative atomic replay protection (fail closed)',
    };
  }

  try {
    // Direct atomic INSERT: SQLite PRIMARY KEY enforces atomicity without check-then-act race
    await db
      .prepare('INSERT INTO seen_nonces (nonce, timestamp_sec) VALUES (?, ?)')
      .bind(nonce, timestampSec)
      .run();

    // Opportunistically prune nonces older than 1 hour relative to server clock
    const referenceNow = nowSec ?? Math.floor(Date.now() / 1000);
    const purgeCutoff = referenceNow - 3600;
    await db
      .prepare('DELETE FROM seen_nonces WHERE timestamp_sec < ?')
      .bind(purgeCutoff)
      .run()
      .catch(() => {});

    // Optional write-through to KV for edge caching
    if (kv) {
      await kv
        .put(`nonce:${nonce}`, timestampSec.toString(), { expirationTtl: 600 })
        .catch(() => {});
    }
    return { valid: true };
  } catch (err: any) {
    const errStr = String(err?.message || err);
    if (errStr.includes('UNIQUE') || errStr.includes('PRIMARY KEY')) {
      return { valid: false, reason: 'Nonce already used (replay attack detected)' };
    }
    return { valid: false, isServerError: true, reason: 'Nonce persistence check failed (fail closed)' };
  }
}
