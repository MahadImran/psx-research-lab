// Read-only Cloudflare Access, Zone, and Worker capability probe for M3-03.
// Prints strictly sanitized status labels, counts, and booleans (never secrets, IDs, emails, or hostnames).

const WORKER_NAME = 'psx-research-lab-api';
const D1_NAME = 'psx-research-d1';
const KV_TITLE = 'psx-research-kv';

function classifyStatus(status) {
  if (status >= 200 && status < 300) return 'OK';
  if (status === 401) return 'HTTP_401';
  if (status === 403) return 'HTTP_403';
  if (status === 404) return 'HTTP_404';
  return `HTTP_${status}`;
}

async function cfGet(origin, token, path) {
  const res = await fetch(`${origin}${path}`, {
    method: 'GET',
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/json',
    },
    redirect: 'error',
    signal: AbortSignal.timeout(12_000),
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  return { ok: res.ok && body?.success === true, status: res.status, result: body?.result ?? null, errors: body?.errors ?? [] };
}

async function main() {
  const mode = process.argv[2] || 'probe';
  if (mode !== 'probe') {
    console.error('Unsupported mode');
    process.exitCode = 1;
    return;
  }

  const accountId = process.env.CLOUDFLARE_ACCOUNT_ID || '';
  const apiToken = process.env.CLOUDFLARE_API_TOKEN || '';
  const clientId = process.env.CLOUDFLARE_CLIENT_ID || '';
  const clientSecret = process.env.CLOUDFLARE_CLIENT_SECRET || '';
  const hmacSecret = process.env.INGEST_HMAC_SECRET || '';

  if (!/^[a-f0-9]{32}$/i.test(accountId) || !apiToken) {
    console.error('Missing or malformed Cloudflare deploy credentials');
    process.exitCode = 1;
    return;
  }

  console.log(JSON.stringify({
    secrets_present: {
      CLOUDFLARE_ACCOUNT_ID: true,
      CLOUDFLARE_API_TOKEN: true,
      CLOUDFLARE_CLIENT_ID: clientId.length > 0,
      CLOUDFLARE_CLIENT_SECRET: clientSecret.length > 0,
      INGEST_HMAC_SECRET_LEN_OK: hmacSecret.length >= 32,
    },
  }));

  const acctOrigin = `https://api.cloudflare.com/client/v4/accounts/${accountId}`;
  const v4Origin = 'https://api.cloudflare.com/client/v4';

  const account = await cfGet(acctOrigin, apiToken, '');
  console.log(JSON.stringify({ check: 'account_identity', status: classifyStatus(account.status), id_match: account.ok && account.result?.id === accountId }));

  const d1 = await cfGet(acctOrigin, apiToken, '/d1/database?per_page=20');
  const d1Matches = Array.isArray(d1.result) ? d1.result.filter((r) => r?.name === D1_NAME).length : 0;
  console.log(JSON.stringify({ check: 'd1_inventory', status: classifyStatus(d1.status), count: Array.isArray(d1.result) ? d1.result.length : null, project_match_count: d1Matches }));

  const kv = await cfGet(acctOrigin, apiToken, '/storage/kv/namespaces?per_page=100');
  const kvMatches = Array.isArray(kv.result) ? kv.result.filter((r) => r?.title === KV_TITLE).length : 0;
  console.log(JSON.stringify({ check: 'kv_inventory', status: classifyStatus(kv.status), count: Array.isArray(kv.result) ? kv.result.length : null, project_match_count: kvMatches }));

  const subdomain = await cfGet(acctOrigin, apiToken, '/workers/subdomain');
  console.log(JSON.stringify({
    check: 'workers_subdomain',
    status: classifyStatus(subdomain.status),
    configured: Boolean(subdomain.ok && typeof subdomain.result?.subdomain === 'string' && subdomain.result.subdomain.length > 0),
  }));

  const scripts = await cfGet(acctOrigin, apiToken, '/workers/scripts');
  const workerExists = Array.isArray(scripts.result) ? scripts.result.some((s) => s?.id === WORKER_NAME) : false;
  console.log(JSON.stringify({
    check: 'workers_scripts',
    status: classifyStatus(scripts.status),
    count: Array.isArray(scripts.result) ? scripts.result.length : null,
    target_worker_exists: workerExists,
  }));

  if (workerExists) {
    const workerSubdomain = await cfGet(acctOrigin, apiToken, `/workers/scripts/${WORKER_NAME}/subdomain`);
    console.log(JSON.stringify({
      check: 'target_worker_subdomain',
      status: classifyStatus(workerSubdomain.status),
      enabled: workerSubdomain.ok ? Boolean(workerSubdomain.result?.enabled) : null,
      previews_enabled: workerSubdomain.ok && typeof workerSubdomain.result?.previews_enabled === 'boolean' ? workerSubdomain.result.previews_enabled : null,
    }));
    const workerSecrets = await cfGet(acctOrigin, apiToken, `/workers/scripts/${WORKER_NAME}/secrets`);
    console.log(JSON.stringify({
      check: 'target_worker_secrets',
      status: classifyStatus(workerSecrets.status),
      count: Array.isArray(workerSecrets.result) ? workerSecrets.result.length : null,
    }));
    const workerDomains = await cfGet(acctOrigin, apiToken, `/workers/domains`);
    const targetDomains = Array.isArray(workerDomains.result)
      ? workerDomains.result.filter((d) => d?.service === WORKER_NAME).length
      : null;
    console.log(JSON.stringify({
      check: 'workers_custom_domains',
      status: classifyStatus(workerDomains.status),
      count: Array.isArray(workerDomains.result) ? workerDomains.result.length : null,
      target_worker_domains: targetDomains,
    }));
  } else {
    const workerDomains = await cfGet(acctOrigin, apiToken, '/workers/domains');
    console.log(JSON.stringify({
      check: 'workers_custom_domains',
      status: classifyStatus(workerDomains.status),
      count: Array.isArray(workerDomains.result) ? workerDomains.result.length : null,
    }));
  }

  const zones = await cfGet(v4Origin, apiToken, `/zones?account.id=${accountId}&per_page=20`);
  const activeZones = Array.isArray(zones.result) ? zones.result.filter((z) => z?.status === 'active').length : null;
  console.log(JSON.stringify({
    check: 'zones',
    status: classifyStatus(zones.status),
    count: Array.isArray(zones.result) ? zones.result.length : null,
    active_count: activeZones,
  }));

  if (Array.isArray(zones.result) && zones.result.length > 0 && zones.result.length <= 5) {
    let totalRoutes = 0;
    let targetRoutes = 0;
    let routeStatus = 'OK';
    for (const z of zones.result) {
      if (typeof z?.id !== 'string' || !/^[a-f0-9]{32}$/i.test(z.id)) continue;
      const routes = await cfGet(v4Origin, apiToken, `/zones/${z.id}/workers/routes`);
      if (!routes.ok) {
        routeStatus = classifyStatus(routes.status);
        continue;
      }
      if (Array.isArray(routes.result)) {
        totalRoutes += routes.result.length;
        targetRoutes += routes.result.filter((r) => r?.script === WORKER_NAME).length;
      }
    }
    console.log(JSON.stringify({
      check: 'zone_worker_routes',
      status: routeStatus,
      total_routes: totalRoutes,
      target_worker_routes: targetRoutes,
    }));
  }

  const accessOrg = await cfGet(acctOrigin, apiToken, '/access/organizations');
  console.log(JSON.stringify({
    check: 'access_organization',
    status: classifyStatus(accessOrg.status),
    configured: Boolean(accessOrg.ok && typeof accessOrg.result?.auth_domain === 'string' && accessOrg.result.auth_domain.length > 0),
    is_auth_domain_cloudflareaccess: Boolean(
      accessOrg.ok &&
      typeof accessOrg.result?.auth_domain === 'string' &&
      accessOrg.result.auth_domain.toLowerCase().endsWith('.cloudflareaccess.com')
    ),
  }));

  const accessApps = await cfGet(acctOrigin, apiToken, '/access/apps?per_page=50');
  const apps = Array.isArray(accessApps.result) ? accessApps.result : [];
  console.log(JSON.stringify({
    check: 'access_apps',
    status: classifyStatus(accessApps.status),
    count: accessApps.ok ? apps.length : null,
    self_hosted_count: accessApps.ok ? apps.filter((a) => a?.type === 'self_hosted').length : null,
    has_service_auth_policy: accessApps.ok
      ? apps.some((a) => Array.isArray(a?.policies) && a.policies.some((p) => p?.decision === 'non_identity'))
      : null,
  }));

  const accessTokens = await cfGet(acctOrigin, apiToken, '/access/service_tokens?per_page=50');
  const tokens = Array.isArray(accessTokens.result) ? accessTokens.result : [];
  const clientIdMatch = Boolean(clientId && accessTokens.ok && tokens.some((t) => t?.client_id === clientId));
  console.log(JSON.stringify({
    check: 'access_service_tokens',
    status: classifyStatus(accessTokens.status),
    count: accessTokens.ok ? tokens.length : null,
    configured_secret_matches_existing_token: accessTokens.ok ? clientIdMatch : null,
  }));
}

main().catch(() => {
  console.error('Probe failed unexpectedly');
  process.exitCode = 1;
});
