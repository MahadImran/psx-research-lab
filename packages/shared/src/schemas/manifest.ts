import { z } from 'zod';
import {
  DailyBarSchema,
  MarketSnapshotSchema,
  IndexDataSchema,
  TradingDateSchema,
  SHA256_HEX_REGEX,
  UtcIsoDatetimeSchema,
} from './market';

export const MAX_INGEST_BODY_BYTES = 5 * 1024 * 1024; // 5 MiB strict raw UTF-8 body cap
export const MAX_INGEST_BARS = 10_000;
export const MAX_INGEST_SNAPSHOT_OBSERVATIONS = 2_000;
export const MAX_INGEST_INDICES = 200;
export const INGEST_TIMESTAMP_WINDOW_SEC = 300;
export const INGEST_NONCE_MIN_LENGTH = 8;
export const INGEST_NONCE_MAX_LENGTH = 128;
export const INGEST_NONCE_REGEX = /^[A-Za-z0-9_-]{8,128}$/;
export const INGEST_RUN_ID_REGEX = /^[A-Za-z0-9._:-]{1,128}$/;
export const INGEST_HMAC_MIN_SECRET_LENGTH = 32;

export function isSafeRelativeArchivePath(value: string): boolean {
  if (!value || value.length > 512) return false;
  if (value.startsWith('/') || value.includes('\\') || value.includes('\0')) return false;
  const segments = value.split('/');
  return segments.every((seg) => seg.length > 0 && seg !== '.' && seg !== '..');
}

const SafeRelativeArchivePathSchema = z
  .string()
  .min(1)
  .max(512)
  .refine(isSafeRelativeArchivePath, 'Must be a safe relative archive path without traversal');

const FileMetadataEntrySchema = z
  .object({
    raw_sha256: z.string().regex(SHA256_HEX_REGEX).toLowerCase().nullable().optional(),
    semantic_sha256: z.string().regex(SHA256_HEX_REGEX).toLowerCase().nullable().optional(),
    compressed_sha256: z.string().regex(SHA256_HEX_REGEX).toLowerCase().nullable().optional(),
  })
  .strict();

export const DataManifestSchema = z
  .object({
    cycleId: z.string().trim().min(1).max(128).regex(INGEST_RUN_ID_REGEX).optional(),
    manifestVersion: z.literal('1.0.0'),
    generatedAtUtc: UtcIsoDatetimeSchema,
    tradingDate: TradingDateSchema,
    source: z.string().trim().min(1).max(64),
    totalBars: z.number().int().nonnegative().max(MAX_INGEST_BARS),
    totalSnapshots: z.number().int().nonnegative().max(MAX_INGEST_SNAPSHOT_OBSERVATIONS),
    totalIndices: z.number().int().nonnegative().max(MAX_INGEST_INDICES),
    payloadSha256: z.string().regex(SHA256_HEX_REGEX, 'Must be a 64-character hex SHA-256 digest').toLowerCase(),
    archivePath: SafeRelativeArchivePathSchema.nullable().optional(),
    verifiedArchiveFiles: z.array(SafeRelativeArchivePathSchema).max(200).optional(),
    fileHashes: z.record(SafeRelativeArchivePathSchema, z.string().regex(SHA256_HEX_REGEX).toLowerCase()).optional(),
    fileMetadata: z.record(SafeRelativeArchivePathSchema, FileMetadataEntrySchema).optional(),
  })
  .strict();

export type DataManifest = z.infer<typeof DataManifestSchema>;

export const IngestPayloadSchema = z
  .object({
    manifest: DataManifestSchema,
    bars: z.array(DailyBarSchema).max(MAX_INGEST_BARS).default([]),
    snapshot: MarketSnapshotSchema.nullable().optional(),
    indices: z.array(IndexDataSchema).max(MAX_INGEST_INDICES).default([]),
    collectorRunId: z
      .string()
      .trim()
      .min(1)
      .max(128)
      .regex(INGEST_RUN_ID_REGEX, 'collectorRunId contains invalid characters'),
    timestamp: z
      .number()
      .int()
      .min(1_000_000_000, 'timestamp must be Unix seconds')
      .max(9_999_999_999, 'timestamp must be Unix seconds, not milliseconds'),
    nonce: z
      .string()
      .min(INGEST_NONCE_MIN_LENGTH)
      .max(INGEST_NONCE_MAX_LENGTH)
      .regex(INGEST_NONCE_REGEX, 'nonce must contain only [A-Za-z0-9_-]'),
  })
  .strict()
  .superRefine((payload, ctx) => {
    const snapshotObsCount = payload.snapshot ? payload.snapshot.observations.length : 0;

    if (payload.manifest.totalBars !== payload.bars.length) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['manifest', 'totalBars'],
        message: 'manifest.totalBars must match bars length',
      });
    }
    if (payload.manifest.totalSnapshots !== snapshotObsCount) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['manifest', 'totalSnapshots'],
        message: 'manifest.totalSnapshots must match snapshot observations length',
      });
    }
    if (payload.manifest.totalIndices !== payload.indices.length) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['manifest', 'totalIndices'],
        message: 'manifest.totalIndices must match indices length',
      });
    }
    if (
      payload.manifest.cycleId !== undefined &&
      payload.manifest.cycleId !== payload.collectorRunId
    ) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['manifest', 'cycleId'],
        message: 'manifest.cycleId must match collectorRunId when provided',
      });
    }

    const barKeys = new Set<string>();
    for (let i = 0; i < payload.bars.length; i++) {
      const b = payload.bars[i];
      const key = `${b.source}\0${b.symbol}\0${b.tradingDate}\0${b.revision}`;
      if (barKeys.has(key)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['bars', i],
          message: `Duplicate bar key (${b.source}, ${b.symbol}, ${b.tradingDate}, rev ${b.revision})`,
        });
      }
      barKeys.add(key);
    }

    const indexKeys = new Set<string>();
    for (let i = 0; i < payload.indices.length; i++) {
      const idx = payload.indices[i];
      const key = `${idx.code}\0${idx.tradingDate}\0${idx.revision}`;
      if (indexKeys.has(key)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['indices', i],
          message: `Duplicate index key (${idx.code}, ${idx.tradingDate}, rev ${idx.revision})`,
        });
      }
      indexKeys.add(key);
    }
  });

export type IngestPayload = z.infer<typeof IngestPayloadSchema>;
