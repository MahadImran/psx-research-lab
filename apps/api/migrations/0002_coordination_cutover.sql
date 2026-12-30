-- Migration 0002: Shared Single-Authority Coordination & Controlled Cutover (M3-02)
-- Enables transactional rolling 24h budget reservations, monotonic fenced leases,
-- monotonic cooldown merging, preserved dedup hashes/pending cycles, and auditable
-- freeze/import/activate/rollback cutover from legacy GitHub state to Cloudflare D1.

-- 14. Versioned Migration Ledger
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    checksum_sha256 TEXT NOT NULL,
    applied_at_utc TEXT NOT NULL
);

-- 15. Singleton Coordination Authority & Lease State
-- Integer millisecond timestamps eliminate ISO-8601 format comparison ambiguity.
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

-- 16. Exact Rolling 24h Upstream Request History (No fresh budget reset across cutover)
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
