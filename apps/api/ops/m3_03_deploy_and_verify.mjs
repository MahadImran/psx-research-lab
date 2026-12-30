// M3-03 Private Staging Deploy & Live Cloudflare Access Verification.
// Strict privacy invariants:
// - Never prints secrets, tokens, account/zone/D1/KV/app IDs, emails, IPs, or raw response bodies.
// - Refuses to deploy unless Access preflight confirms fail-closed protection with zero bypass/everyone policies.
// - Keeps workers_dev = false, preview_urls = false, triggers.crons = [], and REQUIRE_ACCESS = "true".

import { execFileSync } from 'node:child_process';
import { createHash, createHmac, randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const WORKER_NAME = 'psx-research-lab-api';
const D1_NAME = 'psx-research-d1';
const KV_TITLE = 'psx-research-kv';
const EMAIL_REGEX = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const HOSTNAME_REGEX = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$/;
const TEAM_DOMAIN_REGEX = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com$/i;
const EXPECTED_WORKER_SECRETS = [
  'ACCESS_ADMIN_EMAILS',
  'ACCESS_BROWSER_EMAILS',
  'CLOUDFLARE_CLIENT_ID',
  'CLOUDFLARE_CLIENT_SECRET',
  'INGEST_HMAC_SECRET',
];

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '../../..');
const WORKER_ENTRY = path.resolve(__dirname, '../src/index.ts');

function classifyStatus(status) {
  if (status >= 200 && status < 300) return 'OK';
  return `HTTP_${status}`;
}

function logEvent(obj) {
  console.log(JSON.stringify(obj));
}

