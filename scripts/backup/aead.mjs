#!/usr/bin/env node
/**
 * PSX Research Lab — Authenticated Backup Encryption Helper (M3-07).
 *
 * Implements the versioned PSXBKUP1 binary envelope using native node:crypto
 * (zero third-party dependencies):
 *   - Compression: gzip (level 9) with bounded decompression limit on decrypt
 *   - KDF: HKDF-SHA256 with per-export 32-byte random salt
 *   - AEAD: AES-256-GCM with per-export 12-byte random IV and 16-byte tag
 *   - AAD: Entire envelope prefix (magic + version + alg + headerLen + headerJSON)
 *
 * Binary layout:
 *   [0..7]            ASCII magic "PSXBKUP1"
 *   [8]               format version (0x01)
 *   [9]               algorithm id (0x01 = AES-256-GCM + HKDF-SHA256 + gzip)
 *   [10..13]          header length N (uint32 big-endian, <= 16384)
 *   [14..14+N-1]      canonical UTF-8 JSON header (no plaintext content/hashes)
 *   [14+N..end-16]    AES-256-GCM ciphertext
 *   [end-16..end-1]   AES-256-GCM authentication tag (16 bytes)
 *
 * Security rules:
 *   - Master key is read ONLY from env BACKUP_ENCRYPTION_KEY (never argv).
 *   - Never prints key material, plaintext, or stack secrets.
 */

import { createCipheriv, createDecipheriv, createHash, hkdfSync, randomBytes } from 'node:crypto';
import { chmodSync, readFileSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { gunzipSync, gzipSync } from 'node:zlib';

const MAGIC = Buffer.from('PSXBKUP1', 'ascii');
const FORMAT_VERSION = 0x01;
const ALG_ID_AES_256_GCM = 0x01;
const HEADER_OFFSET = 14;
const MAX_HEADER_BYTES = 16 * 1024;
const SALT_BYTES = 32;
const IV_BYTES = 12;
const TAG_BYTES = 16;
const KEY_BYTES = 32;
const HKDF_INFO = Buffer.from('psx-research-lab:d1-backup:v1', 'utf8');
const KEY_ID_DOMAIN = Buffer.from('psx-research-lab:backup-key-id:v1\0', 'utf8');
const DEFAULT_MAX_PLAINTEXT_BYTES = 256 * 1024 * 1024; // 256 MiB
const HEX64_RE = /^[0-9a-fA-F]{64}$/;
const BASE64_RE = /^[A-Za-z0-9+/_-]+=*$/;
const DIGITS_RE = /^\d+$/;

function fail(msg) {
  process.stderr.write(JSON.stringify({ status: 'ERROR', error: msg }) + '\n');
  process.exit(1);
}

function sha256Hex(buf) {
  return createHash('sha256').update(buf).digest('hex');
}

export function parseMasterKey(raw) {
  if (typeof raw !== 'string') {
    throw new Error('BACKUP_ENCRYPTION_KEY is missing');
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    throw new Error('BACKUP_ENCRYPTION_KEY is empty');
  }
  let key;
  if (HEX64_RE.test(trimmed)) {
    key = Buffer.from(trimmed, 'hex');
  } else if (BASE64_RE.test(trimmed)) {
    const normalized = trimmed.replace(/-/g, '+').replace(/_/g, '/');
    key = Buffer.from(normalized, 'base64');
    const canonicalPadded = key.toString('base64');
    const canonicalNoPad = canonicalPadded.replace(/=+$/, '');
    if (normalized !== canonicalPadded && normalized !== canonicalNoPad) {
      throw new Error('BACKUP_ENCRYPTION_KEY contains invalid base64 encoding or padding');
    }
  } else {
    throw new Error('BACKUP_ENCRYPTION_KEY must be a 64-char hex or base64-encoded 32-byte key');
  }
  if (key.length !== KEY_BYTES) {
    throw new Error(`BACKUP_ENCRYPTION_KEY must decode to exactly ${KEY_BYTES} bytes (got ${key.length})`);
  }
  // Reject degenerate all-zero key.
  if (key.every((b) => b === 0)) {
    throw new Error('BACKUP_ENCRYPTION_KEY must not be all zeros');
  }
  return key;
}

export function computeKeyId(masterKey) {
  return createHash('sha256').update(KEY_ID_DOMAIN).update(masterKey).digest('hex').slice(0, 16);
}

function deriveSubkey(masterKey, salt) {
  return Buffer.from(hkdfSync('sha256', masterKey, salt, HKDF_INFO, KEY_BYTES));
}

function canonicalHeaderBytes(headerObj) {
  const ordered = {};
  for (const k of Object.keys(headerObj).sort()) {
    ordered[k] = headerObj[k];
  }
  return Buffer.from(JSON.stringify(ordered), 'utf8');
}

function parseEnvelope(envelope) {
  if (!Buffer.isBuffer(envelope) || envelope.length < HEADER_OFFSET + TAG_BYTES + 1) {
    throw new Error('Encrypted envelope is truncated or too short');
  }
  if (!envelope.subarray(0, 8).equals(MAGIC)) {
    throw new Error('Invalid encrypted envelope magic header');
  }
  const version = envelope.readUInt8(8);
  const algId = envelope.readUInt8(9);
  if (version !== FORMAT_VERSION) {
    throw new Error(`Unsupported envelope format version: ${version}`);
  }
  if (algId !== ALG_ID_AES_256_GCM) {
    throw new Error(`Unsupported envelope algorithm id: ${algId}`);
  }
  const headerLen = envelope.readUInt32BE(10);
  if (headerLen === 0 || headerLen > MAX_HEADER_BYTES) {
    throw new Error(`Invalid envelope header length: ${headerLen}`);
  }
  const headerEnd = HEADER_OFFSET + headerLen;
  if (envelope.length < headerEnd + TAG_BYTES + 1) {
    throw new Error('Encrypted envelope truncated inside header or payload');
  }
  const aad = envelope.subarray(0, headerEnd);
  let header;
  try {
    header = JSON.parse(envelope.subarray(HEADER_OFFSET, headerEnd).toString('utf8'));
  } catch {
    throw new Error('Envelope header is not valid JSON');
  }
  if (!header || typeof header !== 'object' || Array.isArray(header)) {
    throw new Error('Envelope header must be a JSON object');
  }
  if (header.format !== 'PSXBKUP1' || header.version !== 1 || header.alg !== 'AES-256-GCM' || header.kdf !== 'HKDF-SHA256') {
    throw new Error('Envelope header metadata mismatch');
  }
  const ciphertext = envelope.subarray(headerEnd, envelope.length - TAG_BYTES);
  const tag = envelope.subarray(envelope.length - TAG_BYTES);
  return { aad, header, ciphertext, tag };
}

function parseFlags(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (!arg.startsWith('--')) continue;
    const key = arg.slice(2);
    const val = argv[i + 1];
    if (val === undefined || val.startsWith('--')) {
      out[key] = true;
    } else {
      out[key] = val;
      i++;
    }
  }
  return out;
}

