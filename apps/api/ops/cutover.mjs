// Run from a trusted, bounded GitHub Actions job using the Cloudflare control plane.
import { readFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { isDeepStrictEqual } from 'node:util';

// The application bundler resolves the shared package's extensionless TS exports.
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(new URL('../../../packages/shared/src/', import.meta.url).href)
        && /^\.{1,2}\/[a-z/-]+$/.test(specifier)) {
      const file = specifier + '.ts';
      const resolved = existsSync(new URL(file, context.parentURL)) ? file : specifier + '/index.ts';
      return nextResolve(resolved, context);
    }
    return nextResolve(specifier, context);
  },
});
const {
  acquireLeaseD1, executeCutoverActionD1, parseUtcMs, readCoordSnapshot,
  releaseLeaseD1, reserveRequestD1, ROLLING_WINDOW_MS,
} = await import('../src/coordination.ts');
const { applyMigrations } = await import('../src/db/migrations.ts');

const databaseName = 'psx-research-d1';
const appRepo = '/repos/MahadImran/psx-research-lab';
const archiveRepo = '/repos/MahadImran/psx-research-data';
const statePath = archiveRepo + '/contents/state/budget_and_lease.json';
const workflows = ['collector.yml', 'probe.yml', 'verify_durable_archive.yml'];
const cutoverId = 'm3-02-d1-authority';
const fenceOwner = 'operator-fence-' + cutoverId;
const fenceExpiry = '9999-01-01T00:00:00.000Z';

class CutoverError extends Error {}

function requireCheck(condition, label) {
  if (!condition) throw new CutoverError(label);
}

