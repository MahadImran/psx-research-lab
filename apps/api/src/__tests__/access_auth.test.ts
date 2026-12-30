import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import app from '../index';
import {
  clearJwksCacheForTests,
  normalizeAccessIssuer,
  parseAllowedHosts,
  parseAllowedOrigins,
  resolveCallerIdentity,
  verifyAccessJwt,
  verifyAllowedHost,
  type AccessEnv,
} from '../middleware/auth';
import { createSqliteD1, createMockKV, signIngestRequest, type SqliteD1Handle } from './sqlite_d1';

const TEAM_DOMAIN = 'psx-test-team.cloudflareaccess.com';
const ISSUER = `https://${TEAM_DOMAIN}`;
const BROWSER_AUD = 'aud-browser-00112233445566778899';
const ADMIN_AUD = 'aud-admin-99887766554433221100';
const SERVICE_AUD = 'aud-service-aabbccddeeff00112233';
const BROWSER_EMAIL = 'viewer@example.com';
const ADMIN_EMAIL = 'admin@example.com';
const SERVICE_CLIENT_ID = 'svc-collector-id-1234.access';
const SERVICE_CLIENT_SECRET = 'svc-collector-secret-5678';
const HMAC_SECRET = 'm303-test-hmac-secret-at-least-32-bytes';
const ALLOWED_HOST = 'api.psx-staging.example';
const ALLOWED_ORIGIN = 'https://app.psx-staging.example';

