import assert from 'node:assert/strict';
import { test } from 'node:test';
import { production } from './cutover.mjs';
import { createSqliteD1 } from '../src/__tests__/sqlite_d1.ts';

test('fences the source, verifies immutable provenance and resumes a restored rollback', async (t) => {
  t.mock.method(console, 'log', () => {});
  const { db, close } = createSqliteD1();
  t.after(close);
  const source = {
    lease: null, lease_epoch: 4, cooldown_until: null,
    history: [{
      timestamp: new Date(Date.now() - 5_000).toISOString(), request_id: 'old-request',
      runner_id: 'old-runner', endpoint: '/fixture', status: 'RESERVED',
    }],
    snapshot_hashes: { fixture: 'original' }, semantic_hashes: {}, pending_cycles: {},
  };
  const originalSha = 'a'.repeat(40);
  const envelope = (sha, state) => {
    const bytes = Buffer.from(JSON.stringify(state));
    return { type: 'file', encoding: 'base64', size: bytes.length, sha, content: bytes.toString('base64') };
  };
  let current = envelope(originalSha, source);
  let enabled = true;
  let writes = 0;
  let loseRollbackRead = false;
  async function github(path) {
    return path.includes('/runs?') ? { total_count: 0 } : { state: enabled ? 'active' : 'disabled_manually' };
  }
  async function archive(path, method, body) {
    if (path.endsWith('/psx-research-data')) return { private: true, default_branch: 'main' };
    if (path.endsWith('/git/blobs/' + originalSha)) return envelope(originalSha, source);
    assert.match(path, /\/contents\/state\/budget_and_lease\.json$/);
    if (method === 'PUT') {
      assert.equal(body.sha, current.sha);
      const next = JSON.parse(Buffer.from(body.content, 'base64').toString());
      current = envelope(String(++writes).padStart(40, '0'), next);
      if (next.cutover_rollback) loseRollbackRead = true;
      return { content: { sha: current.sha } };
    }
    if (loseRollbackRead) {
      loseRollbackRead = false;
      throw new Error('simulated lost rollback readback');
    }
    return current;
  }
  const mode = async () => (await db.prepare('SELECT authority_mode FROM coordination_state').first()).authority_mode;
  await assert.rejects(production(db, 'activate', github, archive), /not disabled/);
  assert.equal(writes, 0);
  enabled = false;
  await production(db, 'activate', github, archive);
  assert.equal(await mode(), 'D1_ACTIVE');
  const fenced = current;
  const fencedState = JSON.parse(Buffer.from(fenced.content, 'base64').toString());
  assert.equal(fencedState.lease.epoch, 5);
  current = envelope('b'.repeat(40), { ...fencedState, snapshot_hashes: { fixture: 'changed after freeze' } });
  await assert.rejects(production(db, 'activate', github, archive), /does not match the original source blob/);
  current = fenced;
  await production(db, 'activate', github, archive);
  assert.equal(writes, 1);
  await assert.rejects(production(db, 'rollback', github, archive), /simulated lost rollback readback/);
  assert.equal(await mode(), 'ROLLED_BACK');
  await production(db, 'rollback', github, archive);
  assert.equal(writes, 2);
  const restored = JSON.parse(Buffer.from(current.content, 'base64').toString());
  assert.equal(restored.lease, null);
  assert.equal(restored.lease_epoch, 5);
  assert.equal(restored.history.length, 1);
});
