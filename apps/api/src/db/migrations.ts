/**
 * Versioned D1/SQLite Migration Runner & Checksum Verifier (M3-02).
 * Applies migrations strictly in ascending version order, records SHA-256 checksums
 * in schema_migrations, and fails closed if an already-applied migration's checksum changes.
 */

export interface MigrationDefinition {
  version: string;
  sql: string;
}

export interface MigrationResult {
  applied: string[];
  skipped: string[];
}

async function sha256Hex(text: string): Promise<string> {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

const MIGRATIONS_TABLE_DDL = `
CREATE TABLE IF NOT EXISTS schema_migrations (
  version TEXT PRIMARY KEY,
  checksum_sha256 TEXT NOT NULL,
  applied_at_utc TEXT NOT NULL
);`;

/**
 * Split a SQL file into individual statements respecting single-quoted string literals
 * and `--` line comments. Used so D1 batch transactions execute reliably.
 */
export function splitSqlStatements(sql: string): string[] {
  const statements: string[] = [];
  let current = '';
  let inSingleQuote = false;
  let i = 0;

  while (i < sql.length) {
    const ch = sql[i];
    const next = sql[i + 1];

    if (!inSingleQuote && ch === '-' && next === '-') {
      while (i < sql.length && sql[i] !== '\n') {
        i++;
      }
      continue;
    }

    if (ch === "'") {
      current += ch;
      if (inSingleQuote && next === "'") {
        current += next;
        i += 2;
        continue;
      }
      inSingleQuote = !inSingleQuote;
      i++;
      continue;
    }

    if (!inSingleQuote && ch === ';') {
      const trimmed = current.trim();
      if (trimmed.length > 0) {
        statements.push(trimmed);
      }
      current = '';
      i++;
      continue;
    }

    current += ch;
    i++;
  }

  const trailing = current.trim();
  if (trailing.length > 0) {
    statements.push(trailing);
  }
  return statements;
}

export async function applyMigrations(
  db: D1Database,
  migrations: MigrationDefinition[],
  options?: { nowUtc?: string }
): Promise<MigrationResult> {
  const ordered = [...migrations].sort((a, b) => (a.version < b.version ? -1 : a.version > b.version ? 1 : 0));
  const seen = new Set<string>();
  for (const m of ordered) {
    if (!m.version || seen.has(m.version)) {
      throw new Error(`Invalid or duplicate migration version: ${m.version}`);
    }
    seen.add(m.version);
  }

  await db.exec(MIGRATIONS_TABLE_DDL);

  const existingRows = await db
    .prepare('SELECT version, checksum_sha256 FROM schema_migrations ORDER BY version ASC')
    .all<{ version: string; checksum_sha256: string }>();

  const existing = new Map<string, string>();
  for (const row of existingRows.results || []) {
    existing.set(row.version, row.checksum_sha256);
  }

  const applied: string[] = [];
  const skipped: string[] = [];
  const nowUtc = options?.nowUtc ?? new Date().toISOString();

  for (const migration of ordered) {
    const checksum = await sha256Hex(migration.sql);
    const recorded = existing.get(migration.version);
    if (recorded !== undefined) {
      if (recorded !== checksum) {
        throw new Error(
          `Migration checksum mismatch for ${migration.version}: recorded=${recorded} computed=${checksum}`
        );
      }
      skipped.push(migration.version);
      continue;
    }

    const statements = splitSqlStatements(migration.sql).map((stmt) => db.prepare(stmt));
    statements.push(
      db
        .prepare('INSERT INTO schema_migrations (version, checksum_sha256, applied_at_utc) VALUES (?, ?, ?)')
        .bind(migration.version, checksum, nowUtc)
    );
    await db.batch(statements);
    applied.push(migration.version);
  }

  return { applied, skipped };
}
