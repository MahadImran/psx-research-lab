import { z } from 'zod';

const YYYY_MM_DD_REGEX = /^\d{4}-\d{2}-\d{2}$/;

export function isValidCalendarDate(dateStr: string): boolean {
  if (!YYYY_MM_DD_REGEX.test(dateStr)) return false;
  const [year, month, day] = dateStr.split('-').map(Number);
  const d = new Date(Date.UTC(year, month - 1, day));
  return (
    d.getUTCFullYear() === year &&
    d.getUTCMonth() === month - 1 &&
    d.getUTCDate() === day
  );
}

export const TradingDateSchema = z
  .string()
  .regex(YYYY_MM_DD_REGEX, 'Must be YYYY-MM-DD')
  .refine(isValidCalendarDate, 'Invalid calendar date');

export const SHA256_HEX_REGEX = /^[0-9a-f]{64}$/i;
export const HEX_DIGEST_REGEX = /^[0-9a-f]{32,128}$/i;

export const UtcIsoDatetimeSchema = z
  .string()
  .datetime({ offset: true })
  .refine(
    (s) => s.endsWith('Z') || s.endsWith('+00:00') || s.endsWith('-00:00'),
    'Must be a UTC ISO-8601 timestamp (Z or +00:00)'
  );

export const SymbolInfoSchema = z
  .object({
    symbol: z.string().trim().min(1).max(20).toUpperCase(),
    name: z.string().trim().min(1).max(200),
    sector: z.string().trim().max(100).optional(),
    listed: z.boolean().default(true),
    isIndex: z.boolean().default(false),
  })
  .strict();

export type SymbolInfo = z.infer<typeof SymbolInfoSchema>;

export const DailyBarSchema = z
  .object({
    source: z.string().trim().min(1).max(64),
    symbol: z.string().trim().min(1).max(20).toUpperCase(),
    tradingDate: TradingDateSchema,
    open: z.number().finite().positive(),
    high: z.number().finite().positive().nullable(), // Nullable because eod() lacks high/low in psx-dps
    low: z.number().finite().positive().nullable(),  // Nullable
    close: z.number().finite().positive(),
    volume: z.number().int().nonnegative(),
    revision: z.number().int().nonnegative().default(0),
    dataGrade: z.enum(['GRADE_A', 'GRADE_B', 'GRADE_C', 'QUARANTINE']).default('GRADE_B'),
    isQuarantined: z.boolean().default(false),
    quarantineReason: z.string().max(500).nullable().optional(),
    hash: z.string().regex(HEX_DIGEST_REGEX, 'Must be a 32-128 character hex digest').toLowerCase(),
    fetchedAtUtc: UtcIsoDatetimeSchema,
  })
  .strict()
  .superRefine((bar, ctx) => {
    if (bar.high !== null && bar.low !== null && bar.high < bar.low) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= low',
      });
    }
    if (bar.high !== null && (bar.high < bar.open || bar.high < bar.close)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= max(open, close)',
      });
    }
    if (bar.low !== null && (bar.low > bar.open || bar.low > bar.close)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['low'],
        message: 'low must be <= min(open, close)',
      });
    }
  });

export type DailyBar = z.infer<typeof DailyBarSchema>;

export const SnapshotObservationSchema = z
  .object({
    symbol: z.string().trim().min(1).max(20).toUpperCase(),
    current: z.number().finite().positive(),
    change: z.number().finite(),
    changePercent: z.number().finite(),
    open: z.number().finite().positive().nullable().optional(),
    high: z.number().finite().positive().nullable().optional(),
    low: z.number().finite().positive().nullable().optional(),
    volume: z.number().int().nonnegative(),
    lastUpdated: z.string().max(128).optional(),
  })
  .strict()
  .superRefine((obs, ctx) => {
    const hasHigh = obs.high !== null && obs.high !== undefined;
    const hasLow = obs.low !== null && obs.low !== undefined;
    const hasOpen = obs.open !== null && obs.open !== undefined;

    if (hasHigh && hasLow && (obs.high as number) < (obs.low as number)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= low',
      });
    }
    if (hasHigh && (obs.high as number) < obs.current) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= current',
      });
    }
    if (hasLow && (obs.low as number) > obs.current) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['low'],
        message: 'low must be <= current',
      });
    }
    if (hasHigh && hasOpen && (obs.high as number) < (obs.open as number)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= open',
      });
    }
    if (hasLow && hasOpen && (obs.low as number) > (obs.open as number)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['low'],
        message: 'low must be <= open',
      });
    }
  });

export type SnapshotObservation = z.infer<typeof SnapshotObservationSchema>;

export const MarketSnapshotSchema = z
  .object({
    source: z.string().trim().min(1).max(64),
    batchId: z.string().uuid(),
    tradingDate: TradingDateSchema,
    session: z.string().trim().min(1).max(64).optional(),
    fetchedAtUtc: UtcIsoDatetimeSchema,
    totalSymbols: z.number().int().positive(),
    observations: z.array(SnapshotObservationSchema).max(2000),
    rawSha256: z.string().regex(SHA256_HEX_REGEX, 'Must be a 64-character hex SHA-256 digest').toLowerCase(),
    semanticSha256: z
      .string()
      .regex(SHA256_HEX_REGEX, 'Must be a 64-character hex SHA-256 digest')
      .toLowerCase()
      .optional(),
  })
  .strict()
  .superRefine((snap, ctx) => {
    if (snap.totalSymbols !== snap.observations.length) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['totalSymbols'],
        message: 'totalSymbols must match observations length',
      });
    }
    const seen = new Set<string>();
    for (let i = 0; i < snap.observations.length; i++) {
      const sym = snap.observations[i].symbol;
      if (seen.has(sym)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['observations', i, 'symbol'],
          message: `Duplicate snapshot observation symbol: ${sym}`,
        });
      }
      seen.add(sym);
    }
  });

export type MarketSnapshot = z.infer<typeof MarketSnapshotSchema>;

export const IntradayTickSchema = z
  .object({
    symbol: z.string().trim().min(1).max(20).toUpperCase(),
    sequenceId: z.number().int().nonnegative(), // Preserves duplicate price/vol identical ticks
    timestampUtc: UtcIsoDatetimeSchema,
    marketTimeKarachi: z.string().min(1),
    price: z.number().finite().positive(),
    volume: z.number().int().nonnegative(),
  })
  .strict();

export type IntradayTick = z.infer<typeof IntradayTickSchema>;

export const IndexDataSchema = z
  .object({
    code: z.string().trim().min(1).max(20).toUpperCase(),
    current: z.number().finite().positive(),
    change: z.number().finite(),
    changePercent: z.number().finite(),
    high: z.number().finite().positive().nullable().optional(),
    low: z.number().finite().positive().nullable().optional(),
    volume: z.number().int().nonnegative(),
    revision: z.number().int().nonnegative().default(0),
    tradingDate: TradingDateSchema,
    fetchedAtUtc: UtcIsoDatetimeSchema,
  })
  .strict()
  .superRefine((idx, ctx) => {
    const hasHigh = idx.high !== null && idx.high !== undefined;
    const hasLow = idx.low !== null && idx.low !== undefined;

    if (hasHigh && hasLow && (idx.high as number) < (idx.low as number)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= low',
      });
    }
    if (hasHigh && (idx.high as number) < idx.current) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['high'],
        message: 'high must be >= current',
      });
    }
    if (hasLow && (idx.low as number) > idx.current) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['low'],
        message: 'low must be <= current',
      });
    }
  });

export type IndexData = z.infer<typeof IndexDataSchema>;