function writePrivateFile(filePath, data) {
  writeFileSync(filePath, data, { mode: 0o600 });
  try {
    chmodSync(filePath, 0o600);
  } catch {
    // Best-effort on platforms where chmod is restricted.
  }
}

function cmdEncrypt(flags) {
  const inPath = flags.in;
  const outPath = flags.out;
  const exportId = typeof flags['export-id'] === 'string' ? flags['export-id'].trim() : '';
  const createdAtUtc = typeof flags['created-at'] === 'string' ? flags['created-at'].trim() : new Date().toISOString();
  if (!inPath || !outPath || !exportId) {
    throw new Error('encrypt requires --in, --out, and --export-id');
  }

  const masterKey = parseMasterKey(process.env.BACKUP_ENCRYPTION_KEY);
  const keyId = computeKeyId(masterKey);
  const plaintext = readFileSync(inPath);
  const compressed = gzipSync(plaintext, { level: 9 });
  const salt = randomBytes(SALT_BYTES);
  const iv = randomBytes(IV_BYTES);
  const subkey = deriveSubkey(masterKey, salt);

  const headerObj = {
    alg: 'AES-256-GCM',
    createdAtUtc,
    exportId,
    format: 'PSXBKUP1',
    ivB64: iv.toString('base64'),
    kdf: 'HKDF-SHA256',
    keyId,
    saltB64: salt.toString('base64'),
    version: 1,
  };
  const headerBytes = canonicalHeaderBytes(headerObj);
  if (headerBytes.length > MAX_HEADER_BYTES) {
    throw new Error('Envelope header exceeds maximum allowed size');
  }

  const prefix = Buffer.alloc(HEADER_OFFSET);
  MAGIC.copy(prefix, 0);
  prefix.writeUInt8(FORMAT_VERSION, 8);
  prefix.writeUInt8(ALG_ID_AES_256_GCM, 9);
  prefix.writeUInt32BE(headerBytes.length, 10);
  const aad = Buffer.concat([prefix, headerBytes]);

  const cipher = createCipheriv('aes-256-gcm', subkey, iv, { authTagLength: TAG_BYTES });
  cipher.setAAD(aad);
  const ciphertext = Buffer.concat([cipher.update(compressed), cipher.final()]);
  const tag = cipher.getAuthTag();

  const envelope = Buffer.concat([aad, ciphertext, tag]);
  writePrivateFile(outPath, envelope);

  const result = {
    status: 'OK',
    format: 'PSXBKUP1',
    formatVersion: 1,
    algorithm: 'AES-256-GCM',
    kdf: 'HKDF-SHA256',
    keyId,
    exportId,
    createdAtUtc,
    ciphertextSha256: sha256Hex(envelope),
    ciphertextBytes: envelope.length,
    compressedBytes: compressed.length,
    plaintextBytes: plaintext.length,
  };
  process.stdout.write(JSON.stringify(result) + '\n');
}

