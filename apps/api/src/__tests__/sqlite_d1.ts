import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const SCHEMA_SQL_PATH = resolve(__dirname, '../db/schema.sql');

export interface SqliteD1Handle {
  db: D1Database;
  raw: DatabaseSync;
  close: () => void;
}

type SqliteParam = string | number | bigint | Uint8Array | null;

function normalizeParam(value: unknown): SqliteParam {
  if (value === undefined || value === null) return null;
  if (typeof value === 'boolean') return value ? 1 : 0;
  if (
    typeof value === 'string' ||
    typeof value === 'number' ||
    typeof value === 'bigint' ||
    value instanceof Uint8Array
  ) {
    return value;
  }
  return String(value);
}

interface InternalStatement {
  sql: string;
  params: SqliteParam[];
}

export function createSqliteD1(options?: { skipSchema?: boolean }): SqliteD1Handle {
  const raw = new DatabaseSync(':memory:');
  raw.exec('PRAGMA foreign_keys = ON;');

  if (!options?.skipSchema) {
    const schemaSql = readFileSync(SCHEMA_SQL_PATH, 'utf8');
    raw.exec(schemaSql);
  }

  const execStatement = (stmt: InternalStatement) => {
    const prepared = raw.prepare(stmt.sql);
    const trimmed = stmt.sql.trim().toUpperCase();
    if (trimmed.startsWith('SELECT') || trimmed.startsWith('PRAGMA') || trimmed.startsWith('WITH')) {
      const results = prepared.all(...stmt.params);
      return {
        results,
        success: true,
        meta: { changes: 0, last_row_id: 0 },
      };
    }
    const res = prepared.run(...stmt.params);
    return {
      results: [],
      success: true,
      meta: {
        changes: Number(res.changes),
        last_row_id: Number(res.lastInsertRowid),
      },
    };
  };

  const makeStatement = (sql: string, params: SqliteParam[] = []) => {
    const internal: InternalStatement = { sql, params };
    const stmt: any = {
      __internal: internal,
      bind: (...nextParams: unknown[]) => makeStatement(sql, nextParams.map(normalizeParam)),
      first: async <T = unknown>(colName?: string): Promise<T | null> => {
        const prepared = raw.prepare(sql);
        const row = prepared.get(...internal.params);
        if (!row) return null;
        if (colName !== undefined) return (row[colName] as T) ?? null;
        return row as unknown as T;
      },
      all: async <T = unknown>() => {
        const prepared = raw.prepare(sql);
        const results = prepared.all(...internal.params) as unknown as T[];
        return {
          results,
          success: true,
          meta: { changes: 0, last_row_id: 0 },
        };
      },
      run: async () => execStatement(internal),
      raw: async () => {
        const prepared = raw.prepare(sql);
        return prepared.all(...internal.params).map((r) => Object.values(r));
      },
    };
    return stmt as D1PreparedStatement;
  };

  const db = {
    prepare: (sql: string) => makeStatement(sql),
    exec: async (sql: string) => {
      raw.exec(sql);
      return { count: 1, duration: 0 };
    },
    batch: async <T = unknown>(statements: D1PreparedStatement[]) => {
      raw.exec('BEGIN IMMEDIATE;');
      try {
        const results: Array<D1Result<T>> = [];
        for (const s of statements) {
          const internal: InternalStatement | undefined = (s as any).__internal;
          if (!internal) {
            throw new Error('Invalid prepared statement passed to D1 batch');
          }
          results.push(execStatement(internal) as unknown as D1Result<T>);
        }
        raw.exec('COMMIT;');
        return results;
      } catch (err) {
        try {
          raw.exec('ROLLBACK;');
        } catch {
          // Ignore rollback failure if transaction was already aborted
        }
        throw err;
      }
    },
    dump: async () => new ArrayBuffer(0),
    withSession: () => db,
  } as unknown as D1Database;

  return {
    db,
    raw,
    close: () => raw.close(),
  };
}

export function createMockKV(): KVNamespace {
  const store = new Map<string, string>();
  return {
    get: async (key: string) => store.get(key) || null,
    put: async (key: string, val: string) => {
      store.set(key, val);
    },
    delete: async (key: string) => {
      store.delete(key);
    },
  } as unknown as KVNamespace;
}

export async function signIngestRequest(params: {
  secret: string;
  method?: string;
  path?: string;
  timestamp: number;
  nonce: string;
  body: string | Uint8Array;
}): Promise<{ signature: string; bodySha256: string }> {
  const method = (params.method || 'POST').toUpperCase();
  const path = params.path || '/v1/admin/ingest';
  const bodyBytes =
    typeof params.body === 'string' ? new TextEncoder().encode(params.body) : params.body;
  const safeBody = new Uint8Array(bodyBytes.byteLength);
  safeBody.set(bodyBytes);
  const hashBuf = await crypto.subtle.digest('SHA-256', safeBody);
  const bodySha256 = Array.from(new Uint8Array(hashBuf))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');

  const message = `${method}\n${path}\n${params.timestamp}\n${params.nonce}\n${bodySha256}`;
  const key = await crypto.subtle.importKey(
    'raw',
    new TextEncoder().encode(params.secret),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign']
  );
  const sigBuf = await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(message));
  const signature = Array.from(new Uint8Array(sigBuf))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');

  return { signature, bodySha256 };
}
