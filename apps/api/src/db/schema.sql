-- PSX Research Lab — Canonical D1 Schema
-- SQLite dialect for Cloudflare D1 Free (Max 500MB, 100k writes/day, 5M reads/day)

-- 1. Metadata and Sources
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE', -- ACTIVE, COOLDOWN, BLOCKED, PAUSED
    created_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 2. Symbol Directory & Aliases
CREATE TABLE IF NOT EXISTS symbols (
    symbol TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sector TEXT,
    is_index INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    first_seen_date TEXT,
    last_seen_date TEXT,
    updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 3. Raw Ingestions Audit
CREATE TABLE IF NOT EXISTS raw_ingestions (
    ingestion_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    content_sha256 TEXT, -- Server-computed SHA-256 over canonical batch contents
    archive_path TEXT,
    status TEXT NOT NULL DEFAULT 'STAGING', -- STAGING, ACCEPTED, FAILED, QUARANTINED, SUPERSEDED
    records_count INTEGER NOT NULL DEFAULT 0,
    manifest_json TEXT, -- Serialized validated manifest for atomic accepted reads
    fetched_at_utc TEXT NOT NULL,
    accepted_at_utc TEXT,
    publish_version INTEGER, -- Monotonic version assigned atomically on publication
    created_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_raw_ingestions_status_version
ON raw_ingestions (status, publish_version DESC);

-- 3b. Atomic Accepted Publication Pointer (Monotonic version history)
CREATE TABLE IF NOT EXISTS data_publications (
    publish_version INTEGER PRIMARY KEY AUTOINCREMENT,
    ingestion_id TEXT NOT NULL UNIQUE,
    manifest_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    content_sha256 TEXT,
    trading_date TEXT NOT NULL,
    source TEXT NOT NULL,
    records_count INTEGER NOT NULL DEFAULT 0,
    fetched_at_utc TEXT NOT NULL,
    published_at_utc TEXT NOT NULL,
    FOREIGN KEY (ingestion_id) REFERENCES raw_ingestions (ingestion_id)
);

-- 4. Daily Bars (Immutable revisions, canonical identity: source + symbol + trading_date + revision)
CREATE TABLE IF NOT EXISTS daily_bars (
    source TEXT NOT NULL,
    symbol TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    open REAL NOT NULL,
    high REAL, -- Nullable because eod() lacks high/low in psx-dps
    low REAL,  -- Nullable
    close REAL NOT NULL,
    volume INTEGER NOT NULL,
    is_quarantined INTEGER NOT NULL DEFAULT 0,
    quarantine_reason TEXT,
    data_grade TEXT NOT NULL DEFAULT 'GRADE_B',
    row_hash TEXT, -- Per-bar canonical digest from bar.hash
    payload_sha256 TEXT NOT NULL,
    ingestion_id TEXT, -- Owning ingestion batch (NULL only for legacy rows)
    fetched_at_utc TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0, -- Only published accepted revision is active
    PRIMARY KEY (source, symbol, trading_date, revision),
    FOREIGN KEY (symbol) REFERENCES symbols (symbol),
    FOREIGN KEY (ingestion_id) REFERENCES raw_ingestions (ingestion_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_bars_lookup 
ON daily_bars (symbol, trading_date, is_active);

CREATE INDEX IF NOT EXISTS idx_daily_bars_ingestion
ON daily_bars (ingestion_id, is_active);

-- 5. Market Snapshots (Board-wide quotes)
CREATE TABLE IF NOT EXISTS snapshots (
    batch_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL,
    symbols_count INTEGER NOT NULL,
    ingestion_id TEXT,
    fetched_at_utc TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (ingestion_id) REFERENCES raw_ingestions (ingestion_id)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_active
ON snapshots (is_active, trading_date DESC, fetched_at_utc DESC);

CREATE INDEX IF NOT EXISTS idx_snapshots_ingestion
ON snapshots (ingestion_id, is_active);

CREATE TABLE IF NOT EXISTS snapshot_observations (
    batch_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    current_price REAL NOT NULL,
    change_value REAL NOT NULL,
    change_percent REAL NOT NULL,
    volume INTEGER NOT NULL,
    high REAL,
    low REAL,
    PRIMARY KEY (batch_id, symbol),
    FOREIGN KEY (batch_id) REFERENCES snapshots (batch_id)
);

-- 6. Intraday Ticks (Preserves exact tick sequence so identical price/volume ticks are never dropped)
CREATE TABLE IF NOT EXISTS intraday_ticks (
    symbol TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    sequence_id INTEGER NOT NULL,
    market_time_karachi TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL,
    price REAL NOT NULL,
    volume INTEGER NOT NULL,
    PRIMARY KEY (symbol, trading_date, sequence_id)
);

-- 7. Indices (Immutable revisions with atomic staging/activation isolation)
CREATE TABLE IF NOT EXISTS index_history (
    code TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    current_value REAL NOT NULL,
    change_value REAL NOT NULL,
    change_percent REAL NOT NULL,
    volume INTEGER NOT NULL,
    payload_sha256 TEXT,
    ingestion_id TEXT,
    fetched_at_utc TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (code, trading_date, revision),
    FOREIGN KEY (ingestion_id) REFERENCES raw_ingestions (ingestion_id)
);

CREATE INDEX IF NOT EXISTS idx_index_history_lookup
ON index_history (code, trading_date, is_active);

CREATE INDEX IF NOT EXISTS idx_index_history_ingestion
ON index_history (ingestion_id, is_active);

-- 8. Upstream Circuit Breaker & 24h Rolling Budget
-- Shared persistently across all ephemeral GitHub runners and Cloudflare watchdog
CREATE TABLE IF NOT EXISTS upstream_budget (
    budget_date TEXT PRIMARY KEY, -- YYYY-MM-DD
    requests_used INTEGER NOT NULL DEFAULT 0,
    requests_limit INTEGER NOT NULL DEFAULT 250,
    circuit_breaker_tripped INTEGER NOT NULL DEFAULT 0,
    tripped_reason TEXT,
    updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS source_cooldowns (
    source TEXT PRIMARY KEY,
    cooldown_until_utc TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error_code INTEGER,
    last_error_msg TEXT,
    updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 9. Collector Lease (Distributed lock for ephemeral runners)
CREATE TABLE IF NOT EXISTS collector_leases (
    lease_id TEXT PRIMARY KEY, -- e.g. 'PSX_COLLECTOR'
    owner_runner_id TEXT NOT NULL,
    acquired_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);

-- 10. AI Spend Limiter & Community Quota
CREATE TABLE IF NOT EXISTS quota_days (
    quota_date TEXT PRIMARY KEY, -- America/Los_Angeles date
    global_calls_used INTEGER NOT NULL DEFAULT 0,
    global_limit INTEGER NOT NULL DEFAULT 50,
    model_name TEXT NOT NULL DEFAULT 'gemini-3.5-flash-lite',
    updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS quota_visitors (
    visitor_token_hash TEXT NOT NULL,
    quota_date TEXT NOT NULL,
    calls_used INTEGER NOT NULL DEFAULT 0,
    last_called_at_utc TEXT NOT NULL,
    active_call_in_progress INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (visitor_token_hash, quota_date)
);

-- 11. Experiments & Strategy Lab
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    parent_id TEXT,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (parent_id) REFERENCES experiments (experiment_id)
);

-- 12. Health Heartbeats & Watchdog
CREATE TABLE IF NOT EXISTS health_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL, -- INGEST_SUCCESS, INGEST_FAIL, WATCHDOG_CHECK, STALE_ALERT
    details_json TEXT,
    recorded_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 13. Durable Nonce Replay Protection (Rejects duplicate requests)
CREATE TABLE IF NOT EXISTS seen_nonces (
    nonce TEXT PRIMARY KEY,
    timestamp_sec INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_seen_nonces_timestamp ON seen_nonces (timestamp_sec);

-- 14. Versioned Migration Ledger (Migration 0002 / M3-02)
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    checksum_sha256 TEXT NOT NULL,
    applied_at_utc TEXT NOT NULL
);

-- 15. Singleton Coordination Authority & Lease State (Migration 0002 / M3-02)
CREATE TABLE IF NOT EXISTS coordination_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    authority_mode TEXT NOT NULL DEFAULT 'LEGACY_GITHUB'
        CHECK (authority_mode IN ('LEGACY_GITHUB', 'FROZEN_FOR_CUTOVER', 'D1_ACTIVE', 'ROLLED_BACK')),
    daily_limit INTEGER NOT NULL DEFAULT 250 CHECK (daily_limit > 0 AND daily_limit <= 250),
    lease_owner TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    lease_acquired_at_utc TEXT,
    lease_expires_at_utc TEXT,
    lease_expires_at_ms INTEGER,
    cooldown_until_utc TEXT,
    cooldown_until_ms INTEGER,
    cooldown_reason TEXT,
    circuit_breaker_tripped INTEGER NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0, 1)),
    cutover_id TEXT,
    cutover_source_sha TEXT,
    cutover_completed_at_utc TEXT,
    rollback_reason TEXT,
    updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT OR IGNORE INTO coordination_state (id, authority_mode, daily_limit, lease_epoch, circuit_breaker_tripped)
VALUES (1, 'LEGACY_GITHUB', 250, 0, 0);

-- 16. Exact Rolling 24h Upstream Request History (Migration 0002 / M3-02)
CREATE TABLE IF NOT EXISTS upstream_request_history (
    request_key TEXT PRIMARY KEY,
    request_id TEXT,
    requested_at_utc TEXT NOT NULL,
    requested_at_ms INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    runner_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RESERVED',
    created_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_upstream_request_history_ms
ON upstream_request_history (requested_at_ms);

-- 17. Preserved Dedup Hashes (Snapshot & Semantic)
CREATE TABLE IF NOT EXISTS coordination_hashes (
    hash_kind TEXT NOT NULL CHECK (hash_kind IN ('SNAPSHOT', 'SEMANTIC')),
    dedup_key TEXT NOT NULL,
    sha256_value TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (hash_kind, dedup_key)
);

-- 18. Preserved Pending Recovery/Ingest Cycles
CREATE TABLE IF NOT EXISTS coordination_pending_cycles (
    cycle_id TEXT PRIMARY KEY,
    entry_json TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

-- 19. Immutable Cutover & Rollback Audit Log
CREATE TABLE IF NOT EXISTS coordination_cutover_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cutover_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('FREEZE', 'IMPORT', 'ACTIVATE', 'ROLLBACK')),
    previous_mode TEXT NOT NULL,
    next_mode TEXT NOT NULL,
    source_sha TEXT,
    history_count INTEGER NOT NULL DEFAULT 0,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    cooldown_until_utc TEXT,
    note TEXT,
    recorded_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_coordination_cutover_log_cutover
ON coordination_cutover_log (cutover_id, action);