function cmdDecrypt(flags) {
  const inPath = flags.in;
  const outPath = flags.out;
  if (!inPath || !outPath) {
    throw new Error('decrypt requires --in and --out');
  }
  let maxPlaintextBytes = DEFAULT_MAX_PLAINTEXT_BYTES;
  if (flags['max-plaintext-bytes'] !== undefined) {
    const rawBound = String(flags['max-plaintext-bytes']).trim();
    if (!DIGITS_RE.test(rawBound)) {
      throw new Error('Invalid --max-plaintext-bytes value');
    }
    maxPlaintextBytes = Number.parseInt(rawBound, 10);
  }
  if (!Number.isSafeInteger(maxPlaintextBytes) || maxPlaintextBytes <= 0 || maxPlaintextBytes > 1024 * 1024 * 1024) {
    throw new Error('Invalid --max-plaintext-bytes value');
  }

  const masterKey = parseMasterKey(process.env.BACKUP_ENCRYPTION_KEY);
  const keyId = computeKeyId(masterKey);
  const envelope = readFileSync(inPath);
  const { aad, header, ciphertext, tag } = parseEnvelope(envelope);

  const salt = Buffer.from(String(header.saltB64 || ''), 'base64');
  const iv = Buffer.from(String(header.ivB64 || ''), 'base64');
  if (salt.length !== SALT_BYTES || iv.length !== IV_BYTES) {
    throw new Error('Envelope salt or IV has invalid length');
  }
  const subkey = deriveSubkey(masterKey, salt);

  let compressed;
  try {
    const decipher = createDecipheriv('aes-256-gcm', subkey, iv, { authTagLength: TAG_BYTES });
    decipher.setAAD(aad);
    decipher.setAuthTag(tag);
    compressed = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  } catch {
    const hint = header.keyId && header.keyId !== keyId ? ` (envelope keyId=${header.keyId}, supplied keyId=${keyId})` : '';
    throw new Error(`Authenticated decryption failed: wrong key or tampered envelope${hint}`);
  }

  let plaintext;
  try {
    plaintext = gunzipSync(compressed, { maxOutputLength: maxPlaintextBytes });
  } catch (err) {
    const code = err && typeof err === 'object' && 'code' in err ? String(err.code) : '';
    if (code === 'ERR_BUFFER_TOO_LARGE') {
      throw new Error(`Decompressed payload exceeds safety bound (${maxPlaintextBytes} bytes)`);
    }
    throw new Error('Failed to decompress decrypted backup payload');
  }

  writePrivateFile(outPath, plaintext);

  const result = {
    status: 'OK',
    format: header.format,
    formatVersion: header.version,
    algorithm: header.alg,
    kdf: header.kdf,
    keyId: header.keyId,
    exportId: header.exportId,
    createdAtUtc: header.createdAtUtc,
    ciphertextSha256: sha256Hex(envelope),
    ciphertextBytes: envelope.length,
    compressedBytes: compressed.length,
    plaintextBytes: plaintext.length,
  };
  process.stdout.write(JSON.stringify(result) + '\n');
}

function cmdInspect(flags) {
  const inPath = flags.in;
  if (!inPath) {
    throw new Error('inspect requires --in');
  }
  const envelope = readFileSync(inPath);
  const { header } = parseEnvelope(envelope);
  process.stdout.write(
    JSON.stringify({
      status: 'OK',
      format: header.format,
      formatVersion: header.version,
      algorithm: header.alg,
      kdf: header.kdf,
      keyId: header.keyId,
      exportId: header.exportId,
      createdAtUtc: header.createdAtUtc,
      ciphertextSha256: sha256Hex(envelope),
      ciphertextBytes: envelope.length,
    }) + '\n'
  );
}

function cmdKeygen() {
  const key = randomBytes(KEY_BYTES);
  process.stdout.write(
    JSON.stringify({
      status: 'OK',
      algorithm: 'AES-256-GCM',
      keyBytes: KEY_BYTES,
      keyId: computeKeyId(key),
      keyBase64: key.toString('base64'),
    }) + '\n'
  );
}

function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  const flags = parseFlags(rest);
  try {
    if (cmd === 'encrypt') return cmdEncrypt(flags);
    if (cmd === 'decrypt') return cmdDecrypt(flags);
    if (cmd === 'inspect') return cmdInspect(flags);
    if (cmd === 'keygen') return cmdKeygen();
    throw new Error(`Unknown command: ${cmd || '(none)'}. Expected encrypt|decrypt|inspect|keygen.`);
  } catch (err) {
    fail(err instanceof Error ? err.message : 'Unexpected backup crypto error');
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main();
}
