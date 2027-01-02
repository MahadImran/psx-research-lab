const RECEIPT_SOURCE = 'collector-heartbeat';
const LOOKBACK_MS = 24 * 60 * 60 * 1000;
const START_GRACE_MS = 15 * 60 * 1000;
const MAX_RECENT_EVENTS = 128;
const OUTCOMES = new Set([
  'STARTED',
  'MARKET_CLOSED',
  'SKIPPED_LEASE_CONFLICT',
  'SOURCE_COOLDOWN',
  'BUDGET_EXHAUSTED',
  'SOURCE_UNAVAILABLE',
  'SOURCE_MALFORMED',
  'ALL_ROWS_QUARANTINED',
  'NO_DATA',
  'ARCHIVE_FAILED',
  'PARTIAL_ARCHIVE_FAILED',
  'PARTIAL_RECOVERY_FAILED',
  'INGEST_FAILED',
  'ARCHIVE_COMMITTED_INGEST_PENDING',
  'DATA_UNCHANGED',
  'FULLY_SUCCESSFUL_CYCLE',
  'COLLECTOR_ERROR',
]);

interface Receipt {
  runId: string;
  startedAtUtc: string;
  outcome: string;
}

const SUCCESS_OUTCOMES = new Set(['DATA_UNCHANGED', 'FULLY_SUCCESSFUL_CYCLE']);
const EXPECTED_OUTCOMES = new Set(['MARKET_CLOSED', 'SKIPPED_LEASE_CONFLICT']);

export function parseCollectorReceipt(body: Record<string, unknown>, nowMs: number): Receipt | null {
  const { runId, startedAtUtc, outcome } = body;
  if (
    Object.keys(body).length !== 5 ||
    typeof runId !== 'string' || !/^run-[a-f0-9]{12}$/.test(runId) ||
    typeof startedAtUtc !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/.test(startedAtUtc) ||
    typeof outcome !== 'string' || !OUTCOMES.has(outcome)
  ) return null;
  const start = Date.parse(startedAtUtc);
  // The hosted collector has a five-minute timeout. Allow extra time for clock
  // skew and a bounded authenticated receipt after completion.
  if (!Number.isFinite(start) || new Date(start).toISOString() !== startedAtUtc ||
      start < nowMs - START_GRACE_MS || start > nowMs + 30_000) return null;
  return { runId, startedAtUtc, outcome };
}

export async function recordCollectorReceipt(db: D1Database, receipt: Receipt, nowMs: number) {
  const { outcome, runId, startedAtUtc } = receipt;
  const detail = JSON.stringify({ runId, startedAtUtc });
  const insert = db.prepare(
    `INSERT INTO health_logs (source, event_type, details_json, recorded_at_utc)
     SELECT ?, ?, ?, ?
     WHERE NOT EXISTS (
       SELECT 1 FROM (
         SELECT source, event_type, details_json FROM health_logs ORDER BY id DESC LIMIT ?
       )
       WHERE source = ? AND json_extract(details_json, '$.runId') = ?
         AND (event_type <> 'STARTED' OR ? = 'STARTED')
     )`
  ).bind(RECEIPT_SOURCE, outcome, detail,
    new Date(nowMs).toISOString(), MAX_RECENT_EVENTS, RECEIPT_SOURCE, runId, outcome);
  const readback = db.prepare(
    `SELECT 1 AS recorded FROM (
       SELECT source, event_type, details_json FROM health_logs ORDER BY id DESC LIMIT ?
     ) WHERE source = ? AND event_type = ? AND details_json = ? LIMIT 1`
  ).bind(MAX_RECENT_EVENTS, RECEIPT_SOURCE, outcome, detail);
  const [, read] = await db.batch<{ recorded: number }>([insert, readback]);
  return read.results[0]?.recorded === 1;
}

function parseStoredReceipt(row: { event_type: string; details_json: string; recorded_at_utc: string }) {
  try {
    const { runId, startedAtUtc } = JSON.parse(row.details_json);
    if (typeof runId !== 'string' || typeof startedAtUtc !== 'string' ||
        !Number.isFinite(Date.parse(startedAtUtc)) || !OUTCOMES.has(row.event_type)) return null;
    return { runId, startedAtUtc, outcome: row.event_type, recordedAtUtc: row.recorded_at_utc };
  } catch {
    return null;
  }
}

export const noCollectorActivity = {
  lastAttemptUtc: null,
  lastCollectorOutcome: null,
  lastVerifiedSourceCycleUtc: null,
  recentCollectionGapCount: null,
  collectionGapWindowComplete: null,
  watchdogStatus: null,
};

export async function readCollectorActivity(db: D1Database, nowMs: number) {
  const { results } = await db.prepare(
    `SELECT source, event_type, details_json, recorded_at_utc
     FROM health_logs ORDER BY id DESC LIMIT ?`
  ).bind(MAX_RECENT_EVENTS).all<{
    source: string;
    event_type: string;
    details_json: string;
    recorded_at_utc: string;
  }>();
  const events = results
    .filter((row) => row.source === RECEIPT_SOURCE)
    .map(parseStoredReceipt)
    .filter((row) => row !== null);
  if (!events.length) return noCollectorActivity;

  // Once a terminal receipt is stored it is immutable. Use start times to
  // prevent an older completion from replacing the latest observed attempt.
  const byRun = new Map<string, (typeof events)[number]>();
  for (const event of events) {
    if (!byRun.has(event.runId)) byRun.set(event.runId, event);
  }
  const runs = [...byRun.values()].sort((a, b) => b.startedAtUtc.localeCompare(a.startedAtUtc));
  const last = runs[0];
  const lastSuccessful = runs.find((run) => SUCCESS_OUTCOMES.has(run.outcome));
  const missed = (run: (typeof runs)[number]) =>
    run.outcome === 'STARTED' && nowMs - Date.parse(run.startedAtUtc) >= START_GRACE_MS;
  const isGap = (run: (typeof runs)[number]) =>
    missed(run) || (run.outcome !== 'STARTED' && !SUCCESS_OUTCOMES.has(run.outcome) &&
      !EXPECTED_OUTCOMES.has(run.outcome));
  const lastOutcome = runs.find((run) => run.outcome !== 'STARTED' && !EXPECTED_OUTCOMES.has(run.outcome));
  const overdue = runs.some((run) => missed(run) &&
    (!lastOutcome || run.startedAtUtc >= lastOutcome.startedAtUtc));

  return {
    lastAttemptUtc: last.startedAtUtc,
    lastCollectorOutcome: last.outcome,
    lastVerifiedSourceCycleUtc: lastSuccessful?.recordedAtUtc ?? null,
    recentCollectionGapCount: runs.filter((run) =>
      nowMs - Date.parse(run.startedAtUtc) <= LOOKBACK_MS && isGap(run)).length,
    collectionGapWindowComplete:
      results.length < MAX_RECENT_EVENTS || Date.parse(results.at(-1)!.recorded_at_utc) <= nowMs - LOOKBACK_MS,
    watchdogStatus: overdue ? 'OVERDUE' :
      lastOutcome && isGap(lastOutcome) ? 'COLLECTION_GAP' : 'NO_ACTIVE_GAP',
  };
}

export function publicationAgeSeconds(fetchedAtUtc: string | undefined, nowMs: number): number | null {
  const timestamp = fetchedAtUtc === undefined ? NaN : Date.parse(fetchedAtUtc);
  return Number.isFinite(timestamp) && timestamp <= nowMs ? Math.floor((nowMs - timestamp) / 1000) : null;
}