function parseEmailList(raw) {
  if (!raw) return [];
  return raw
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

function normalizeTeamDomain(raw) {
  if (!raw) return '';
  const cleaned = raw.trim().replace(/^https:\/\//i, '').replace(/\/+$/, '').toLowerCase();
  return TEAM_DOMAIN_REGEX.test(cleaned) ? cleaned : '';
}

function normalizeHostname(raw) {
  if (!raw) return '';
  const cleaned = raw.trim().toLowerCase().replace(/^https:\/\//i, '').replace(/\/+$/, '');
  return HOSTNAME_REGEX.test(cleaned) && !cleaned.includes('workers.dev') ? cleaned : '';
}

async function cfRequest(url, token, init = {}) {
  const res = await fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/json',
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init.headers || {}),
    },
    redirect: 'error',
    signal: AbortSignal.timeout(15_000),
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  return {
    ok: res.ok && body?.success === true,
    status: res.status,
    result: body?.result ?? null,
    errorCodes: Array.isArray(body?.errors) ? body.errors.map((e) => e?.code).filter((c) => c !== undefined) : [],
  };
}

function loadConfig() {
  const accountId = (process.env.CLOUDFLARE_ACCOUNT_ID || '').trim();
  const apiToken = (process.env.CLOUDFLARE_API_TOKEN || '').trim();
  const clientId = (process.env.CLOUDFLARE_CLIENT_ID || '').trim();
  const clientSecret = (process.env.CLOUDFLARE_CLIENT_SECRET || '').trim();
  const hmacSecret = process.env.INGEST_HMAC_SECRET || '';
  const stagingHost = normalizeHostname(process.env.STAGING_HOSTNAME);
  const teamDomain = normalizeTeamDomain(process.env.ACCESS_TEAM_DOMAIN);
  const browserAud = (process.env.ACCESS_BROWSER_AUD || '').trim();
  const adminAud = (process.env.ACCESS_ADMIN_AUD || '').trim();
  const serviceAud = (process.env.ACCESS_SERVICE_AUD || '').trim();
  const browserEmailsRaw = (process.env.ACCESS_BROWSER_EMAILS || '').trim();
  const adminEmailsRaw = (process.env.ACCESS_ADMIN_EMAILS || '').trim();

  if (!/^[a-f0-9]{32}$/i.test(accountId) || !apiToken) {
    throw new Error('Missing or malformed Cloudflare deploy credentials');
  }

  return {
    accountId,
    apiToken,
    clientId,
    clientSecret,
    hmacSecret,
    stagingHost,
    teamDomain,
    browserAud,
    adminAud,
    serviceAud,
    browserEmailsRaw,
    adminEmailsRaw,
    acctOrigin: `https://api.cloudflare.com/client/v4/accounts/${accountId}`,
    v4Origin: 'https://api.cloudflare.com/client/v4',
  };
}

function parseAppDomainPath(domainRaw) {
  if (typeof domainRaw !== 'string' || !domainRaw.trim()) {
    return { host: '', path: '' };
  }
  const cleaned = domainRaw.trim().toLowerCase().replace(/^https:\/\//, '');
  const slashIdx = cleaned.indexOf('/');
  if (slashIdx === -1) {
    return { host: cleaned, path: '' };
  }
  return {
    host: cleaned.slice(0, slashIdx),
    path: cleaned.slice(slashIdx),
  };
}

function policyHasEmailRule(policy) {
  const lists = [policy?.include, policy?.require].filter(Array.isArray);
  for (const rules of lists) {
    for (const r of rules) {
      if (r && typeof r === 'object' && ('email' in r || 'email_domain' in r || 'email_list' in r || 'group' in r)) {
        return true;
      }
    }
  }
  return false;
}

function policyHasEveryoneOrBypass(policy) {
  if (!policy || typeof policy !== 'object') return false;
  if (policy.decision === 'bypass') return true;
  if (Array.isArray(policy.include) && policy.include.some((r) => r && typeof r === 'object' && 'everyone' in r)) {
    return true;
  }
  return false;
}

function policyHasServiceTokenRule(policy) {
  if (!policy || typeof policy !== 'object' || policy.decision !== 'non_identity') return false;
  if (!Array.isArray(policy.include)) return false;
  return policy.include.some((r) => r && typeof r === 'object' && ('service_token' in r || 'any_valid_service_token' in r));
}

function policyIncludesTokenId(policy, tokenId) {
  if (!tokenId || !Array.isArray(policy?.include)) return false;
  return policy.include.some((r) => r?.service_token?.token_id === tokenId);
}

async function resolveZone(cfg) {
  const zones = await cfRequest(`${cfg.v4Origin}/zones?account.id=${cfg.accountId}&per_page=20`, cfg.apiToken);
  if (!zones.ok || !Array.isArray(zones.result)) {
    return { status: classifyStatus(zones.status), zone: null, activeCount: null };
  }
  const activeZones = zones.result.filter((z) => z?.status === 'active');
  const matching = activeZones
    .filter((z) => {
      const zName = String(z?.name || '').toLowerCase();
      return zName && (cfg.stagingHost === zName || cfg.stagingHost.endsWith(`.${zName}`));
    })
    .sort((a, b) => String(b.name).length - String(a.name).length);
  return {
    status: classifyStatus(zones.status),
    zone: matching[0] || null,
    activeCount: activeZones.length,
  };
}

async function inspectState(cfg) {
  const browserEmails = parseEmailList(cfg.browserEmailsRaw);
  const adminEmails = parseEmailList(cfg.adminEmailsRaw);
  const emailsValid =
    browserEmails.length > 0 &&
    adminEmails.length > 0 &&
    browserEmails.every((e) => EMAIL_REGEX.test(e)) &&
    adminEmails.every((e) => EMAIL_REGEX.test(e));

  const envCheck = {
    staging_host_valid: cfg.stagingHost.length > 0,
    team_domain_valid: cfg.teamDomain.length > 0,
    browser_aud_present: cfg.browserAud.length > 0,
    admin_aud_present: cfg.adminAud.length > 0,
    service_aud_present: cfg.serviceAud.length > 0,
    browser_admin_aud_distinct: Boolean(cfg.browserAud && cfg.adminAud && cfg.browserAud !== cfg.adminAud),
    service_aud_matches_admin_aud: Boolean(cfg.serviceAud && cfg.adminAud && cfg.serviceAud === cfg.adminAud),
    browser_email_count: browserEmails.length,
    admin_email_count: adminEmails.length,
    emails_valid: emailsValid,
    service_credentials_present: Boolean(cfg.clientId && cfg.clientSecret),
    hmac_len_ok: cfg.hmacSecret.length >= 32,
  };
  logEvent({ check: 'env_config', ...envCheck });

  const d1 = await cfRequest(`${cfg.acctOrigin}/d1/database?per_page=20`, cfg.apiToken);
  const d1Matches = Array.isArray(d1.result) ? d1.result.filter((r) => r?.name === D1_NAME) : [];
  logEvent({
    check: 'd1_inventory',
    status: classifyStatus(d1.status),
    project_match_count: d1Matches.length,
  });

  const kv = await cfRequest(`${cfg.acctOrigin}/storage/kv/namespaces?per_page=100`, cfg.apiToken);
  const kvMatches = Array.isArray(kv.result) ? kv.result.filter((r) => r?.title === KV_TITLE) : [];
  logEvent({
    check: 'kv_inventory',
    status: classifyStatus(kv.status),
    project_match_count: kvMatches.length,
  });

  const zoneInfo = await resolveZone(cfg);
  const zoneId = zoneInfo.zone?.id || null;
  logEvent({
    check: 'staging_zone',
    status: zoneInfo.status,
    active_count: zoneInfo.activeCount,
    host_zone_matched: Boolean(zoneId),
  });

  let dnsRecords = [];
  let dnsStatus = 'SKIPPED';
  let workerRoutes = [];
  let routesStatus = 'SKIPPED';
  if (zoneId && cfg.stagingHost) {
    const dns = await cfRequest(
      `${cfg.v4Origin}/zones/${zoneId}/dns_records?name=${encodeURIComponent(cfg.stagingHost)}&per_page=20`,
      cfg.apiToken
    );
    dnsStatus = classifyStatus(dns.status);
    dnsRecords = Array.isArray(dns.result) ? dns.result : [];
    logEvent({
      check: 'staging_dns',
      status: dnsStatus,
      record_count: dnsRecords.length,
      types: [...new Set(dnsRecords.map((r) => r?.type).filter(Boolean))].sort(),
      all_proxied: dnsRecords.length > 0 && dnsRecords.every((r) => r?.proxied === true),
      error_codes: dns.errorCodes,
    });

    const routes = await cfRequest(`${cfg.v4Origin}/zones/${zoneId}/workers/routes`, cfg.apiToken);
    routesStatus = classifyStatus(routes.status);
    workerRoutes = Array.isArray(routes.result) ? routes.result : [];
    const hostPattern = `${cfg.stagingHost}/*`;
    const matchingRoutes = workerRoutes.filter((r) => r?.pattern === hostPattern || String(r?.pattern || '').includes(cfg.stagingHost));
    logEvent({
      check: 'staging_worker_routes',
      status: routesStatus,
      total_routes: workerRoutes.length,
      host_route_count: matchingRoutes.length,
      target_worker_route_present: matchingRoutes.some((r) => r?.pattern === hostPattern && r?.script === WORKER_NAME),
      other_script_conflict: matchingRoutes.some((r) => r?.pattern === hostPattern && r?.script && r?.script !== WORKER_NAME),
    });
  }

  const domains = await cfRequest(`${cfg.acctOrigin}/workers/domains`, cfg.apiToken);
  const allDomains = Array.isArray(domains.result) ? domains.result : [];
  const hostDomains = allDomains.filter((d) => String(d?.hostname || '').toLowerCase() === cfg.stagingHost);
  logEvent({
    check: 'workers_custom_domains',
    status: classifyStatus(domains.status),
    total_count: allDomains.length,
    host_domain_count: hostDomains.length,
    target_worker_domain_present: hostDomains.some((d) => d?.service === WORKER_NAME),
    other_service_conflict: hostDomains.some((d) => d?.service && d?.service !== WORKER_NAME),
  });

  const scripts = await cfRequest(`${cfg.acctOrigin}/workers/scripts`, cfg.apiToken);
  const workerExists = Array.isArray(scripts.result) && scripts.result.some((s) => s?.id === WORKER_NAME);
  let workerSubdomainState = null;
  let workerSecretsPresent = null;
  let workerSchedulesCount = null;
  if (workerExists) {
    const sub = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/subdomain`, cfg.apiToken);
    workerSubdomainState = {
      status: classifyStatus(sub.status),
      enabled: sub.ok ? Boolean(sub.result?.enabled) : null,
      previews_enabled: sub.ok && typeof sub.result?.previews_enabled === 'boolean' ? sub.result.previews_enabled : null,
    };
    const sec = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/secrets`, cfg.apiToken);
    const secNames = Array.isArray(sec.result) ? sec.result.map((s) => s?.name).filter(Boolean) : [];
    workerSecretsPresent = {
      status: classifyStatus(sec.status),
      count: sec.ok ? secNames.length : null,
      all_expected_present: sec.ok ? EXPECTED_WORKER_SECRETS.every((name) => secNames.includes(name)) : null,
    };
    const sched = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/schedules`, cfg.apiToken);
    const schedulesList = Array.isArray(sched.result?.schedules) ? sched.result.schedules : Array.isArray(sched.result) ? sched.result : [];
    workerSchedulesCount = sched.ok ? schedulesList.length : null;
  }
  logEvent({
    check: 'target_worker',
    exists: workerExists,
    subdomain: workerSubdomainState,
    secrets: workerSecretsPresent,
    crons_count: workerSchedulesCount,
  });

  const accessOrg = await cfRequest(`${cfg.acctOrigin}/access/organizations`, cfg.apiToken);
  const actualTeamDomain = normalizeTeamDomain(accessOrg.result?.auth_domain);
  logEvent({
    check: 'access_organization',
    status: classifyStatus(accessOrg.status),
    configured: Boolean(actualTeamDomain),
    matches_configured_team_domain: Boolean(actualTeamDomain && cfg.teamDomain && actualTeamDomain === cfg.teamDomain),
  });

  const accessTokens = await cfRequest(`${cfg.acctOrigin}/access/service_tokens?per_page=50`, cfg.apiToken);
  const tokens = Array.isArray(accessTokens.result) ? accessTokens.result : [];
  const matchedToken = cfg.clientId ? tokens.find((t) => t?.client_id === cfg.clientId) : null;
  const tokenId = matchedToken?.id || null;
  const tokenNotExpired = Boolean(
    matchedToken?.expires_at ? Date.parse(matchedToken.expires_at) > Date.now() : matchedToken
  );
  logEvent({
    check: 'access_service_tokens',
    status: classifyStatus(accessTokens.status),
    count: accessTokens.ok ? tokens.length : null,
    configured_token_matched: Boolean(matchedToken),
    matched_token_unexpired: matchedToken ? tokenNotExpired : null,
  });

  const accessApps = await cfRequest(`${cfg.acctOrigin}/access/apps?per_page=50`, cfg.apiToken);
  const apps = Array.isArray(accessApps.result) ? accessApps.result : [];
  const appSummaries = apps.map((app) => {
    const parsed = parseAppDomainPath(app?.domain);
    const policies = Array.isArray(app?.policies) ? app.policies : [];
    const decisions = [...new Set(policies.map((p) => p?.decision).filter(Boolean))].sort();
    const hasEmail = policies.some((p) => p?.decision === 'allow' && policyHasEmailRule(p));
    const hasServiceAuth = policies.some(policyHasServiceTokenRule);
    const scopedToConfiguredToken = tokenId ? policies.some((p) => p?.decision === 'non_identity' && policyIncludesTokenId(p, tokenId)) : false;
    const anyServiceTokenAllowed = policies.some(
      (p) => p?.decision === 'non_identity' && Array.isArray(p?.include) && p.include.some((r) => r && 'any_valid_service_token' in r)
    );
    const hasBypass = policies.some(policyHasEveryoneOrBypass);
    const selfHostedDestinations = Array.isArray(app?.self_hosted_domains)
      ? app.self_hosted_domains.map(parseAppDomainPath)
      : [];
    const allDest = [parsed, ...selfHostedDestinations].filter((d) => d.host);
    const hostMatches = allDest.some((d) => d.host === cfg.stagingHost);
    const pathPatterns = [...new Set(allDest.filter((d) => d.host === cfg.stagingHost).map((d) => d.path || '/'))];
    return {
      type: app?.type || 'unknown',
      host_matches_staging: hostMatches,
      paths: pathPatterns,
      aud_matches_browser: Boolean(cfg.browserAud && app?.aud === cfg.browserAud),
      aud_matches_admin: Boolean(cfg.adminAud && app?.aud === cfg.adminAud),
      aud_matches_service: Boolean(cfg.serviceAud && app?.aud === cfg.serviceAud),
      decisions,
      has_allow_email_rule: hasEmail,
      has_service_auth_policy: hasServiceAuth,
      service_auth_scoped_to_token: scopedToConfiguredToken,
      service_auth_allows_any_token: anyServiceTokenAllowed,
      has_everyone_or_bypass: hasBypass,
      policies_count: policies.length,
    };
  });
  logEvent({
    check: 'access_apps_detail',
    status: classifyStatus(accessApps.status),
    count: accessApps.ok ? apps.length : null,
    apps: appSummaries,
  });

  const browserApp = appSummaries.find(
    (a) =>
      a.type === 'self_hosted' &&
      a.host_matches_staging &&
      a.paths.some((p) => p === '/' || p === '/*') &&
      a.aud_matches_browser &&
      a.has_allow_email_rule &&
      !a.has_everyone_or_bypass
  );
  const adminApp = appSummaries.find(
    (a) =>
      a.type === 'self_hosted' &&
      a.host_matches_staging &&
      a.paths.some((p) => p === '/v1/admin/*' || p === '/v1/admin*') &&
      a.aud_matches_admin &&
      a.aud_matches_service &&
      a.has_allow_email_rule &&
      a.has_service_auth_policy &&
      !a.has_everyone_or_bypass
  );
  const anyHostAppBypass = appSummaries.some((a) => a.host_matches_staging && a.has_everyone_or_bypass);

  const preflightChecks = {
    env_valid:
      envCheck.staging_host_valid &&
      envCheck.team_domain_valid &&
      envCheck.browser_aud_present &&
      envCheck.admin_aud_present &&
      envCheck.service_aud_present &&
      envCheck.browser_admin_aud_distinct &&
      envCheck.emails_valid &&
      envCheck.service_credentials_present &&
      envCheck.hmac_len_ok,
    d1_ready: d1Matches.length === 1 && typeof d1Matches[0]?.uuid === 'string',
    kv_ready: kvMatches.length === 1 && typeof kvMatches[0]?.id === 'string',
    zone_ready: Boolean(zoneId),
    team_domain_matched: Boolean(actualTeamDomain && actualTeamDomain === cfg.teamDomain),
    service_token_ready: Boolean(matchedToken && tokenNotExpired),
    browser_app_ready: Boolean(browserApp),
    admin_app_ready: Boolean(adminApp),
    no_bypass_policy: !anyHostAppBypass,
  };
  const preflightOk = Object.values(preflightChecks).every(Boolean);
  logEvent({ check: 'preflight_summary', ok: preflightOk, checks: preflightChecks });

  return {
    preflightOk,
    preflightChecks,
    d1Id: d1Matches[0]?.uuid || null,
    kvId: kvMatches[0]?.id || null,
    zoneId,
    dnsRecords,
    workerRoutes,
    hostDomains,
    workerExists,
    browserApp,
    adminApp,
  };
}

function escapeTomlString(s) {
  return String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function buildTempWranglerConfig(cfg, d1Id, kvId) {
  const relEntry = path.resolve(WORKER_ENTRY);
  return [
    `name = "${WORKER_NAME}"`,
    `main = "${escapeTomlString(relEntry)}"`,
    `compatibility_date = "2026-11-01"`,
    `compatibility_flags = ["nodejs_compat"]`,
    `workers_dev = false`,
    `preview_urls = false`,
    ``,
    `[vars]`,
    `REQUIRE_ACCESS = "true"`,
    `ALLOWED_HOSTS = "${escapeTomlString(cfg.stagingHost)}"`,
    `ALLOWED_ORIGINS = "https://${escapeTomlString(cfg.stagingHost)}"`,
    `ACCESS_TEAM_DOMAIN = "${escapeTomlString(cfg.teamDomain)}"`,
    `ACCESS_BROWSER_AUD = "${escapeTomlString(cfg.browserAud)}"`,
    `ACCESS_ADMIN_AUD = "${escapeTomlString(cfg.adminAud)}"`,
    `ACCESS_SERVICE_AUD = "${escapeTomlString(cfg.serviceAud)}"`,
    ``,
    `[[d1_databases]]`,
    `binding = "DB"`,
    `database_name = "${D1_NAME}"`,
    `database_id = "${escapeTomlString(d1Id)}"`,
    ``,
    `[[kv_namespaces]]`,
    `binding = "KV"`,
    `id = "${escapeTomlString(kvId)}"`,
    ``,
  ].join('\n');
}

function sanitizeText(text, cfg, extraRedactions = []) {
  let out = String(text || '');
  const secrets = [
    cfg.accountId,
    cfg.apiToken,
    cfg.clientId,
    cfg.clientSecret,
    cfg.hmacSecret,
    ...parseEmailList(cfg.browserEmailsRaw),
    ...parseEmailList(cfg.adminEmailsRaw),
    ...extraRedactions,
  ].filter((s) => typeof s === 'string' && s.length >= 4);
  for (const s of secrets) {
    out = out.split(s).join('[REDACTED]');
  }
  return out.replace(/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/gi, '[UUID]');
}

function runWrangler(args, cfg, wranglerEnv, extraRedactions = []) {
  try {
    return execFileSync('pnpm', ['--filter', '@psx/api', 'exec', 'wrangler', ...args], {
      cwd: REPO_ROOT,
      env: wranglerEnv,
      stdio: ['ignore', 'pipe', 'pipe'],
      encoding: 'utf8',
    });
  } catch (err) {
    const combined = `${err?.stdout || ''}\n${err?.stderr || ''}`.trim();
    const lines = sanitizeText(combined, cfg, extraRedactions)
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean)
      .slice(-20);
    logEvent({ check: 'wrangler_error', exit_status: err?.status ?? null, tail: lines });
    throw new Error(`wrangler ${args[0]} failed`);
  }
}

async function deployStaging(cfg) {
  const state = await inspectState(cfg);
  if (!state.preflightOk) {
    logEvent({ check: 'deploy', status: 'REFUSED_PREFLIGHT_FAILED', checks: state.preflightChecks });
    process.exitCode = 1;
    return;
  }

  const tempDir = mkdtempSync(path.join(tmpdir(), 'psx-m3-03-'));
  const tempConfig = path.join(tempDir, 'wrangler.toml');
  try {
    writeFileSync(tempConfig, buildTempWranglerConfig(cfg, state.d1Id, state.kvId), { mode: 0o600 });
    const wranglerEnv = {
      ...process.env,
      CLOUDFLARE_ACCOUNT_ID: cfg.accountId,
      CLOUDFLARE_API_TOKEN: cfg.apiToken,
      CI: 'true',
      WRANGLER_SEND_METRICS: 'false',
    };

    logEvent({ check: 'wrangler_deploy', status: 'STARTING' });
    runWrangler(['deploy', '--config', tempConfig], cfg, wranglerEnv, [state.d1Id, state.kvId]);
    logEvent({ check: 'wrangler_deploy', status: 'OK' });

    const secretsPayload = JSON.stringify({
      ACCESS_ADMIN_EMAILS: cfg.adminEmailsRaw,
      ACCESS_BROWSER_EMAILS: cfg.browserEmailsRaw,
      CLOUDFLARE_CLIENT_ID: cfg.clientId,
      CLOUDFLARE_CLIENT_SECRET: cfg.clientSecret,
      INGEST_HMAC_SECRET: cfg.hmacSecret,
    });
    const secretsFile = path.join(tempDir, 'secrets.json');
    writeFileSync(secretsFile, secretsPayload, { mode: 0o600 });
    runWrangler(['secret', 'bulk', secretsFile, '--config', tempConfig], cfg, wranglerEnv, [state.d1Id, state.kvId]);
    logEvent({ check: 'wrangler_secrets_bulk', status: 'OK', secret_count: EXPECTED_WORKER_SECRETS.length });
  } finally {
    rmSync(tempDir, { recursive: true, force: true });
  }

  // Enforce workers_dev = false and previews_enabled = false explicitly via API
  const subCheck = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/subdomain`, cfg.apiToken);
  if (subCheck.ok && (subCheck.result?.enabled === true || subCheck.result?.previews_enabled === true)) {
    const disable = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/subdomain`, cfg.apiToken, {
      method: 'POST',
      body: JSON.stringify({ enabled: false, previews_enabled: false }),
    });
    logEvent({ check: 'enforce_subdomain_disabled', status: classifyStatus(disable.status), ok: disable.ok });
    if (!disable.ok) {
      throw new Error('Failed to disable workers.dev subdomain/preview URLs');
    }
  }
  const subAfter = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/subdomain`, cfg.apiToken);
  logEvent({
    check: 'worker_subdomain_post_deploy',
    status: classifyStatus(subAfter.status),
    enabled: subAfter.ok ? Boolean(subAfter.result?.enabled) : null,
    previews_enabled: subAfter.ok && typeof subAfter.result?.previews_enabled === 'boolean' ? subAfter.result.previews_enabled : null,
  });

  // Attach routing cleanly:
  // - If a proxied DNS record exists for stagingHost, use a Zone Worker Route (<host>/* -> WORKER_NAME).
  // - Otherwise attach a Worker Custom Domain.
  const hasProxiedDns = state.dnsRecords.some((r) => r?.proxied === true);
  const hostPattern = `${cfg.stagingHost}/*`;
  if (hasProxiedDns) {
    const existingRoute = state.workerRoutes.find((r) => r?.pattern === hostPattern);
    if (existingRoute) {
      if (existingRoute.script !== WORKER_NAME) {
        logEvent({ check: 'attach_route', status: 'CONFLICT_OTHER_SCRIPT' });
        process.exitCode = 1;
        return;
      }
      logEvent({ check: 'attach_route', mode: 'zone_route', status: 'ALREADY_PRESENT' });
    } else {
      const created = await cfRequest(`${cfg.v4Origin}/zones/${state.zoneId}/workers/routes`, cfg.apiToken, {
        method: 'POST',
        body: JSON.stringify({ pattern: hostPattern, script: WORKER_NAME }),
      });
      logEvent({
        check: 'attach_route',
        mode: 'zone_route',
        status: classifyStatus(created.status),
        ok: created.ok,
        error_codes: created.errorCodes,
      });
      if (!created.ok) {
        process.exitCode = 1;
        return;
      }
    }
  } else {
    const existingDomain = state.hostDomains.find((d) => String(d?.hostname || '').toLowerCase() === cfg.stagingHost);
    if (existingDomain && existingDomain.service === WORKER_NAME) {
      logEvent({ check: 'attach_route', mode: 'custom_domain', status: 'ALREADY_PRESENT' });
    } else if (existingDomain) {
      logEvent({ check: 'attach_route', mode: 'custom_domain', status: 'CONFLICT_OTHER_SERVICE' });
      process.exitCode = 1;
      return;
    } else {
      const attached = await cfRequest(`${cfg.acctOrigin}/workers/domains`, cfg.apiToken, {
        method: 'PUT',
        body: JSON.stringify({
          hostname: cfg.stagingHost,
          service: WORKER_NAME,
          zone_id: state.zoneId,
          environment: 'production',
        }),
      });
      logEvent({
        check: 'attach_route',
        mode: 'custom_domain',
        status: classifyStatus(attached.status),
        ok: attached.ok,
        error_codes: attached.errorCodes,
      });
      if (!attached.ok) {
        process.exitCode = 1;
        return;
      }
    }
  }
}

function isDeniedByEdgeOrWorker(res, teamDomain) {
  if (res.status === 401 || res.status === 403) return true;
  if (res.status === 302 || res.status === 303 || res.status === 307 || res.status === 308) {
    const loc = res.headers.get('location') || '';
    try {
      const u = new URL(loc);
      return u.protocol === 'https:' && u.hostname.toLowerCase() === teamDomain;
    } catch {
      return false;
    }
  }
  return false;
}

function signHmacV2(method, pathname, bodyBytes, secret) {
  const ts = String(Math.floor(Date.now() / 1000));
  const nonce = `m303${randomBytes(12).toString('hex')}`;
  const bodyObj = JSON.stringify({ timestamp: Number(ts), nonce });
  const effectiveBytes = bodyBytes ?? Buffer.from(bodyObj, 'utf8');
  const bodySha256 = createHash('sha256').update(effectiveBytes).digest('hex');
  const canonical = `${method.toUpperCase()}\n${pathname}\n${ts}\n${nonce}\n${bodySha256}`;
  const sig = createHmac('sha256', secret).update(canonical, 'utf8').digest('hex');
  return { ts, nonce, bodySha256, sig, bodyText: effectiveBytes.toString('utf8') };
}

function inspectSecurityHeaders(res) {
  const required = [
    ['x-content-type-options', 'nosniff'],
    ['x-frame-options', 'DENY'],
    ['cache-control', 'no-store'],
    ['referrer-policy', 'strict-origin-when-cross-origin'],
  ];
  const present = {};
  for (const [k, expected] of required) {
    const v = res.headers.get(k) || '';
    present[k] = v.toLowerCase().includes(expected.toLowerCase());
  }
  present['content-security-policy'] = Boolean(res.headers.get('content-security-policy'));
  present['strict-transport-security'] = Boolean(res.headers.get('strict-transport-security'));
  present['permissions-policy'] = Boolean(res.headers.get('permissions-policy'));
  present['no_wildcard_cors'] = res.headers.get('access-control-allow-origin') !== '*';
  return present;
}

async function fetchWithBriefRetry(url, init) {
  let lastErr = null;
  for (let attempt = 1; attempt <= 4; attempt++) {
    try {
      const res = await fetch(url, {
        ...init,
        redirect: 'manual',
        signal: AbortSignal.timeout(12_000),
      });
      if (res.status >= 502 && res.status <= 504 && attempt < 4) {
        await new Promise((r) => setTimeout(r, 3000));
        continue;
      }
      return res;
    } catch (err) {
      lastErr = err;
      if (attempt < 4) {
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  }
  throw lastErr || new Error('Request failed');
}

async function runLiveVerify(cfg) {
  const baseUrl = `https://${cfg.stagingHost}`;
  const results = [];

  async function recordTest(name, fn) {
    try {
      const detail = await fn();
      results.push({ test: name, ...detail });
      logEvent({ check: 'live_test', test: name, ...detail });
    } catch (err) {
      const fail = { pass: false, error: err?.name || 'Error' };
      results.push({ test: name, ...fail });
      logEvent({ check: 'live_test', test: name, ...fail });
    }
  }

  // 1. Verify Cloudflare control plane state (workers_dev disabled, previews disabled, secrets present)
  const acctSub = await cfRequest(`${cfg.acctOrigin}/workers/subdomain`, cfg.apiToken);
  const sub = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/subdomain`, cfg.apiToken);
  const acctNoSubdomain = acctSub.status === 404 || acctSub.errorCodes.includes(10063);
  const subDisabled =
    (sub.ok && sub.result?.enabled === false && sub.result?.previews_enabled !== true) ||
    (acctNoSubdomain && !sub.ok);
  results.push({ test: 'control_plane_workers_dev_disabled', pass: subDisabled, status: classifyStatus(sub.status) });
  logEvent({
    check: 'live_test',
    test: 'control_plane_workers_dev_disabled',
    pass: subDisabled,
    acct_subdomain_configured: !acctNoSubdomain && acctSub.ok,
    status: classifyStatus(sub.status),
    enabled: sub.ok ? Boolean(sub.result?.enabled) : false,
    previews_enabled: sub.ok && typeof sub.result?.previews_enabled === 'boolean' ? sub.result.previews_enabled : false,
  });

  const sec = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/secrets`, cfg.apiToken);
  const secNames = Array.isArray(sec.result) ? sec.result.map((s) => s?.name).filter(Boolean) : [];
  const allSecretsPresent = sec.ok && EXPECTED_WORKER_SECRETS.every((name) => secNames.includes(name));
  results.push({ test: 'control_plane_worker_secrets_present', pass: allSecretsPresent, count: secNames.length });
  logEvent({
    check: 'live_test',
    test: 'control_plane_worker_secrets_present',
    pass: allSecretsPresent,
    status: classifyStatus(sec.status),
    count: sec.ok ? secNames.length : null,
  });

  const sched = await cfRequest(`${cfg.acctOrigin}/workers/scripts/${WORKER_NAME}/schedules`, cfg.apiToken);
  const schedulesList = Array.isArray(sched.result?.schedules) ? sched.result.schedules : Array.isArray(sched.result) ? sched.result : [];
  const noCrons = sched.ok ? schedulesList.length === 0 : (acctNoSubdomain && sched.errorCodes.includes(10063));
  results.push({ test: 'control_plane_no_crons', pass: noCrons, status: classifyStatus(sched.status) });
  logEvent({
    check: 'live_test',
    test: 'control_plane_no_crons',
    pass: noCrons,
    status: classifyStatus(sched.status),
    crons_count: sched.ok ? schedulesList.length : null,
    error_codes: sched.errorCodes,
  });

  // 2. Unauthenticated negative tests across all route classes (must NEVER return 200)
  const unauthPaths = [
    ['GET', '/v1/health'],
    ['GET', '/v1/data/manifest'],
    ['GET', '/v1/market/latest'],
    ['GET', '/v1/admin/identity'],
    ['POST', '/v1/admin/ingest'],
    ['POST', '/v1/admin/coord/state'],
    ['GET', '/v1/nonexistent'],
  ];
  for (const [method, pathname] of unauthPaths) {
    await recordTest(`unauth_${method.toLowerCase()}_${pathname.replace(/[^a-z0-9]/gi, '_')}`, async () => {
      const res = await fetchWithBriefRetry(`${baseUrl}${pathname}`, {
        method,
        headers: method === 'POST' ? { 'Content-Type': 'application/json' } : {},
        body: method === 'POST' ? '{}' : undefined,
      });
      return {
        pass: isDeniedByEdgeOrWorker(res, cfg.teamDomain),
        status: res.status,
        redirected_to_access:
          res.status >= 300 && res.status < 400 && isDeniedByEdgeOrWorker(res, cfg.teamDomain),
      };
    });
  }

  // 3. Invalid service token headers denied
  await recordTest('wrong_service_token_coord_state', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/coord/state`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'CF-Access-Client-Id': '00000000000000000000000000000000.access',
        'CF-Access-Client-Secret': 'invalid-secret-value-for-negative-test',
      },
      body: '{}',
    });
    return { pass: isDeniedByEdgeOrWorker(res, cfg.teamDomain), status: res.status };
  });

  // 4. Forged RS256/none JWT denied
  await recordTest('forged_jwt_admin_identity', async () => {
    const forged = `${Buffer.from('{"alg":"none","typ":"JWT"}').toString('base64url')}.${Buffer.from('{"email":"attacker@example.com"}').toString('base64url')}.sig`;
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/identity`, {
      method: 'GET',
      headers: { 'Cf-Access-Jwt-Assertion': forged },
    });
    return { pass: isDeniedByEdgeOrWorker(res, cfg.teamDomain), status: res.status };
  });

  // 5. Disallowed CORS preflight denied, zero wildcard ACAO
  for (const pathname of ['/v1/health', '/v1/admin/ingest']) {
    await recordTest(`cors_evil_origin_${pathname.replace(/[^a-z0-9]/gi, '_')}`, async () => {
      const res = await fetchWithBriefRetry(`${baseUrl}${pathname}`, {
        method: 'OPTIONS',
        headers: {
          Origin: 'https://evil.example',
          'Access-Control-Request-Method': pathname.includes('ingest') ? 'POST' : 'GET',
        },
      });
      const acao = res.headers.get('access-control-allow-origin');
      return {
        pass: isDeniedByEdgeOrWorker(res, cfg.teamDomain) && acao !== '*' && acao !== 'https://evil.example',
        status: res.status,
        has_acao: Boolean(acao),
      };
    });
  }

  // 6. Spoofed X-Forwarded-Host header on unauthenticated request denied
  await recordTest('spoofed_x_forwarded_host_denied', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/health`, {
      method: 'GET',
      headers: { 'X-Forwarded-Host': 'evil.example' },
    });
    return { pass: isDeniedByEdgeOrWorker(res, cfg.teamDomain), status: res.status };
  });

  // 7. Valid Service Token on human-only admin endpoint MUST be denied (403 or 302)
  const svcHeaders = {
    'CF-Access-Client-Id': cfg.clientId,
    'CF-Access-Client-Secret': cfg.clientSecret,
  };
  await recordTest('service_token_denied_on_admin_identity', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/identity`, {
      method: 'GET',
      headers: svcHeaders,
    });
    return {
      pass: res.status === 403 || isDeniedByEdgeOrWorker(res, cfg.teamDomain),
      status: res.status,
      worker_headers: res.status === 403 ? inspectSecurityHeaders(res) : null,
    };
  });

  // 8. Valid Service Token on browser-only read route MUST be denied (NOT 200)
  await recordTest('service_token_denied_on_market_latest', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/market/latest`, {
      method: 'GET',
      headers: svcHeaders,
    });
    return { pass: res.status !== 200 && isDeniedByEdgeOrWorker(res, cfg.teamDomain), status: res.status };
  });

  // 9. Valid Service Token on /v1/admin/coord/state WITHOUT HMAC -> MUST return 401 from Worker
  // (proves Access edge validated service token + minted real RS256 JWT + Worker verified JWT & role)
  await recordTest('service_token_no_hmac_reaches_worker_401', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/coord/state`, {
      method: 'POST',
      headers: {
        ...svcHeaders,
        'Content-Type': 'application/json',
      },
      body: '{}',
    });
    const secHeaders = inspectSecurityHeaders(res);
    const allSecOk = Object.values(secHeaders).every(Boolean);
    let workerError = null;
    let workerReason = null;
    try {
      const data = await res.json();
      workerError = typeof data?.error === 'string' ? sanitizeText(data.error, cfg).slice(0, 80) : null;
      workerReason = typeof data?.reason === 'string' ? sanitizeText(data.reason, cfg).slice(0, 160) : null;
    } catch {
      workerError = null;
    }
    return {
      pass: res.status === 401 && allSecOk,
      status: res.status,
      worker_error: workerError,
      worker_reason: workerReason,
      security_headers: secHeaders,
    };
  });

  // 10. Valid Service Token + valid HMAC v2 + fresh nonce -> MUST return 200 with D1 authority state
  const signed = signHmacV2('POST', '/v1/admin/coord/state', null, cfg.hmacSecret);
  await recordTest('service_token_valid_hmac_coord_state_200', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/coord/state`, {
      method: 'POST',
      headers: {
        ...svcHeaders,
        'Content-Type': 'application/json',
        'X-Ingest-Timestamp': signed.ts,
        'X-Ingest-Nonce': signed.nonce,
        'X-Ingest-Body-SHA256': signed.bodySha256,
        'X-Ingest-Signature': signed.sig,
      },
      body: signed.bodyText,
    });
    let authorityMode = null;
    let requestsUsed24h = null;
    let dailyLimit = null;
    try {
      const data = await res.json();
      authorityMode = typeof data?.authorityMode === 'string' ? data.authorityMode : null;
      requestsUsed24h = typeof data?.requestsUsed24h === 'number' ? data.requestsUsed24h : null;
      dailyLimit = typeof data?.dailyLimit === 'number' ? data.dailyLimit : null;
    } catch {
      authorityMode = null;
    }
    const secHeaders = inspectSecurityHeaders(res);
    const allSecOk = Object.values(secHeaders).every(Boolean);
    return {
      pass: res.status === 200 && authorityMode === 'D1_ACTIVE' && allSecOk,
      status: res.status,
      authority_mode: authorityMode,
      requests_used_24h: requestsUsed24h,
      daily_limit: dailyLimit,
      security_headers: secHeaders,
    };
  });

  // 11. Replay exact same HMAC v2 + nonce -> MUST return 401 (durable D1 replay protection)
  await recordTest('service_token_replayed_nonce_401', async () => {
    const res = await fetchWithBriefRetry(`${baseUrl}/v1/admin/coord/state`, {
      method: 'POST',
      headers: {
        ...svcHeaders,
        'Content-Type': 'application/json',
        'X-Ingest-Timestamp': signed.ts,
        'X-Ingest-Nonce': signed.nonce,
        'X-Ingest-Body-SHA256': signed.bodySha256,
        'X-Ingest-Signature': signed.sig,
      },
      body: signed.bodyText,
    });
    let workerError = null;
    let workerReason = null;
    try {
      const data = await res.json();
      workerError = typeof data?.error === 'string' ? sanitizeText(data.error, cfg).slice(0, 80) : null;
      workerReason = typeof data?.reason === 'string' ? sanitizeText(data.reason, cfg).slice(0, 160) : null;
    } catch {
      workerError = null;
    }
    return {
      pass: res.status === 401,
      status: res.status,
      content_type: res.headers.get('content-type'),
      worker_error: workerError,
      worker_reason: workerReason,
    };
  });

  const passed = results.filter((r) => r.pass).length;
  const failed = results.filter((r) => !r.pass).length;
  logEvent({ check: 'verify_summary', passed, failed, total: results.length });
  if (failed > 0) {
    process.exitCode = 1;
  }
}

async function main() {
  const mode = process.argv[2] || 'inspect';
  const cfg = loadConfig();

  if (mode === 'inspect') {
    const state = await inspectState(cfg);
    if (!state.preflightOk) {
      logEvent({ check: 'inspect_result', preflight_ok: false });
      process.exitCode = 1;
    } else {
      logEvent({ check: 'inspect_result', preflight_ok: true });
    }
    return;
  }
  if (mode === 'deploy') {
    await deployStaging(cfg);
    return;
  }
  if (mode === 'verify') {
    await runLiveVerify(cfg);
    return;
  }
  throw new Error(`Unsupported mode: ${mode}`);
}

main().catch((err) => {
  console.error(JSON.stringify({ check: 'fatal', error: err?.message || 'Unexpected error' }));
  process.exitCode = 1;
});