async function request(origin, path, token, method = 'GET', body) {
  const res = await fetch(origin + path, {
    method,
    headers: { Authorization: 'Bearer ' + token, Accept: 'application/json', 'Content-Type': 'application/json' },
    redirect: 'error',
    signal: AbortSignal.timeout(12_000),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let result;
  try {
    result = await res.json();
  } catch {
    throw new CutoverError('Provider returned a non-JSON response (HTTP ' + res.status + ')');
  }
  if (!res.ok) {
    // The SQL import intentionally triggers this sentinel when a transaction must abort.
    if (origin.startsWith('https://api.cloudflare.com/') &&
        result.errors?.some(error => /CHECK constraint|SQLITE_CONSTRAINT_CHECK/i.test(error.message))) {
      throw new CutoverError('D1 CHECK constraint rejected the transaction');
    }
    throw new CutoverError('Provider rejected ' + method + ' (HTTP ' + res.status + ')');
  }
  return result;
}

function cloudflare(account, token) {
  const origin = 'https://api.cloudflare.com/client/v4/accounts/' + account;
  return async (path, method, body) => {
    const envelope = await request(origin, path, token, method, body);
    requireCheck(envelope.success === true, 'Cloudflare operation did not succeed');
    return envelope.result;
  };
}

// The D1 REST batch endpoint accepts string parameters. Explicitly type numeric
// parameters and inline SQL NULL so the same predicates behave as on the binding.
function restStatement(sql, bindings) {
  if (!bindings.length) return { sql };
  const params = [];
  let index = 0;
  const statement = sql.replace(/\?/g, () => {
    const value = bindings[index++];
    if (value === null) return 'NULL';
    requireCheck(typeof value === 'string' || Number.isSafeInteger(value), 'Invalid D1 binding type');
    params.push(String(value));
    return typeof value === 'string' ? '?' : 'CAST(? AS INTEGER)';
  });
  requireCheck(index === bindings.length, 'D1 binding count mismatch');
  return { sql: statement, params };
}

function database(cf, id) {
  const endpoint = '/d1/database/' + id + '/query';
  async function batch(statements) {
    const rows = await cf(endpoint, 'POST', { batch: statements.map(statement => statement.rest) });
    requireCheck(Array.isArray(rows) && rows.length === statements.length && rows.every(row => row.success),
      'D1 batch response did not reconcile');
    return rows;
  }
  function prepare(sql, bindings = []) {
    return {
      rest: restStatement(sql, bindings),
      bind: (...values) => prepare(sql, values),
      async all() { return (await batch([this]))[0]; },
      async first() { return (await this.all()).results[0] ?? null; },
    };
  }
  return { batch, prepare, exec: sql => batch([prepare(sql)]) };
}

const versions = ['0001_initial_schema', '0002_coordination_cutover'];
async function migrationDefinitions() {
  return Promise.all(versions.map(async version => ({
    version,
    sql: await readFile(new URL('../migrations/' + version + '.sql', import.meta.url), 'utf8'),
  })));
}

function successful(result, action) {
  requireCheck(result.ok, action + ' failed (HTTP ' + result.status + ')');
  return result.body;
}

function historyAt(history, now) {
  requireCheck(Array.isArray(history) && history.length <= 250, 'Malformed legacy request history');
  return history.map(entry => {
    const timestamp = parseUtcMs(entry.timestamp);
    requireCheck(timestamp !== null && timestamp <= now &&
      typeof entry.runner_id === 'string' && entry.runner_id.trim() === entry.runner_id &&
      typeof entry.endpoint === 'string' && entry.endpoint.trim() === entry.endpoint &&
      (entry.request_id == null || /^[a-zA-Z0-9_-]{1,128}$/.test(entry.request_id)),
    'Invalid legacy reservation');
    return {
      request_id: entry.request_id ?? null, timestamp: new Date(timestamp).toISOString(),
      endpoint: entry.endpoint, runner_id: entry.runner_id, status: entry.status ?? 'RESERVED',
    };
  }).filter(entry => parseUtcMs(entry.timestamp) >= now - ROLLING_WINDOW_MS)
    .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
}

function verifySnapshot(snapshot, legacy, epoch, sha, now, authorityMode) {
  requireCheck(snapshot.dailyLimit === 250 && snapshot.authorityMode === authorityMode &&
    snapshot.cutoverSourceSha === sha && snapshot.cutoverId === cutoverId &&
    snapshot.lease === null && snapshot.leaseEpoch === epoch &&
    isDeepStrictEqual(historyAt(snapshot.history, now), historyAt(legacy.history, now)) &&
    parseUtcMs(snapshot.cooldownUntilUtc) === parseUtcMs(legacy.cooldown_until) &&
    snapshot.cooldownReason === (legacy.cooldown_reason ?? null) &&
    snapshot.circuitBreakerTripped === (legacy.circuit_breaker_tripped ?? false) &&
    isDeepStrictEqual(snapshot.snapshotHashes, legacy.snapshot_hashes ?? {}) &&
    isDeepStrictEqual(snapshot.semanticHashes, legacy.semantic_hashes ?? {}) &&
    isDeepStrictEqual(snapshot.pendingCycles, legacy.pending_cycles ?? {}),
  'D1 cutover snapshot did not match the fenced source');
}

async function migrateAuthority(db, legacy, epoch, sourceSha, now, verifySource) {
  const cutover = (action, extra = {}) => executeCutoverActionD1(db, { action, cutoverId, ...extra }, now);
  const current = successful(await readCoordSnapshot(db, now), 'D1 authority read');
  if (current.authorityMode !== 'D1_ACTIVE') {
    successful(await cutover('freeze'), 'D1 freeze');
    successful(await cutover('import', {
      sourceSha,
      state: { ...legacy, history: historyAt(legacy.history, now), lease: null, lease_epoch: epoch },
    }), 'D1 import');
    verifySnapshot(successful(await readCoordSnapshot(db, now), 'D1 import readback'),
      legacy, epoch, sourceSha, now, 'FROZEN_FOR_CUTOVER');
    await verifySource();
    successful(await cutover('activate'), 'D1 activation');
  }
  const snapshot = successful(await readCoordSnapshot(db, now), 'D1 activation readback');
  verifySnapshot(snapshot, legacy, epoch, sourceSha, now, 'D1_ACTIVE');
  const logs = await db.prepare(
    'SELECT action FROM coordination_cutover_log WHERE cutover_id = ? ORDER BY id',
  ).bind(cutoverId).all();
  requireCheck(logs.results[0]?.action === 'FREEZE' && logs.results.at(-1)?.action === 'ACTIVATE' &&
    logs.results.some(row => row.action === 'IMPORT'), 'D1 cutover audit is incomplete');
  await verifySource();
  return snapshot;
}

async function rehearsal(cf, scratch, migrations) {
  const db = database(cf, scratch);
  await applyMigrations(db, migrations);
  let constraintRejected = false;
  try {
    await db.batch([
      db.prepare('UPDATE coordination_state SET lease_epoch = 42 WHERE id = 1'),
      db.prepare('UPDATE coordination_state SET daily_limit = 0 WHERE id = 1 AND changes() = 1'),
    ]);
  } catch (error) {
    if (!(error instanceof CutoverError) || !error.message.includes('CHECK constraint')) throw error;
    constraintRejected = true;
  }
  const initial = await db.prepare('SELECT daily_limit, lease_epoch FROM coordination_state WHERE id = 1').first();
  requireCheck(constraintRejected && initial?.daily_limit === 250 && initial.lease_epoch === 0,
    'Disposable D1 did not roll back the batch after the constraint rejection');
  const now = Date.now();
  const fixture = {
    history: [
      { request_id: 'synthetic', timestamp: new Date(now - 5_000).toISOString(), endpoint: '/fixture',
        runner_id: 'old-fixture', status: 'RESERVED' },
    ],
    cooldown_until: new Date(now + 1_000).toISOString(), cooldown_reason: 'Synthetic cooldown',
    snapshot_hashes: { fixture: 'fixture-hash' }, semantic_hashes: { fixture: 'fixture-semantic-hash' },
    pending_cycles: { fixture: { status: 'SYNTHETIC' } },
  };
  const snapshot = await migrateAuthority(db, fixture, 8, 'synthetic-source', now, async () => {});
  const lease = successful(await acquireLeaseD1(db, { runnerId: 'new-fixture' }, now + 2_000), 'Synthetic lease');
  requireCheck(lease.leaseEpoch === 9, 'Synthetic lease epoch did not advance');
  const reservation = { runnerId: 'new-fixture', expectedEpoch: 8, endpoint: '/fixture', requestId: 'new-fixture' };
  const stale = await reserveRequestD1(db, reservation, now + 2_000);
  requireCheck(stale.status === 409 && stale.body.error === 'LEASE_CONFLICT', 'Synthetic stale lease was accepted');
  successful(await reserveRequestD1(db, { ...reservation, expectedEpoch: 9 }, now + 2_000), 'Synthetic reservation');
  successful(await releaseLeaseD1(db, { runnerId: 'new-fixture', expectedEpoch: 9 }, now + 2_000), 'Synthetic release');
  const rollback = successful(await executeCutoverActionD1(db, { action: 'rollback', cutoverId }, now + 2_000),
    'Synthetic rollback');
  requireCheck(rollback.exportState.requestsUsed24h === 2 && rollback.exportState.leaseEpoch === 9 &&
    rollback.exportState.cooldownUntilUtc === snapshot.cooldownUntilUtc && rollback.exportState.lease === null,
  'Synthetic rollback export did not preserve coordination state');
  const stopped = await reserveRequestD1(db, { ...reservation, expectedEpoch: 9 }, now + 2_000);
  requireCheck(stopped.status === 409 && stopped.body.error === 'AUTHORITY_NOT_ACTIVE',
    'D1 permitted a reservation after synthetic rollback');
  console.log('Disposable hosted D1 cutover, fencing, rollback and readback passed.');
}

async function verifyLegacyWorkflows(github) {
  for (const workflow of workflows) {
    const path = appRepo + '/actions/workflows/' + workflow;
    const settings = await github(path);
    requireCheck(settings.state === 'disabled_manually', 'Legacy collection workflow is not disabled');
    const statuses = ['queued', 'in_progress', 'waiting', 'requested', 'pending'];
    const runs = await Promise.all(statuses.map(status => github(path + '/runs?per_page=1&status=' + status)));
    requireCheck(runs.every(run => run.total_count === 0), 'Legacy collection workflow has an unfinished run');
  }
}

function decodeLegacyBlob(file) {
  requireCheck(file.encoding === 'base64' && /^[a-f0-9]{40}$/.test(file.sha) &&
    Number.isInteger(file.size) && file.size > 0 && file.size <= 750_000, 'Legacy coordination blob is unavailable');
  const bytes = Buffer.from(file.content, 'base64');
  requireCheck(bytes.length === file.size, 'Legacy blob length does not match its metadata');
  const state = JSON.parse(bytes.toString('utf8'));
  requireCheck(state && typeof state === 'object' && !Array.isArray(state) &&
    Number.isSafeInteger(state.lease_epoch) && state.lease_epoch >= 0, 'Legacy coordination schema is invalid');
  return { sha: file.sha, state };
}

async function loadLegacy(archive) {
  const file = await archive(statePath);
  requireCheck(file.type === 'file', 'Legacy coordination file is unavailable');
  return decodeLegacyBlob(file);
}

async function writeLegacy(archive, sha, state) {
  const written = await archive(statePath, 'PUT', {
    sha, message: 'ops: update collector coordination authority fence',
    content: Buffer.from(JSON.stringify(state, null, 2) + '\n').toString('base64'),
  });
  const observed = await loadLegacy(archive);
  requireCheck(observed.sha === written.content?.sha && isDeepStrictEqual(observed.state, state),
    'Legacy coordination write could not be verified');
  return observed;
}

function restoredState(original, snapshot, fenceEpoch, sourceSha) {
  requireCheck(snapshot.lease === null && (snapshot.cutoverSourceSha === sourceSha ||
    (snapshot.cutoverSourceSha === null && snapshot.requestsUsed24h === 0)),
  'D1 rollback state does not match the fenced source');
  const transferred = snapshot.cutoverSourceSha === sourceSha ? {
    history: snapshot.history,
    cooldown_until: snapshot.cooldownUntilUtc, cooldown_reason: snapshot.cooldownReason,
    circuit_breaker_tripped: snapshot.circuitBreakerTripped, snapshot_hashes: snapshot.snapshotHashes,
    semantic_hashes: snapshot.semanticHashes, pending_cycles: snapshot.pendingCycles,
  } : {};
  return {
    ...original, ...transferred, lease: null, lease_epoch: Math.max(snapshot.leaseEpoch, fenceEpoch),
    cutover_rollback: { cutover_id: cutoverId, source_sha: sourceSha, fence_epoch: fenceEpoch },
  };
}

async function readSourceBlob(archive, sha) {
  requireCheck(/^[a-f0-9]{40}$/.test(sha), 'Original legacy blob SHA is invalid');
  const original = decodeLegacyBlob(await archive(archiveRepo + '/git/blobs/' + sha));
  requireCheck(original.sha === sha && !original.state.cutover_fence, 'Original legacy blob is unverified');
  return original.state;
}

async function production(db, mode, github, archive) {
  await verifyLegacyWorkflows(github);
  const repo = await archive(archiveRepo);
  requireCheck(repo.private === true && repo.default_branch === 'main', 'Archive identity is not the private source');
  const now = Date.now();
  let legacy = await loadLegacy(archive);
  if (!legacy.state.cutover_fence) {
    if (mode === 'rollback') {
      const receipt = legacy.state.cutover_rollback;
      requireCheck(receipt?.cutover_id === cutoverId && Number.isSafeInteger(receipt.fence_epoch),
        'There is no matching legacy rollback receipt');
      const live = successful(await readCoordSnapshot(db, now), 'D1 rollback readback');
      requireCheck(live.authorityMode === 'ROLLED_BACK' || live.authorityMode === 'LEGACY_GITHUB',
        'D1 authority is still active or frozen');
      const original = await readSourceBlob(archive, receipt.source_sha);
      const expected = restoredState(original, live, receipt.fence_epoch, receipt.source_sha);
      requireCheck(isDeepStrictEqual({ ...expected, history: historyAt(expected.history, now) },
        { ...legacy.state, history: historyAt(legacy.state.history, now) }), 'Legacy rollback readback did not reconcile');
      console.log('Existing D1 rollback and legacy restore verified. Collection workflows remain disabled.');
      return;
    }
    const live = successful(await readCoordSnapshot(db, now), 'D1 pre-cutover readback');
    requireCheck(live.authorityMode === 'LEGACY_GITHUB' && live.lease === null && live.requestsUsed24h === 0,
      'D1 is not in the pristine legacy mode');
    const lease = legacy.state.lease;
    const expired = lease && parseUtcMs(lease.expires_at);
    requireCheck(lease === null || (expired !== null && Number.isSafeInteger(lease?.epoch) && expired <= now),
      'The legacy lease is still held or cannot be verified');
    historyAt(legacy.state.history, now);
    requireCheck(legacy.state.cooldown_until == null || parseUtcMs(legacy.state.cooldown_until) !== null,
      'Legacy cooldown is malformed');
    const epoch = Math.max(legacy.state.lease_epoch, lease?.epoch ?? 0, live.leaseEpoch) + 1;
    requireCheck(Number.isSafeInteger(epoch), 'Legacy fencing epoch cannot advance safely');
    const fence = { cutover_id: cutoverId, source_sha: legacy.sha };
    legacy = await writeLegacy(archive, legacy.sha, {
      ...legacy.state, cutover_fence: fence, lease_epoch: epoch,
      lease: { owner: fenceOwner, epoch, fencing_token: epoch, acquired_at: new Date(now).toISOString(),
        expires_at: fenceExpiry },
    });
  }
  const fence = legacy.state.cutover_fence;
  requireCheck(fence.cutover_id === cutoverId && /^[a-f0-9]{40}$/.test(fence.source_sha) &&
    legacy.state.lease?.owner === fenceOwner && legacy.state.lease.expires_at === fenceExpiry &&
    legacy.state.lease.epoch === legacy.state.lease_epoch, 'Legacy fence cannot be verified');
  const original = await readSourceBlob(archive, fence.source_sha);
  requireCheck(legacy.state.lease_epoch > Math.max(original.lease_epoch, original.lease?.epoch ?? 0) &&
    isDeepStrictEqual(legacy.state, {
      ...original, cutover_fence: fence, lease: legacy.state.lease, lease_epoch: legacy.state.lease_epoch,
    }), 'Frozen legacy data does not match the original source blob');
  const verifySource = async () => {
    await verifyLegacyWorkflows(github);
    requireCheck((await loadLegacy(archive)).sha === legacy.sha, 'Frozen legacy coordination changed during cutover');
  };
  await verifySource();
  if (mode === 'activate') {
    const active = await migrateAuthority(db, original, legacy.state.lease_epoch, fence.source_sha, now, verifySource);
    console.log('Production D1 active. Source parity and legacy fence verified. Active rolling requests: ' +
      active.requestsUsed24h + '. Collection workflows remain disabled.');
  } else {
    const live = successful(await readCoordSnapshot(db, now), 'D1 pre-rollback readback');
    requireCheck(live.lease === null, 'Rollback requires D1 collector leases to be drained');
    const snapshot = live.authorityMode === 'LEGACY_GITHUB'
      ? live
      : successful(await executeCutoverActionD1(db, { action: 'rollback', cutoverId }, now), 'D1 rollback').exportState;
    await verifySource();
    await writeLegacy(archive, legacy.sha, restoredState(original, snapshot, legacy.state.lease_epoch, fence.source_sha));
    console.log('D1 rollback and legacy CAS readback verified. Collection workflows remain disabled.');
  }
}

async function main() {
  const mode = process.argv[2];
  const account = process.env.CLOUDFLARE_ACCOUNT_ID;
  const token = process.env.CLOUDFLARE_API_TOKEN;
  requireCheck(['rehearsal', 'activate', 'rollback'].includes(mode) && token && /^[a-f0-9]{32}$/i.test(account),
    'Missing authorized mode or Cloudflare credentials');
  const cf = cloudflare(account, token);
  const identity = await cf('');
  requireCheck(identity.id === account, 'Cloudflare account identity mismatch');
  const databases = await cf('/d1/database?per_page=20');
  requireCheck(Array.isArray(databases) && databases.length <= 10, 'Free D1 inventory is unverified');
  const target = databases.filter(row => row.name === databaseName);
  requireCheck(target.length === 1 && /^[a-f0-9-]{36}$/i.test(target[0].uuid), 'Project D1 database is unavailable');
  const migrations = await migrationDefinitions();
  const db = database(cf, target[0].uuid);
  const ledger = await db.prepare('SELECT version, checksum_sha256 FROM schema_migrations ORDER BY version').all();
  const expected = await Promise.all(migrations.map(async migration => ({
    version: migration.version,
    checksum_sha256: Buffer.from(await crypto.subtle.digest('SHA-256', Buffer.from(migration.sql))).toString('hex'),
  })));
  requireCheck(isDeepStrictEqual(ledger.results, expected), 'Project D1 migration ledger does not match the reviewed SQL');
  if (mode === 'rehearsal') {
    const run = process.env.GITHUB_RUN_ID;
    requireCheck(/^\d+$/.test(run) && databases.length < 10, 'Disposable D1 headroom or job identity unavailable');
    const name = 'psx-m3-02-drill-' + run;
    requireCheck(!databases.some(row => row.name === name), 'Disposable database already exists');
    const scratch = await cf('/d1/database', 'POST', { name });
    requireCheck(scratch.name === name && /^[a-f0-9-]{36}$/i.test(scratch.uuid) &&
      scratch.uuid !== target[0].uuid, 'Disposable database identity is unverified');
    try {
      await rehearsal(cf, scratch.uuid, migrations);
    } finally {
      await cf('/d1/database/' + scratch.uuid, 'DELETE');
      console.log('Removed the disposable synthetic database.');
    }
  } else {
    requireCheck(process.env.GITHUB_TOKEN && process.env.DATA_REPO_TOKEN, 'Missing scoped GitHub authorization');
    const github = (path) => request('https://api.github.com', path, process.env.GITHUB_TOKEN);
    const archive = (path, method, body) => request('https://api.github.com', path, process.env.DATA_REPO_TOKEN, method, body);
    if (mode === 'activate') {
      const sha = process.env.GITHUB_SHA;
      const branch = 'autodev/m3-02-cutover-rehearsal';
      requireCheck(/^[a-f0-9]{40}$/.test(sha), 'Reviewed workflow commit is unavailable');
      const runs = await github(appRepo + '/actions/workflows/m3-02-storage-verification.yml/runs?head_sha=' +
        sha + '&branch=' + encodeURIComponent(branch) + '&status=success');
      requireCheck(runs.workflow_runs?.some(run => run.head_sha === sha && run.head_branch === branch &&
        run.conclusion === 'success'), 'Hosted rehearsal has not passed on this exact commit');
    }
    await production(db, mode, github, archive);
  }
}

export { production };

if (import.meta.main) {
  main().catch(error => {
    console.error(error instanceof CutoverError ? error.message : 'Cutover failed during a provider or format operation.');
    process.exitCode = 1;
  });
}
