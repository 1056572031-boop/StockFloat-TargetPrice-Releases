import { promises as fs, constants as fsConstants } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { resolve, join } from 'node:path';
import { parseArgs } from 'node:util';
import { fileURLToPath } from 'node:url';
import { REPOSITORY, validateInstallation } from './setup-github-app.mjs';
import { readCloudflareToken } from './cloudflare-auth.mjs';
import { pagesConfiguration } from './pages-configuration.mjs';
import { verifyBuild } from './verify-build.mjs';

const root = fileURLToPath(new URL('.', import.meta.url));
const wrangler = join(root, 'node_modules/.bin/wrangler');
const RECEIPT_SCHEMA_VERSION = 2;

function phase(status, stage, extra = {}) {
  return { schema_version: RECEIPT_SCHEMA_VERSION, status, stage, ...extra };
}

async function assertNoSymbolicLinkParents(directory) {
  const absolute = resolve(directory);
  const parts = absolute.split('/').filter(Boolean);
  let current = absolute.startsWith('/') ? '/' : '';
  for (let index = 0; index < parts.length; index += 1) {
    current = join(current, parts[index]);
    try {
      if ((await fs.lstat(current)).isSymbolicLink()) {
        const systemAlias = index === 0 && (current === '/tmp' || current === '/var');
        if (!systemAlias) throw new Error('receipt path must not use a symbolic link directory');
      }
    } catch (error) {
      if (error?.code === 'ENOENT') return;
      throw error;
    }
  }
}