function b64url(input: Uint8Array | string): string {
  const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : input;
  let binary = '';
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

async function generateRsaPair(kid: string) {
  const pair = await crypto.subtle.generateKey(
    {
      name: 'RSASSA-PKCS1-v1_5',
      modulusLength: 2048,
      publicExponent: new Uint8Array([1, 0, 1]),
      hash: 'SHA-256',
    },
    true,
    ['sign', 'verify']
  );
  const publicJwk = (await crypto.subtle.exportKey('jwk', pair.publicKey)) as JsonWebKey & {
    kid?: string;
    use?: string;
    alg?: string;
  };
  publicJwk.kid = kid;
  publicJwk.use = 'sig';
  publicJwk.alg = 'RS256';
  return { privateKey: pair.privateKey, publicJwk };
}

async function signJwt(
  privateKey: CryptoKey,
  header: Record<string, unknown>,
  payload: Record<string, unknown>
): Promise<string> {
  const headerB64 = b64url(JSON.stringify(header));
  const payloadB64 = b64url(JSON.stringify(payload));
  const input = new TextEncoder().encode(`${headerB64}.${payloadB64}`);
  const sig = new Uint8Array(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', privateKey, input));
  return `${headerB64}.${payloadB64}.${b64url(sig)}`;
}

describe('M3-03 Cloudflare Access JWT, Host Allowlist, Distinct Roles, CORS & Headers', () => {
  let primaryKey: Awaited<ReturnType<typeof generateRsaPair>>;
  let otherKey: Awaited<ReturnType<typeof generateRsaPair>>;
  const openHandles: SqliteD1Handle[] = [];

  beforeAll(async () => {
    primaryKey = await generateRsaPair('kid-primary-1');
    otherKey = await generateRsaPair('kid-other-2');
  });

  beforeEach(() => {
    clearJwksCacheForTests();
    vi.stubGlobal('fetch', async (url: RequestInfo | URL) => {
      if (String(url) === `${ISSUER}/cdn-cgi/access/certs`) {
        return new Response(JSON.stringify({ keys: [primaryKey.publicJwk] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('Not Found', { status: 404 });
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    while (openHandles.length > 0) {
      openHandles.pop()?.close();
    }
  });

  function makeEnv(overrides: Partial<AccessEnv & { DB?: D1Database; KV?: KVNamespace }> = {}) {
    return {
      REQUIRE_ACCESS: 'true',
      ALLOWED_HOSTS: ALLOWED_HOST,
      ALLOWED_ORIGINS: ALLOWED_ORIGIN,
      ACCESS_TEAM_DOMAIN: TEAM_DOMAIN,
      ACCESS_BROWSER_AUD: BROWSER_AUD,
      ACCESS_ADMIN_AUD: ADMIN_AUD,
      ACCESS_SERVICE_AUD: SERVICE_AUD,
      ACCESS_BROWSER_EMAILS: BROWSER_EMAIL,
      ACCESS_ADMIN_EMAILS: ADMIN_EMAIL,
      CLOUDFLARE_CLIENT_ID: SERVICE_CLIENT_ID,
      CLOUDFLARE_CLIENT_SECRET: SERVICE_CLIENT_SECRET,
      INGEST_HMAC_SECRET: HMAC_SECRET,
      ...overrides,
    };
  }

  async function makeRoleJwt(
    role: 'browser' | 'admin' | 'service',
    payloadOverrides: Record<string, unknown> = {},
    key = primaryKey,
    headerOverrides: Record<string, unknown> = {}
  ) {
    const now = Math.floor(Date.now() / 1000);
    const basePayload =
      role === 'service'
        ? {
            iss: ISSUER,
            aud: [SERVICE_AUD],
            iat: now - 5,
            nbf: now - 5,
            exp: now + 300,
            common_name: SERVICE_CLIENT_ID,
          }
        : {
            iss: ISSUER,
            aud: [role === 'admin' ? ADMIN_AUD : BROWSER_AUD],
            iat: now - 5,
            nbf: now - 5,
            exp: now + 300,
            sub: role === 'admin' ? 'sub-admin-1' : 'sub-browser-1',
            email: role === 'admin' ? ADMIN_EMAIL : BROWSER_EMAIL,
          };
    return signJwt(
      key.privateKey,
      { alg: 'RS256', typ: 'JWT', kid: key.publicJwk.kid, ...headerOverrides },
      { ...basePayload, ...payloadOverrides }
    );
  }

  it('validates ACCESS_TEAM_DOMAIN, ALLOWED_HOSTS, and ALLOWED_ORIGINS strictly', () => {
    expect(normalizeAccessIssuer(TEAM_DOMAIN)).toBe(ISSUER);
    expect(normalizeAccessIssuer(`https://${TEAM_DOMAIN}/`)).toBe(ISSUER);
    expect(normalizeAccessIssuer('https://evil.example.com')).toBeNull();
    expect(normalizeAccessIssuer(`https://${TEAM_DOMAIN}/extra`)).toBeNull();
    expect(normalizeAccessIssuer('https://*.cloudflareaccess.com')).toBeNull();

    expect(parseAllowedHosts('API.Example.com, *.bad.example, bad/path, bad:8080, trailing., ok.example')).toEqual([
      'api.example.com',
      'ok.example',
    ]);
    expect(
      parseAllowedOrigins('*, https://good.example, http://insecure.example, https://path.example/x, https://slash.example/')
    ).toEqual(['https://good.example']);
  });

  it('blocks alternate hosts, preview workers.dev URLs, and missing ALLOWED_HOSTS on non-loopback', () => {
    const env = { ALLOWED_HOSTS: ALLOWED_HOST, REQUIRE_ACCESS: 'true' };
    expect(verifyAllowedHost(new Request(`https://${ALLOWED_HOST}/v1/health`), env).valid).toBe(true);
    expect(verifyAllowedHost(new Request('https://evil.example/v1/health'), env).valid).toBe(false);
    expect(verifyAllowedHost(new Request(`https://${ALLOWED_HOST}./v1/health`), env).valid).toBe(false);

    // Preview/version workers.dev URLs denied even if listed in ALLOWED_HOSTS
    expect(
      verifyAllowedHost(new Request('https://abcdef12-psx-research-lab-api.acct.workers.dev/v1/health'), {
        ALLOWED_HOSTS: 'abcdef12-psx-research-lab-api.acct.workers.dev',
      }).valid
    ).toBe(false);
    expect(
      verifyAllowedHost(new Request('https://preview.psx-research-lab-api.acct.workers.dev/v1/health'), {
        ALLOWED_HOSTS: 'preview.psx-research-lab-api.acct.workers.dev',
      }).valid
    ).toBe(false);

    // Non-loopback HTTP and non-standard ports rejected even when host is allowlisted
    expect(verifyAllowedHost(new Request(`http://${ALLOWED_HOST}/v1/health`), env).valid).toBe(false);
    expect(verifyAllowedHost(new Request(`https://${ALLOWED_HOST}:8443/v1/health`), env).valid).toBe(false);

    // Missing ALLOWED_HOSTS fails closed on non-loopback or when REQUIRE_ACCESS=true
    expect(verifyAllowedHost(new Request('https://api.example.com/v1/health'), {}).valid).toBe(false);
    expect(verifyAllowedHost(new Request('http://localhost/v1/health'), { REQUIRE_ACCESS: 'true' }).valid).toBe(false);
  });

  it('verifies valid RS256 Access JWT and rejects issuer, audience, exp, nbf, iat, alg, and signature tampering', async () => {
    const now = Math.floor(Date.now() / 1000);
    const validJwt = await makeRoleJwt('browser', { iat: now - 10, nbf: now - 10, exp: now + 300 });
    const ok = await verifyAccessJwt(validJwt, {
      teamDomain: TEAM_DOMAIN,
      expectedAudiences: [BROWSER_AUD],
      nowSec: now,
      staticJwks: [primaryKey.publicJwk],
    });
    expect(ok.valid).toBe(true);
    expect(ok.claims?.email).toBe(BROWSER_EMAIL);

    const wrongIss = await makeRoleJwt('browser', { iss: 'https://other-team.cloudflareaccess.com', exp: now + 300 });
    expect(
      (
        await verifyAccessJwt(wrongIss, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const wrongAud = await makeRoleJwt('browser', { aud: [ADMIN_AUD], exp: now + 300 });
    expect(
      (
        await verifyAccessJwt(wrongAud, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const expired = await makeRoleJwt('browser', { iat: now - 600, exp: now - 120 });
    expect(
      (
        await verifyAccessJwt(expired, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const notYetValid = await makeRoleJwt('browser', { nbf: now + 120, exp: now + 300 });
    expect(
      (
        await verifyAccessJwt(notYetValid, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const wrongKey = await makeRoleJwt('browser', { exp: now + 300 }, otherKey);
    expect(
      (
        await verifyAccessJwt(wrongKey, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const algNone = `${b64url(JSON.stringify({ alg: 'none', kid: primaryKey.publicJwk.kid }))}.${b64url(
      JSON.stringify({ iss: ISSUER, aud: [BROWSER_AUD], exp: now + 300, email: BROWSER_EMAIL })
    )}.unsigned`;
    expect(
      (
        await verifyAccessJwt(algNone, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const algHs256 = await makeRoleJwt('browser', { exp: now + 300 }, primaryKey, { alg: 'HS256' });
    expect(
      (
        await verifyAccessJwt(algHs256, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const futureIat = await makeRoleJwt('browser', { iat: now + 120, nbf: now - 5, exp: now + 300 });
    expect(
      (
        await verifyAccessJwt(futureIat, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const missingExp = await makeRoleJwt('browser', { exp: undefined });
    expect(
      (
        await verifyAccessJwt(missingExp, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const withCrit = await makeRoleJwt('browser', { exp: now + 300 }, primaryKey, { crit: ['exp'] });
    expect(
      (
        await verifyAccessJwt(withCrit, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const malformedAud = await makeRoleJwt('browser', { aud: [BROWSER_AUD, 123], exp: now + 300 });
    expect(
      (
        await verifyAccessJwt(malformedAud, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const unknownKid = await makeRoleJwt('browser', { exp: now + 300 }, primaryKey, { kid: 'unknown-kid' });
    expect(
      (
        await verifyAccessJwt(unknownKid, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [primaryKey.publicJwk],
        })
      ).valid
    ).toBe(false);

    const wrongJwkUse = { ...primaryKey.publicJwk, use: 'enc' };
    expect(
      (
        await verifyAccessJwt(validJwt, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [wrongJwkUse],
        })
      ).valid
    ).toBe(false);

    const wrongJwkAlg = { ...primaryKey.publicJwk, alg: 'RS384' };
    expect(
      (
        await verifyAccessJwt(validJwt, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now,
          staticJwks: [wrongJwkAlg],
        })
      ).valid
    ).toBe(false);
  });

  it('enforces JWKS refresh cooldown during transient 503/bad responses while preserving fresh cache', async () => {
    const now = Math.floor(Date.now() / 1000);
    let fetchCount = 0;
    vi.stubGlobal('fetch', async () => {
      fetchCount += 1;
      if (fetchCount === 1) {
        return new Response(JSON.stringify({ keys: [primaryKey.publicJwk] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('Service Unavailable', { status: 503 });
    });

    const validJwt = await makeRoleJwt('browser', { iat: now - 5, nbf: now - 5, exp: now + 300 });
    const unknownKidJwt = await makeRoleJwt('browser', { iat: now - 5, nbf: now - 5, exp: now + 300 }, primaryKey, {
      kid: 'kid-rotated-unknown',
    });

    // Warm cache
    expect(
      (await verifyAccessJwt(validJwt, { teamDomain: TEAM_DOMAIN, expectedAudiences: [BROWSER_AUD], nowSec: now }))
        .valid
    ).toBe(true);
    expect(fetchCount).toBe(1);

    // First unknown kid after initial cooldown window triggers refresh (503) and updates cooldown timestamp
    expect(
      (
        await verifyAccessJwt(unknownKidJwt, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now + 35,
        })
      ).valid
    ).toBe(false);
    expect(fetchCount).toBe(2);

    // Repeated unknown kid within 30s cooldown does NOT hammer certs endpoint
    expect(
      (
        await verifyAccessJwt(unknownKidJwt, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now + 40,
        })
      ).valid
    ).toBe(false);
    expect(fetchCount).toBe(2);

    // Valid cached key still works during outage within TTL
    expect(
      (
        await verifyAccessJwt(validJwt, {
          teamDomain: TEAM_DOMAIN,
          expectedAudiences: [BROWSER_AUD],
          nowSec: now + 42,
        })
      ).valid
    ).toBe(true);
    expect(fetchCount).toBe(2);
  });

  it('fails closed on partial Access JWT config for service-token identity (Finding 1 regression)', async () => {
    const h = createSqliteD1();
    openHandles.push(h);
    const bareServiceHeaders = {
      'CF-Access-Client-Id': SERVICE_CLIENT_ID,
      'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
      'Content-Type': 'application/json',
    };

    const cases: Array<Partial<AccessEnv>> = [
      { ACCESS_TEAM_DOMAIN: TEAM_DOMAIN, ACCESS_SERVICE_AUD: undefined, ACCESS_AUD: undefined },
      { ACCESS_TEAM_DOMAIN: undefined, ACCESS_SERVICE_AUD: SERVICE_AUD },
      { ACCESS_TEAM_DOMAIN: undefined, ACCESS_SERVICE_AUD: undefined, ACCESS_AUD: undefined },
    ];

    for (const override of cases) {
      const env = makeEnv({ DB: h.db, KV: createMockKV(), ...override });
      const res = await app.request(
        `https://${ALLOWED_HOST}/v1/admin/coord/state`,
        { method: 'POST', headers: bareServiceHeaders, body: '{}' },
        env
      );
      expect(res.status).toBe(403);
    }

    // Empty-string service header alongside valid browser JWT must be rejected as mixed credentials
    const browserJwt = await makeRoleJwt('browser');
    const mixedEmpty = await resolveCallerIdentity(
      new Request(`https://${ALLOWED_HOST}/v1/health`, {
        headers: { 'CF-Access-Client-Id': '', 'Cf-Access-Jwt-Assertion': browserJwt },
      }),
      makeEnv(),
      ['browser', 'admin', 'service']
    );
    expect(mixedEmpty.valid).toBe(false);
  });

  it('fails closed when JWKS endpoint is unavailable', async () => {
    vi.stubGlobal('fetch', async () => new Response('Unavailable', { status: 503 }));
    const jwt = await makeRoleJwt('browser');
    const res = await verifyAccessJwt(jwt, {
      teamDomain: TEAM_DOMAIN,
      expectedAudiences: [BROWSER_AUD],
      bypassCache: true,
    });
    expect(res.valid).toBe(false);
    expect(res.reason).toContain('fail closed');
  });

  it('enforces distinct browser, admin, and service identities across all routes', async () => {
    const h = createSqliteD1();
    openHandles.push(h);
    const env = makeEnv({ DB: h.db, KV: createMockKV() });

    const browserJwt = await makeRoleJwt('browser');
    const adminJwt = await makeRoleJwt('admin');
    const serviceJwt = await makeRoleJwt('service');
    const wrongServiceJwt = await makeRoleJwt('service', { common_name: 'other-service.access' });

    // 1. Unauthenticated caller denied on ALL routes including read & unknown paths
    for (const p of ['/v1/health', '/v1/symbols', '/v1/data/manifest', '/v1/admin/identity', '/v1/nonexistent']) {
      const r = await app.request(`https://${ALLOWED_HOST}${p}`, {}, env);
      expect(r.status).toBe(403);
    }

    // 2. Non-loopback host with empty env fails closed
    const emptyEnvRes = await app.request('https://unconfigured.example/v1/health', {}, {});
    expect(emptyEnvRes.status).toBe(403);

    // 3. Browser JWT: read routes allowed, ALL admin routes denied
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/health`, {
          headers: { 'Cf-Access-Jwt-Assertion': browserJwt },
        }, env)
      ).status
    ).toBe(200);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/symbols`, {
          headers: { 'Cf-Access-Jwt-Assertion': browserJwt },
        }, env)
      ).status
    ).toBe(200);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/identity`, {
          headers: { 'Cf-Access-Jwt-Assertion': browserJwt },
        }, env)
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, {
          method: 'POST',
          headers: { 'Cf-Access-Jwt-Assertion': browserJwt, 'Content-Type': 'application/json' },
          body: '{}',
        }, env)
      ).status
    ).toBe(403);

    // 4. Admin JWT: read routes + /v1/admin/identity allowed, collector machine routes denied
    const adminIdRes = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/identity`,
      { headers: { 'Cf-Access-Jwt-Assertion': adminJwt } },
      env
    );
    expect(adminIdRes.status).toBe(200);
    expect(await adminIdRes.json()).toEqual({
      authenticated: true,
      role: 'admin',
      authMethod: 'access_jwt',
    });
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/health`, {
          headers: { 'Cf-Access-Jwt-Assertion': adminJwt },
        }, env)
      ).status
    ).toBe(200);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, {
          method: 'POST',
          headers: { 'Cf-Access-Jwt-Assertion': adminJwt, 'Content-Type': 'application/json' },
          body: '{}',
        }, env)
      ).status
    ).toBe(403);

    // 5. Service identity: requires matching edge JWT on non-loopback when configured; denied on human/admin routes
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/health`, {
          headers: {
            'CF-Access-Client-Id': SERVICE_CLIENT_ID,
            'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
          },
        }, env)
      ).status
    ).toBe(403);

    const svcHeaders = {
      'CF-Access-Client-Id': SERVICE_CLIENT_ID,
      'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
      'Cf-Access-Jwt-Assertion': serviceJwt,
    };
    expect((await app.request(`https://${ALLOWED_HOST}/v1/health`, { headers: svcHeaders }, env)).status).toBe(200);
    expect((await app.request(`https://${ALLOWED_HOST}/v1/admin/identity`, { headers: svcHeaders }, env)).status).toBe(403);
    expect((await app.request(`https://${ALLOWED_HOST}/v1/symbols`, { headers: svcHeaders }, env)).status).toBe(403);

    // 6. Mixed credentials and mismatched service common_name rejected
    expect(
      (
        await resolveCallerIdentity(
          new Request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, {
            headers: {
              'CF-Access-Client-Id': SERVICE_CLIENT_ID,
              'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
              'Cf-Access-Jwt-Assertion': browserJwt,
            },
          }),
          env,
          ['service']
        )
      ).valid
    ).toBe(false);
    expect(
      (
        await resolveCallerIdentity(
          new Request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, {
            headers: {
              'CF-Access-Client-Id': SERVICE_CLIENT_ID,
              'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
              'Cf-Access-Jwt-Assertion': wrongServiceJwt,
            },
          }),
          env,
          ['service']
        )
      ).valid
    ).toBe(false);

    // 7. Service identity + valid HMAC v2 passes /v1/admin/coord/state; missing HMAC returns 401
    const noHmac = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/coord/state`,
      { method: 'POST', headers: { ...svcHeaders, 'Content-Type': 'application/json' }, body: '{}' },
      env
    );
    expect(noHmac.status).toBe(401);

    const ts = Math.floor(Date.now() / 1000);
    const nonce = 'm303_svc_valid_nonce_001';
    const body = JSON.stringify({ timestamp: ts, nonce });
    const { signature, bodySha256 } = await signIngestRequest({
      secret: HMAC_SECRET,
      method: 'POST',
      path: '/v1/admin/coord/state',
      timestamp: ts,
      nonce,
      body,
    });
    const signedCoord = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/coord/state`,
      {
        method: 'POST',
        headers: {
          ...svcHeaders,
          'Content-Type': 'application/json',
          'X-Ingest-Signature': signature,
          'X-Ingest-Timestamp': String(ts),
          'X-Ingest-Nonce': nonce,
          'X-Ingest-Body-SHA256': bodySha256,
        },
        body,
      },
      env
    );
    expect(signedCoord.status).toBe(200);

    // 8. End-to-end POST /v1/admin/ingest role separation, HMAC, and nonce replay
    const ingestTs = Math.floor(Date.now() / 1000);
    const ingestNonce = 'm303_ingest_nonce_001';
    const ingestBody = JSON.stringify({
      manifest: {
        manifestVersion: '1.0.0',
        generatedAtUtc: new Date().toISOString(),
        tradingDate: '2026-10-30',
        source: 'psx-dps',
        totalBars: 0,
        totalSnapshots: 0,
        totalIndices: 0,
        payloadSha256: 'a'.repeat(64),
      },
      bars: [],
      indices: [],
      collectorRunId: 'm303-ingest-check',
      timestamp: ingestTs,
      nonce: ingestNonce,
    });
    const ingestSig = await signIngestRequest({
      secret: HMAC_SECRET,
      method: 'POST',
      path: '/v1/admin/ingest',
      timestamp: ingestTs,
      nonce: ingestNonce,
      body: ingestBody,
    });

    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/ingest`, {
          method: 'POST',
          headers: { 'Cf-Access-Jwt-Assertion': browserJwt, 'Content-Type': 'application/json' },
          body: ingestBody,
        }, env)
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/ingest`, {
          method: 'POST',
          headers: { 'Cf-Access-Jwt-Assertion': adminJwt, 'Content-Type': 'application/json' },
          body: ingestBody,
        }, env)
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/ingest`, {
          method: 'POST',
          headers: {
            'CF-Access-Client-Id': SERVICE_CLIENT_ID,
            'CF-Access-Client-Secret': SERVICE_CLIENT_SECRET,
            'Content-Type': 'application/json',
          },
          body: ingestBody,
        }, env)
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(`https://${ALLOWED_HOST}/v1/admin/ingest`, {
          method: 'POST',
          headers: { ...svcHeaders, 'Content-Type': 'application/json' },
          body: ingestBody,
        }, env)
      ).status
    ).toBe(401);

    const signedIngestHeaders = {
      ...svcHeaders,
      'Content-Type': 'application/json',
      'X-Ingest-Signature': ingestSig.signature,
      'X-Ingest-Timestamp': String(ingestTs),
      'X-Ingest-Nonce': ingestNonce,
      'X-Ingest-Body-SHA256': ingestSig.bodySha256,
    };
    const ingestOk = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/ingest`,
      { method: 'POST', headers: signedIngestHeaders, body: ingestBody },
      env
    );
    expect(ingestOk.status).toBe(200);
    const ingestReplay = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/ingest`,
      { method: 'POST', headers: signedIngestHeaders, body: ingestBody },
      env
    );
    expect(ingestReplay.status).toBe(401);
  });

  it('denies alternate hosts and enforces strict CORS and security headers', async () => {
    const env = makeEnv();
    const browserJwt = await makeRoleJwt('browser');

    // Alternate host rejected even with valid JWT
    const altHost = await app.request('https://alternate.example/v1/health', {
      headers: { 'Cf-Access-Jwt-Assertion': browserJwt },
    }, env);
    expect(altHost.status).toBe(403);

    // Allowed origin receives exact echo (never wildcard *) and hardened security headers
    const okRes = await app.request(`https://${ALLOWED_HOST}/v1/health`, {
      headers: { 'Cf-Access-Jwt-Assertion': browserJwt, Origin: ALLOWED_ORIGIN },
    }, env);
    expect(okRes.status).toBe(200);
    expect(okRes.headers.get('Access-Control-Allow-Origin')).toBe(ALLOWED_ORIGIN);
    expect(okRes.headers.get('Vary')).toContain('Origin');
    expect(okRes.headers.get('Access-Control-Allow-Headers')).not.toContain('CF-Access-Client-Id');
    expect(okRes.headers.get('Access-Control-Allow-Headers')).not.toContain('CF-Access-Client-Secret');
    expect(okRes.headers.get('Content-Security-Policy')).toBe("default-src 'none'; frame-ancestors 'none'");
    expect(okRes.headers.get('Cache-Control')).toBe('no-store');
    expect(okRes.headers.get('Strict-Transport-Security')).toContain('max-age=31536000');
    expect(okRes.headers.get('X-Content-Type-Options')).toBe('nosniff');
    expect(okRes.headers.get('X-Frame-Options')).toBe('DENY');

    // Unlisted origin gets no CORS header and preflight 403
    const badOrigin = await app.request(`https://${ALLOWED_HOST}/v1/health`, {
      headers: { 'Cf-Access-Jwt-Assertion': browserJwt, Origin: 'https://evil.example' },
    }, env);
    expect(badOrigin.headers.get('Access-Control-Allow-Origin')).toBeNull();

    const badPreflight = await app.request(`https://${ALLOWED_HOST}/v1/health`, {
      method: 'OPTIONS',
      headers: { Origin: 'https://evil.example' },
    }, env);
    expect(badPreflight.status).toBe(403);

    const adminPreflight = await app.request(`https://${ALLOWED_HOST}/v1/admin/ingest`, {
      method: 'OPTIONS',
      headers: { Origin: ALLOWED_ORIGIN },
    }, env);
    expect(adminPreflight.status).toBe(403);
    expect(adminPreflight.headers.get('Access-Control-Allow-Origin')).toBeNull();
  });

  it('accepts Cloudflare Access edge-stripped service JWT (common_name only) on service routes and denies privilege escalation', async () => {
    const h = createSqliteD1();
    openHandles.push(h);
    // Simulate shared Admin/Service Access App AUD matching live Cloudflare Access topology
    const sharedEnv = makeEnv({
      DB: h.db,
      KV: createMockKV(),
      ACCESS_SERVICE_AUD: ADMIN_AUD,
    });

    const serviceJwtSharedAud = await makeRoleJwt('service', {
      aud: [ADMIN_AUD],
      common_name: SERVICE_CLIENT_ID,
      service_token_status: true,
    });
    const wrongServiceJwt = await makeRoleJwt('service', {
      aud: [ADMIN_AUD],
      common_name: 'attacker-token.access',
      service_token_status: true,
    });
    const disabledServiceJwt = await makeRoleJwt('service', {
      aud: [ADMIN_AUD],
      common_name: SERVICE_CLIENT_ID,
      service_token_status: false,
    });
    const adminJwt = await makeRoleJwt('admin');

    // 1. Edge-stripped service JWT without HMAC reaches HMAC gate (401) on /v1/admin/coord/state
    const noHmac = await app.request(
      `https://${ALLOWED_HOST}/v1/admin/coord/state`,
      {
        method: 'POST',
        headers: { 'Cf-Access-Jwt-Assertion': serviceJwtSharedAud, 'Content-Type': 'application/json' },
        body: '{}',
      },
      sharedEnv
    );
    expect(noHmac.status).toBe(401);

    // 2. Edge-stripped service JWT with valid HMAC v2 + fresh nonce returns 200 and replay returns 401
    const ts = Math.floor(Date.now() / 1000);
    const nonce = 'm303_edge_stripped_001';
    const body = JSON.stringify({ timestamp: ts, nonce });
    const sig = await signIngestRequest({
      secret: HMAC_SECRET,
      method: 'POST',
      path: '/v1/admin/coord/state',
      timestamp: ts,
      nonce,
      body,
    });
    const signedReq = {
      method: 'POST',
      headers: {
        'Cf-Access-Jwt-Assertion': serviceJwtSharedAud,
        'Content-Type': 'application/json',
        'X-Ingest-Signature': sig.signature,
        'X-Ingest-Timestamp': String(ts),
        'X-Ingest-Nonce': nonce,
        'X-Ingest-Body-SHA256': sig.bodySha256,
      },
      body,
    };
    expect((await app.request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, signedReq, sharedEnv)).status).toBe(200);
    expect((await app.request(`https://${ALLOWED_HOST}/v1/admin/coord/state`, signedReq, sharedEnv)).status).toBe(401);

    // 3. Shared AUD fallthrough on mixed-role read endpoint (/v1/health) succeeds for service JWT
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/health`,
          { headers: { 'Cf-Access-Jwt-Assertion': serviceJwtSharedAud } },
          sharedEnv
        )
      ).status
    ).toBe(200);

    // 4. Service JWT is STILL strictly denied on human admin & browser-only routes
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/admin/identity`,
          { headers: { 'Cf-Access-Jwt-Assertion': serviceJwtSharedAud } },
          sharedEnv
        )
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/symbols`,
          { headers: { 'Cf-Access-Jwt-Assertion': serviceJwtSharedAud } },
          sharedEnv
        )
      ).status
    ).toBe(403);

    // 5. Human admin JWT sharing AUD is STILL strictly denied on service-only routes
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/admin/coord/state`,
          {
            method: 'POST',
            headers: { 'Cf-Access-Jwt-Assertion': adminJwt, 'Content-Type': 'application/json' },
            body: '{}',
          },
          sharedEnv
        )
      ).status
    ).toBe(403);

    // 6. Wrong common_name or service_token_status=false rejected
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/admin/coord/state`,
          {
            method: 'POST',
            headers: { 'Cf-Access-Jwt-Assertion': wrongServiceJwt, 'Content-Type': 'application/json' },
            body: '{}',
          },
          sharedEnv
        )
      ).status
    ).toBe(403);
    expect(
      (
        await app.request(
          `https://${ALLOWED_HOST}/v1/admin/coord/state`,
          {
            method: 'POST',
            headers: { 'Cf-Access-Jwt-Assertion': disabledServiceJwt, 'Content-Type': 'application/json' },
            body: '{}',
          },
          sharedEnv
        )
      ).status
    ).toBe(403);
  });
});
