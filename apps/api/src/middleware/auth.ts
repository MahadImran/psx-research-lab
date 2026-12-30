/**
 * Security & Ingestion Authorization Middleware
 * Uses Web Crypto API compatible with Cloudflare Workers Free (no Node crypto dependency).
 * Fails closed: no default fallback secrets, method/path/timestamp/nonce/body HMAC binding,
 * constant-time Access comparison, and durable atomic D1 nonce replay protection.
 */

import {
  INGEST_HMAC_MIN_SECRET_LENGTH,
  INGEST_NONCE_REGEX,
  INGEST_TIMESTAMP_WINDOW_SEC,
  SHA256_HEX_REGEX,
} from '@psx/shared';

const TIMESTAMP_SEC_REGEX = /^\d{10}$/;

export interface AuthConfig {
  accessClientId?: string;
  accessClientSecret?: string;
  ingestHmacSecret?: string;
  requireAccess?: boolean;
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