export async function writeReceipt(path, value) {
  await assertNoSymbolicLinkParents(resolve(path, '..'));
  try {
    if ((await fs.lstat(path)).isSymbolicLink()) throw new Error('receipt path must not be a symbolic link');
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error;
  }
  const directory = resolve(path, '..');
  const temporaryDirectory = await fs.mkdtemp(join(directory, '.receipt-'));
  const temporary = join(temporaryDirectory, 'receipt.json');
  try {
    await fs.writeFile(temporary, JSON.stringify(value, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
    await fs.rename(temporary, path);
  } finally {
    await fs.rm(temporaryDirectory, { recursive: true, force: true });
  }
}

export async function reserveReceipt(directory) {
  await assertNoSymbolicLinkParents(directory);
  await fs.mkdir(directory, { recursive: true, mode: 0o700 });
  const path = join(directory, 'deployment-receipt.json');
  try {
    await fs.writeFile(path, JSON.stringify(phase('in_progress', 'reserved')) + '\n', { flag: 'wx', mode: 0o600 });
  } catch {
    throw new Error('Receipt already exists or cannot be reserved; choose a new deployment directory');
  }
  return path;
}

function expectedDeploymentDomain(project) {
  if (typeof project?.subdomain !== 'string' || !/^[a-z0-9-]+\.pages\.dev$/i.test(project.subdomain)) throw new Error();
  return project.subdomain.toLowerCase();
}

function deploymentBinding(project, commandOutput, projectName) {
  const domain = expectedDeploymentDomain(project);
  const deployment = project?.canonical_deployment;
  const url = new URL(deployment?.url);
  const hostname = url.hostname.toLowerCase();
  const commandMatched = typeof commandOutput === 'string' && commandOutput.trim().toLowerCase() === url.origin;
  if (project?.name !== projectName || deployment?.environment !== 'production' || typeof deployment.id !== 'string' || !deployment.id
      || url.protocol !== 'https:' || hostname === domain || !hostname.endsWith(`.${domain}`)
      || hostname.split('.').length !== domain.split('.').length + 1
      || url.username || url.password || url.port || url.pathname !== '/' || url.search || url.hash
      || !commandMatched) throw new Error();
  return { id: deployment.id, domain: hostname, url: url.origin };
}

export async function verifyLiveDeployment(deployment, previousId, token, fetcher = fetch, expectedDomain) {
  try {
    const url = new URL(deployment.url);
    if (!previousId || !deployment.id || deployment.id === previousId || deployment.environment !== 'production'
        || url.protocol !== 'https:' || !/^[a-z0-9-]+\.[a-z0-9-]+\.pages\.dev$/i.test(url.hostname)
        || (expectedDomain && url.hostname.toLowerCase() !== expectedDomain.toLowerCase())
        || url.username || url.password || url.port || url.pathname !== '/' || url.search || url.hash
        || typeof token !== 'string' || token.length < 32 || /[\r\n]/.test(token)) throw new Error();
    const response = await fetcher(url.origin + '/v1/admin/auth', { method: 'GET', redirect: 'error',
      signal: AbortSignal.timeout(10000), headers: { Authorization: 'Bearer ' + token } });
    if (response.status !== 200) throw new Error();
    const result = await response.json();
    if (result?.authenticated !== true || result?.probe !== 'admin-delete-v1') throw new Error();
    return { deployment_id: deployment.id, deployment_domain: url.hostname.toLowerCase(), authentication: 'verified' };
  } catch {
    throw new Error('Production already deployed; fresh deployment identity or admin authentication could not be verified');
  }
}

export async function resumeDeployment(receiptPath, { cloudflare, fetcher = fetch, adminToken }) {
  let receipt;
  try { receipt = JSON.parse(await fs.readFile(receiptPath, 'utf8')); } catch { throw new Error('Deployment receipt is unreadable; resume refused'); }
  if (receipt.status === 'completed' || receipt.stage === 'completed') throw new Error('Completed historical evidence cannot be rewritten');
  if (receipt.schema_version !== RECEIPT_SCHEMA_VERSION || receipt.status !== 'in_progress'
      || !['deployment_confirmed', 'authentication_verified'].includes(receipt.stage)
      || typeof receipt.project !== 'string' || !receipt.project
      || typeof receipt.previous_deployment_id !== 'string' || !receipt.previous_deployment_id
      || typeof receipt.expected_project_subdomain !== 'string' || !receipt.expected_project_subdomain
      || typeof receipt.deployment_id !== 'string' || !receipt.deployment_id
      || typeof receipt.deployment_domain !== 'string' || !receipt.deployment_domain
      || typeof receipt.deployment_command_output !== 'string' || !receipt.deployment_command_output) {
    throw new Error('Deployment receipt lacks a confirmed deployment id or command URL; resume refused');
  }
  const project = await cloudflare('/pages/projects/' + encodeURIComponent(receipt.project));
  let binding;
  try {
    requireProductionProject(project, receipt.project);
    if (expectedDeploymentDomain(project) !== receipt.expected_project_subdomain) throw new Error();
    binding = deploymentBinding(project, receipt.deployment_command_output, receipt.project);
  } catch { throw new Error('Deployment readback does not match recorded identity'); }
  if (binding.domain !== receipt.deployment_domain || binding.id !== receipt.deployment_id) throw new Error('Deployment readback does not match recorded identity');
  if (binding.id === receipt.previous_deployment_id) throw new Error('Deployment readback is still the previous deployment');
  const proof = await verifyLiveDeployment(project.canonical_deployment, receipt.previous_deployment_id, adminToken, fetcher, binding.domain);
  const next = { ...receipt, status: 'completed', stage: 'completed', deployment_id: proof.deployment_id,
    deployment_domain: proof.deployment_domain, admin_delete_token: { project_metadata: 'present', authentication: proof.authentication,
      deployment_binding: 'canonical_deployment_readback' } };
  await writeReceipt(receiptPath, next);
  return next;
}

// Metadata is only a preflight check, not proof of authentication.
export function verifyProductionDeleteToken(project) {
  const entry = project?.deployment_configs?.production?.env_vars?.FEEDBACK_ADMIN_DELETE_TOKEN;
  return { metadata: entry?.type === 'secret_text' ? 'present' : 'missing_or_unavailable',
    authentication: 'unverified' };
}

export async function verifyAfterDeployment(getProject) {
  try {
    const project = await getProject();
    const verification = verifyProductionDeleteToken(project);
    if (verification.metadata !== 'present') throw new Error('missing metadata');
    return { project, verification };
  } catch {
    throw new Error('Production deployment already deployed; delete-token metadata missing or readback failed; authentication unverified');
  }
}

function requireProductionProject(project, name) {
  if (project?.name !== name || project.production_branch !== 'main'
      || verifyProductionDeleteToken(project).metadata !== 'present') {
    throw new Error('Production project metadata or branch unavailable');
  }
}

export async function runDeployment({ config, pages, key, enabled, buildManifest, adminToken }, { cloudflare, deploy, writeReceipt: write, fetcher = fetch }) {
  const path = '/pages/projects/' + encodeURIComponent(config.name);
  let receipt = phase('in_progress', 'reserved', { project: config.name });
  const persist = async (status, stage, extra = {}) => {
    receipt = { ...receipt, ...extra, status, stage, schema_version: RECEIPT_SCHEMA_VERSION };
    try { await write(receipt); } catch { throw new Error('Deployment receipt could not be persisted'); }
  };
  let before;
  try {
    if (typeof adminToken !== 'string' || adminToken.length < 32 || /[\r\n]/.test(adminToken)) throw new Error();
    before = await cloudflare(path);
    requireProductionProject(before, config.name);
    if (!before.canonical_deployment?.id) throw new Error();
    await persist('in_progress', 'preflight_verified', { previous_deployment_id: before.canonical_deployment.id,
      expected_project_subdomain: expectedDeploymentDomain(before) });
  } catch {
    throw new Error('Production preflight failed: project secret metadata or main branch unavailable; no production write attempted');
  }
  const env_vars = Object.fromEntries(Object.entries(pages.vars).map(([name, value]) => [name, { type: 'plain_text', value }]));
  env_vars.GITHUB_PRIVATE_KEY_PKCS8 = { type: 'secret_text', value: key };
  try {
    await cloudflare(path, 'PATCH', { deployment_configs: { production: {
      compatibility_date: config.compatibility_date, env_vars,
      d1_databases: { DB: { id: config.d1_databases[0].database_id } },
    } } });
    await persist('in_progress', 'project_updated');
  } catch {
    throw new Error('Production project update failed or its outcome is unknown; deployment not attempted');
  }
  let deploymentOutput;
  let commandUrl;
  try {
    deploymentOutput = String(await deploy());
    const domains = deploymentOutput.match(/https:\/\/[a-z0-9-]+\.[a-z0-9-]+\.pages\.dev\b/gi) || [];
    if (domains.length !== 1) throw new Error();
    commandUrl = domains[0].toLowerCase();
    await persist('in_progress', 'deployment_command_completed', { deployment_command_output: commandUrl });
  } catch {
    throw new Error('Production project was updated; deployment failed or its outcome is unknown');
  }
  let project;
  let binding;
  try {
    project = await cloudflare(path);
    requireProductionProject(project, config.name);
    binding = deploymentBinding(project, commandUrl, config.name);
    if (binding.id === before.canonical_deployment.id) throw new Error();
    await persist('in_progress', 'deployment_confirmed', { deployment_id: binding.id, deployment_domain: binding.domain });
  } catch {
    throw new Error('Production already deployed; project metadata readback failed; authentication and deployment binding unverified');
  }
  const proof = await verifyLiveDeployment(project.canonical_deployment, before.canonical_deployment.id, adminToken, fetcher, binding.domain);
  await persist('in_progress', 'authentication_verified');
  const completed = { ...receipt, repository: REPOSITORY, repository_count: 1, repository_selection: 'selected',
    project: config.name, endpoint: 'https://' + project.subdomain + '/v1/feedback', requested_enabled: enabled,
    deployment_id: proof.deployment_id, deployment_domain: proof.deployment_domain,
    deployment_id_binding: 'command_url_and_canonical_readback', deployment_command_completed_at: new Date().toISOString(),
    contains_client_credentials: false, private_key_logged: false, paid_plan_activated: false,
    admin_delete_token: { project_metadata: 'present', authentication: proof.authentication, deployment_binding: 'canonical_deployment_readback' },
    build_manifest: buildManifest, status: 'completed', stage: 'completed', schema_version: RECEIPT_SCHEMA_VERSION };
  await write(completed);
  return completed;
}

async function readAdminToken(path) {
  const tokenHandle = await fs.open(resolve(path), fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW);
  try {
    const stat = await tokenHandle.stat();
    if (!stat.isFile() || (stat.mode & 0o777) !== 0o600 || stat.uid !== process.getuid() || stat.size > 4096) throw new Error();
    const token = (await tokenHandle.readFile('utf8')).replace(/\r?\n$/, '');
    if (token.length < 32 || /[\r\n]/.test(token)) throw new Error();
    return token;
  } catch {
    throw new Error('Admin token file must be a private owned 0600 regular file containing a valid token');
  } finally { await tokenHandle.close(); }
}

async function main() {
  const { values } = parseArgs({ options: { configuration: { type: 'string' },
    'app-configuration': { type: 'string' }, directory: { type: 'string' }, 'admin-token-file': { type: 'string' },
    resume: { type: 'boolean', default: false }, enable: { type: 'boolean', default: false } } });
  if (!values.configuration || !values.directory || !values['admin-token-file']) throw new Error('Configuration, private deployment directory and admin token file are required');
  const directory = resolve(values.directory);
  const receiptPath = join(directory, 'deployment-receipt.json');
  if (!values.resume) await reserveReceipt(directory);
  const adminToken = await readAdminToken(values['admin-token-file']);
  const config = JSON.parse(await fs.readFile(resolve(values.configuration), 'utf8'));
  const credential = readCloudflareToken(wrangler);
  async function cloudflare(path, method = 'GET', data) {
    const response = await fetch('https://api.cloudflare.com/client/v4/accounts/' + config.account_id + path, {
      method, redirect: 'error', signal: AbortSignal.timeout(30000),
      headers: { Authorization: 'Bearer ' + credential, 'Content-Type': 'application/json' },
      body: data ? JSON.stringify(data) : undefined,
    });
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error('Cloudflare deployment API HTTP ' + response.status);
    return result.result;
  }
  if (values.resume) {
    const receipt = await resumeDeployment(receiptPath, { cloudflare, adminToken });
    console.log(JSON.stringify(receipt));
    console.warn('Read-only deployment verification resumed; no deployment command was issued');
    return;
  }
  if (!values['app-configuration']) throw new Error('Verified GitHub App configuration is required for deployment');
  const buildManifest = await verifyBuild(root);
  const app = JSON.parse(await fs.readFile(resolve(values['app-configuration']), 'utf8'));
  const pages = pagesConfiguration(config, app, resolve(root, 'dist/pages'), values.enable);
  const mode = (await fs.stat(app.key_path)).mode & 0o777;
  if (mode !== 0o600) throw new Error('GitHub App private key permissions must be 0600');
  const key = await fs.readFile(app.key_path, 'utf8');
  if (!await validateInstallation({ appId: app.app_id, installationId: app.installation_id, key, repositoryId: app.repository_id })) throw new Error('GitHub App must select exactly the approved private feedback repository');
  await fs.chmod(directory, 0o700);
  await fs.writeFile(join(directory, 'wrangler.jsonc'), JSON.stringify(pages, null, 2) + '\n', { mode: 0o600 });
  const receipt = await runDeployment({ config, pages, key, enabled: values.enable, buildManifest, adminToken }, {
    cloudflare,
    deploy: () => execFileSync(wrangler, ['pages', 'deploy', pages.pages_build_output_dir, '--project-name', config.name,
      '--branch', 'main', '--commit-dirty=true'], { cwd: directory, stdio: ['ignore', 'pipe', 'pipe'],
      env: { ...process.env, CLOUDFLARE_ACCOUNT_ID: config.account_id, WRANGLER_SEND_METRICS: 'false' } }),
    writeReceipt: value => writeReceipt(receiptPath, value),
  });
  console.log(JSON.stringify(receipt));
  console.warn('Production deployment URL matches canonical readback; admin authentication verified on that deployment');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
