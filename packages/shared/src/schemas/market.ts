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

const TradingDateSchema = z
  .string()
  .regex(YYYY_MM_DD_REGEX, 'Must be YYYY-MM-DD')
  .refine(isValidCalendarDate, 'Invalid calendar date');

export const SymbolInfoSchema = z.object({
  symbol: z.string().trim().min(1).max(20).toUpperCase(),
  name: z.string(),
  sector: z.string().optional(),
  listed: z.boolean().default(true),
  isIndex: z.boolean().default(false),
});

export type SymbolInfo = z.infer<typeof SymbolInfoSchema>;

export const DailyBarSchema = z
  .object({
    source: z.string().min(1),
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
    quarantineReason: z.string().nullable().optional(),
    hash: z.string().min(32),
    fetchedAtUtc: z.string().datetime(),
  })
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
    lastUpdated: z.string().optional(),
  })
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

export const MarketSnapshotSchema = z.object({
  source: z.string().min(1),
  batchId: z.string().uuid(),
  tradingDate: TradingDateSchema,
  fetchedAtUtc: z.string().datetime(),
  totalSymbols: z.number().int().positive(),
  observations: z.array(SnapshotObservationSchema),
  rawSha256: z.string().length(64),
});

export type MarketSnapshot = z.infer<typeof MarketSnapshotSchema>;

export const IntradayTickSchema = z.object({
  symbol: z.string().trim().min(1).max(20).toUpperCase(),
  sequenceId: z.number().int().nonnegative(), // Preserves duplicate price/vol identical ticks
  timestampUtc: z.string().datetime(),
  marketTimeKarachi: z.string().min(1),
  price: z.number().finite().positive(),
  volume: z.number().int().nonnegative(),
});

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
    tradingDate: TradingDateSchema,
    fetchedAtUtc: z.string().datetime(),
  })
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
